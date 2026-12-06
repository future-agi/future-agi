"""Whether the provider accepts an organization's saved key.

A key saved under Settings -> AI Providers is the only key run-prompt and
eval rows use for that provider, so when the provider rejects it only the
organization can fix it. This records the rejection on the key entry (time and
the provider's error class only, never the key or the provider's message, which
can echo part of the key) and lets callers fail fast after repeated rejections.
When enabled, new rejections share a 24-hour admin email cooldown per
organization, measured from the last confirmed send.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import F, PositiveIntegerField, Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from model_hub.models.api_key import ApiKey, ProviderKeyAuthEmailClaim
from model_hub.models.choices import LiteLlmModelProvider
from tfc.routers import force_primary
from tfc.utils.email_unsubscribe import INTEGRATION_ERRORS, recipient_links

logger = structlog.get_logger(__name__)

# After this many rejections in a row, calls with the key fail fast for
# SHORT_CIRCUIT_WINDOW without reaching the provider. Once the window has
# passed one call goes through again, so a key fixed on the provider's side is
# picked up without any change here.
SHORT_CIRCUIT_THRESHOLD = 3
SHORT_CIRCUIT_WINDOW = timedelta(minutes=5)
NOTIFICATION_INTERVAL = timedelta(hours=24)
ERROR_CLASS_MAX_LENGTH = 100
NOTIFICATION_TEMPLATE = "provider_key_auth_failed.html"


class ProviderKeyRejectedError(Exception):
    """The provider rejected the key saved under Settings -> AI Providers."""

    def __init__(self, provider):
        self.provider = provider
        super().__init__(provider_key_rejected_message(provider))


def _provider_name(provider):
    """Only a known provider id is echoed (a custom model's is free text)."""
    known = {choice.value for choice in LiteLlmModelProvider}
    return provider if provider in known else "this model's provider"


def provider_key_rejected_message(provider: str | None) -> str:
    return (
        f"The API key saved for {_provider_name(provider)} was rejected by the "
        "provider. Update it in Settings > AI Providers."
    )


def tracked_key_entry(entry):
    """``entry`` when it is a saved provider key, else None."""
    if isinstance(entry, ApiKey) and entry.pk:
        return entry
    return None


def is_short_circuited(entry, now=None):
    """Whether calls with ``entry`` should fail fast instead of reaching the
    provider. Reads the entry as loaded for this call; makes no query."""
    if entry is None or entry.auth_failed_at is None:
        return False
    if (entry.auth_failure_count or 0) < SHORT_CIRCUIT_THRESHOLD:
        return False
    now = now or timezone.now()
    return now - entry.auth_failed_at < SHORT_CIRCUIT_WINDOW


def replaces_saved_key(data):
    """Whether a provider-key write carries a new key (not only metadata)."""
    return "key" in data or "config_json" in data


def cleared_auth_state():
    """Clear the rejection on replacement, not the notification history."""
    return {
        "auth_failed_at": None,
        "auth_error_class": None,
        "auth_failure_count": None,
    }


def _unchanged_since_loaded(entry):
    """``entry``'s row if it still holds the key this call used, so the
    outcome of a call made with a key replaced meanwhile never lands on the
    new key. Every key write goes through save(), which moves updated_at (the
    update() calls here leave it alone); the stored, encrypted key value is
    compared as well, so a replaced plain key is told apart even if
    updated_at were not moved."""
    rows = ApiKey.no_workspace_objects.filter(id=entry.id, updated_at=entry.updated_at)
    if entry.key:
        rows = rows.filter(key=entry.key)
    return rows


def record_auth_success(entry):
    """The provider accepted ``entry``: clear its failure state, if any.

    Costs no query when the entry was healthy as loaded. Only clears the row
    while it still holds the key that succeeded: a key replaced since this
    call loaded it keeps its own state. Recovery does not reset the email limit.
    """
    if entry.auth_failed_at is None and not entry.auth_failure_count:
        return
    try:
        _unchanged_since_loaded(entry).update(
            auth_failed_at=None,
            auth_error_class=None,
            auth_failure_count=None,
        )
    except Exception as exc:  # noqa: BLE001 - recording a key's state is best-effort; the provider answer stands
        logger.warning(
            "provider_key_auth_success_not_recorded",
            api_key_id=str(entry.id),
            error_type=type(exc).__name__,
        )


def record_auth_failure(entry, error_class):
    """The provider rejected ``entry``: record when, and its error class."""
    now = timezone.now()
    error_class = (error_class or "")[:ERROR_CLASS_MAX_LENGTH] or None
    count = Coalesce(
        F("auth_failure_count"), Value(0), output_field=PositiveIntegerField()
    )
    state = {
        "auth_failed_at": now,
        "auth_error_class": error_class,
        "auth_failure_count": count + 1,
    }
    try:
        rows = _unchanged_since_loaded(entry)
        if settings.PROVIDER_KEY_AUTH_EMAIL_ENABLED and entry.organization_id:
            with transaction.atomic():
                # Decide from the locked row, not the worker's loaded snapshot.
                previous_failure, previous_notified_at = (
                    rows.select_for_update()
                    .values_list("auth_failed_at", "auth_failure_notified_at")
                    .get()
                )
                rows.update(**state)
                if previous_failure is None:
                    _schedule_admin_email(entry, now, previous_notified_at)
        else:
            rows.update(**state)
    except ApiKey.DoesNotExist:
        return  # The key was replaced or removed during the provider call.
    except Exception as exc:  # noqa: BLE001 - recording a rejection is best-effort; the provider error is raised
        logger.warning(
            "provider_key_auth_failure_not_recorded",
            api_key_id=str(entry.id),
            error_type=type(exc).__name__,
        )
        return
    logger.warning(
        "provider_key_rejected",
        api_key_id=str(entry.id),
        organization_id=str(entry.organization_id),
        provider=entry.provider,
        error_class=error_class,
    )


def _reachable_admin_emails(organization_id):
    """Use current memberships and opt-outs, not legacy fields on User."""
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    with force_primary():
        admins = (
            OrganizationMembership.no_workspace_objects.filter(
                organization_id=organization_id,
                is_active=True,
                user__is_active=True,
            )
            .filter(
                Q(level__gte=Level.ADMIN)
                | Q(
                    level__isnull=True,
                    role__in=[OrganizationRoles.OWNER, OrganizationRoles.ADMIN],
                )
            )
            .values_list("user__email", flat=True)
            .distinct()
        )
        return [link.email for link in recipient_links(admins, INTEGRATION_ERRORS)]


@dataclass(frozen=True)
class _EmailClaim:
    organization_id: UUID
    claimed_at: datetime
    previous_claimed_at: datetime | None

    def owned_row(self):
        return ProviderKeyAuthEmailClaim.objects.filter(
            organization_id=self.organization_id, claimed_at=self.claimed_at
        )

    def release(self, key_id, previous_notified_at):
        with transaction.atomic():
            # Lock in acquisition order, including soft-deleted keys. Change
            # neither row until the organization confirms we still own the claim.
            key = ApiKey._base_manager.filter(pk=key_id)
            key.select_for_update().exists()
            owned = self.owned_row()
            if not owned.select_for_update().exists():
                return
            key.filter(auth_failure_notified_at=self.claimed_at).update(
                auth_failure_notified_at=previous_notified_at
            )
            if self.previous_claimed_at is None:
                owned.delete()
            else:
                owned.update(claimed_at=self.previous_claimed_at)


def _claim_email(organization_id, now):
    """Return the winning claim, including the timestamp it replaced, if any."""
    claims = ProviderKeyAuthEmailClaim.objects
    claim, created = claims.get_or_create(
        organization_id=organization_id, defaults={"claimed_at": now}
    )
    cutoff = now - NOTIFICATION_INTERVAL
    if created:
        # On upgrade, even a soft-deleted key's last alert counts for its org.
        latest = (
            ApiKey._base_manager.using(claim._state.db)
            .filter(
                organization_id=organization_id, auth_failure_notified_at__gt=cutoff
            )
            .order_by("-auth_failure_notified_at")
            .values_list("auth_failure_notified_at", flat=True)
            .first()
        )
        if latest is not None:
            claims.filter(pk=claim.pk).update(claimed_at=latest)
            return None
        return _EmailClaim(organization_id, now, None)

    previous = claim.claimed_at
    if previous > cutoff:
        return None
    if claims.filter(pk=claim.pk, claimed_at=previous).update(claimed_at=now):
        return _EmailClaim(organization_id, now, previous)
    return None


def _schedule_admin_email(entry, failed_at, previous_notified_at):
    try:
        # A notification failure rolls back only this savepoint, not the rejection.
        with transaction.atomic():
            if not _reachable_admin_emails(entry.organization_id):
                return
            claim = _claim_email(entry.organization_id, timezone.now())
            if claim is None:
                return
            ApiKey.no_workspace_objects.filter(pk=entry.pk).update(
                auth_failure_notified_at=claim.claimed_at
            )
            transaction.on_commit(
                partial(
                    _send_notification,
                    entry.pk,
                    entry.provider,
                    failed_at,
                    claim,
                    previous_notified_at,
                )
            )
    except Exception as exc:  # noqa: BLE001 - the admin notice is best-effort; the rejection stays recorded
        logger.warning(
            "provider_key_rejected_notification_failed",
            api_key_id=str(entry.pk),
            error_type=type(exc).__name__,
        )


def _send_notification(key_id, provider, failed_at, claim, previous_notified_at):
    from tfc.utils.email import email_helper

    provider = _provider_name(provider)
    reached = 0
    try:
        # A delayed callback can outlive its claim. Check on the primary, but
        # don't hold the organization's row lock across the mail transport.
        with transaction.atomic():
            if not claim.owned_row().select_for_update().exists():
                return
        recipients = _reachable_admin_emails(claim.organization_id)
        if recipients:
            reached = email_helper(
                f"Your saved {provider} API key was rejected",
                NOTIFICATION_TEMPLATE,
                {
                    "provider": provider,
                    "failed_at": failed_at.strftime("%Y-%m-%d %H:%M UTC"),
                    "settings_url": f"{settings.FRONTEND_BASE_URL}/dashboard/settings",
                },
                recipients,
                notification_category=INTEGRATION_ERRORS,
            )
    except Exception as exc:  # noqa: BLE001 - mail backends raise different errors; the notice is best-effort
        logger.warning(
            "provider_key_rejected_notification_failed",
            api_key_id=str(key_id),
            error_type=type(exc).__name__,
        )

    try:
        if reached:
            claim.owned_row().update(claimed_at=timezone.now())
        else:
            claim.release(key_id, previous_notified_at)
    except Exception as exc:  # noqa: BLE001 - the claim update is best-effort; it expires on its own
        logger.warning(
            "provider_key_rejected_notification_confirm_failed"
            if reached
            else "provider_key_rejected_notification_release_failed",
            api_key_id=str(key_id),
            error_type=type(exc).__name__,
        )
