"""Whether the provider accepts an organization's saved key.

A key saved under Settings -> AI Providers is the only key run-prompt and
eval rows use for that provider, so when the provider rejects it only the
organization can fix it. This records the rejection on the key entry (time and
the provider's error class only, never the key or the provider's message, which
can echo part of the key), tells the organization's admins once per key per
day, and lets callers fail fast for a few minutes after repeated rejections
instead of sending every remaining row to the provider.
"""

from datetime import timedelta

import structlog
from django.conf import settings
from django.db.models import F, PositiveIntegerField, Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from model_hub.models.api_key import ApiKey
from model_hub.models.choices import LiteLlmModelProvider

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


def provider_key_rejected_message(provider):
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
    """Field values for a key that has just been replaced. The notification
    stamp is kept, so saving the key again does not lift the once-a-day limit
    on admin emails."""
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
    call loaded it keeps its own state. The notification stamp is kept, so a
    key that keeps flipping still alerts once a day.
    """
    if entry.auth_failed_at is None and not entry.auth_failure_count:
        return
    try:
        _unchanged_since_loaded(entry).update(
            auth_failed_at=None,
            auth_error_class=None,
            auth_failure_count=None,
        )
    except Exception as exc:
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
    try:
        recorded = _unchanged_since_loaded(entry).update(
            auth_failed_at=now,
            auth_error_class=error_class,
            auth_failure_count=count + 1,
        )
    except Exception as exc:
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
    if recorded:
        _notify_admins_once(entry, now)


def _admin_emails(organization_id):
    """Emails of the users with an active owner or admin membership in this
    organization. Membership is the source of truth: the legacy fields on
    User can still name an organization the user was removed from, or one
    where they are no longer an admin."""
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    return list(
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


def _notify_admins_once(entry, now):
    """Email the organization's admins, at most once per key per
    NOTIFICATION_INTERVAL. Never raises: the row has failed either way."""
    last_notified = entry.auth_failure_notified_at
    if last_notified is not None and now - last_notified < NOTIFICATION_INTERVAL:
        return  # known from the loaded entry: no query
    if not entry.organization_id:
        return

    from tfc.utils.email_unsubscribe import INTEGRATION_ERRORS, recipient_links

    claimed = False
    try:
        admin_emails = _admin_emails(entry.organization_id)
        links = recipient_links(admin_emails, INTEGRATION_ERRORS)
        recipients = [link.email for link in links]
        if not recipients:
            # Not claimed: nothing was sent, so a later failure tries again.
            logger.info(
                "provider_key_rejected_no_recipients",
                api_key_id=str(entry.id),
                organization_id=str(entry.organization_id),
            )
            return
        # Stamp before sending; of concurrent failing rows only the one whose
        # update stamps the key sends the email.
        claimed = bool(
            ApiKey.no_workspace_objects.filter(id=entry.id)
            .filter(
                Q(auth_failure_notified_at__isnull=True)
                | Q(auth_failure_notified_at__lte=now - NOTIFICATION_INTERVAL)
            )
            .update(auth_failure_notified_at=now)
        )
        if not claimed:
            return
        _send_notification(entry, recipients, now)
    except Exception as exc:
        logger.warning(
            "provider_key_rejected_notification_failed",
            api_key_id=str(entry.id),
            error_type=type(exc).__name__,
        )
        if claimed:
            _release_notified_at(entry, now)


def _release_notified_at(entry, notified_at):
    """Give back a stamp whose email was not sent, so a later failure retries.
    Left alone if another row has stamped the key since."""
    try:
        ApiKey.no_workspace_objects.filter(
            id=entry.id, auth_failure_notified_at=notified_at
        ).update(auth_failure_notified_at=entry.auth_failure_notified_at)
    except Exception as exc:
        logger.warning(
            "provider_key_rejected_notification_release_failed",
            api_key_id=str(entry.id),
            error_type=type(exc).__name__,
        )


def _send_notification(entry, recipients, failed_at):
    from tfc.utils.email import email_helper
    from tfc.utils.email_unsubscribe import INTEGRATION_ERRORS

    provider = _provider_name(entry.provider)
    email_helper(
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
