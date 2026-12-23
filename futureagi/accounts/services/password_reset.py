"""Issue password reset links for accounts that can sign in with a password."""

from datetime import datetime
from typing import NamedTuple
from uuid import UUID

import structlog
from django.conf import settings
from django.db import DatabaseError, InterfaceError, transaction
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from psycopg.errors import DeadlockDetected, LockNotAvailable
from temporalio import activity
from temporalio.exceptions import ApplicationError

from accounts.authentication import generate_encrypted_message
from accounts.models import User
from accounts.models.auth_token import (
    PASSWORD_RESET_ORIGIN,
    PASSWORD_RESET_PURPOSE,
    AuthToken,
    AuthTokenType,
)
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.invite_identity import resolve_account_by_email
from accounts.services.token_service import retire_password_reset_links
from analytics.utils import (
    MixpanelEvents,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from saml2_auth.models import SAMLMetadataModel
from tfc.settings.settings import ssl
from tfc.temporal.drop_in import temporal_activity
from tfc.utils.email import email_delivery_configured, email_helper

logger = structlog.get_logger(__name__)
_EMAIL_FAILED = "password_reset_email_failed"
_UNAVAILABLE = "Password reset email processing failed."


class PasswordResetUnavailable(RuntimeError):
    """A fixed message safe to report to the activity runner."""


class IssuedLink(NamedTuple):
    """A minted reset link and the row behind it."""

    uid: str
    token: str
    link_id: UUID
    # The account's stored address, which can differ from the entered one.
    email: str


def _failure_reason(exc: Exception, default: str) -> str:
    """The fixed reason class logged for a failure, never its text."""
    if isinstance(exc, (DatabaseError, InterfaceError)):
        if isinstance(exc.__cause__, (DeadlockDetected, LockNotAvailable)):
            return "lock"
        return "database"
    return default


def _is_retry() -> bool:
    """Whether this runs as a later attempt of the mail activity."""
    return activity.in_activity() and activity.info().attempt > 1


def signs_in_with_sso(user) -> bool:
    """Check all live memberships, not just the account's primary organization."""
    organization_ids = OrganizationMembership.no_workspace_objects.filter(
        user=user, is_active=True
    ).values_list("organization_id", flat=True)
    return SAMLMetadataModel.no_workspace_objects.filter(
        deleted=False, is_enabled=True, organization_id__in=organization_ids
    ).exists()


def _answered_since(user, requested_at: datetime) -> bool:
    """Whether a delivered link minted after the request already answers it.

    A link withdrawn because its email failed is soft-deleted, so the default
    manager leaves it out. A link minted for async delivery carries no
    ``last_used_at`` until the email send succeeds, so an attempt that dies
    after commit never blocks its retry. A link that was delivered and then
    used still counts.
    """
    return AuthToken.objects.filter(
        user_id=user.pk,
        auth_origin=PASSWORD_RESET_ORIGIN,
        created_at__gt=requested_at,
        last_used_at__isnull=False,
    ).exists()


def issue_password_reset(
    email: str,
    requested_at: datetime | None = None,
    *,
    delivered: bool = True,
) -> IssuedLink | None:
    """Mint a reset link, retiring the account's older links.

    Given the request time, mint nothing when a link minted since then already
    answers the request.
    """
    with transaction.atomic():
        # Serialize issuance with other resets and password changes, including
        # the first reset when there is no token row to lock yet.
        # The address resolves as it does at sign-in, in any letter case.
        try:
            user = User.objects.select_for_update(no_key=True).get(
                pk=resolve_account_by_email(email).pk, is_active=True
            )
        except User.DoesNotExist:
            return None
        if signs_in_with_sso(user):
            return None

        link = None
        if requested_at is None or not _answered_since(user, requested_at):
            retire_password_reset_links(user)
            access = AuthToken.objects.create(
                user=user,
                auth_type=AuthTokenType.ACCESS.value,
                is_active=True,
                last_used_at=timezone.now() if delivered else None,
                auth_origin=PASSWORD_RESET_ORIGIN,
            )
            token = generate_encrypted_message(
                {
                    "user_id": str(user.pk),
                    "id": str(access.pk),
                    "purpose": PASSWORD_RESET_PURPOSE,
                }
            )
            link = IssuedLink(
                urlsafe_base64_encode(force_bytes(user.pk)),
                token,
                access.pk,
                user.email,
            )

    # One product event per request: a retried attempt does not send another.
    if not _is_retry():
        properties = get_mixpanel_properties(user=user)
        track_mixpanel_event(MixpanelEvents.RESET_PASS.value, properties)
    if link is not None:
        logger.info(
            "password_reset_link_issued",
            user_id=str(user.pk),
            reset_token_id=str(link.link_id),
        )
    return link


def _mark_delivered(link: IssuedLink) -> None:
    """Record that a reset link's email was sent so it is valid and answers retries."""
    AuthToken.objects.filter(pk=link.link_id).update(last_used_at=timezone.now())


def _withdraw(link: IssuedLink) -> None:
    """Withdraw a link whose email failed, so a retry of its request mints another."""
    try:
        AuthToken.objects.filter(pk=link.link_id).update(
            is_active=False, deleted=True, deleted_at=timezone.now()
        )
    except (DatabaseError, InterfaceError):
        # The link still has last_used_at=None, so it cannot be used and a
        # retry will retire it and send a fresh link.
        logger.warning(_EMAIL_FAILED, reason="database")


def enqueue_password_reset(email: str) -> None:
    # The request time goes with the address: the worker mints nothing for a
    # request that a link minted since then already answers.
    requested_at = timezone.now().isoformat()
    try:
        send_password_reset_email.apply_async(
            args=(email, requested_at), dispatch_timeout_seconds=5
        )
    except Exception:  # noqa: BLE001 - dispatch boundary; fails closed with uniform 503
        logger.warning("password_reset_dispatch_failed", reason="other")
        raise PasswordResetUnavailable(_UNAVAILABLE) from None


@temporal_activity(max_retries=2, retry_delay=30, time_limit=120, queue="default")
def send_password_reset_email(email: str, requested_at: str) -> None:
    """Mail a reset link for a request made at ``requested_at`` (ISO 8601)."""
    # A console backend prints the full message instead of delivering it.
    if not email_delivery_configured():
        logger.warning(_EMAIL_FAILED, reason="mail_provider")
        raise ApplicationError(
            "Password reset email delivery is not configured.", non_retryable=True
        )
    link = None
    delivered = False
    try:
        link = issue_password_reset(
            email, datetime.fromisoformat(requested_at), delivered=False
        )
        if link is None:
            return
        email_helper(
            "Reset Password",
            "reset_password.html",
            {
                "uid": link.uid,
                "token": link.token,
                "app_url": settings.APP_URL,
                "ssl": ssl,
            },
            [link.email],
        )
        _mark_delivered(link)
        delivered = True
    except Exception as exc:  # noqa: BLE001 - activity boundary; cause can quote email
        # Only a fixed reason class and a fixed message leave this activity.
        stage = "other" if link is None else "mail_provider"
        logger.warning(_EMAIL_FAILED, reason=_failure_reason(exc, stage))
        if link is not None and not delivered:
            _withdraw(link)
        raise PasswordResetUnavailable(_UNAVAILABLE) from None
