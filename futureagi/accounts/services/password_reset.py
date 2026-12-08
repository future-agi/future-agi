"""Issue password reset links for accounts that can sign in with a password."""

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from accounts.authentication import generate_encrypted_message
from accounts.models import User
from accounts.models.auth_token import (
    PASSWORD_RESET_ORIGIN,
    PASSWORD_RESET_PURPOSE,
    AuthToken,
    AuthTokenType,
)
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.token_service import retire_password_reset_links
from analytics.utils import MixpanelEvents, get_mixpanel_properties, track_mixpanel_event
from saml2_auth.models import SAMLMetadataModel
from tfc.settings.settings import ssl
from tfc.temporal.drop_in import temporal_activity
from tfc.utils.email import email_delivery_configured, email_helper

logger = structlog.get_logger(__name__)


def signs_in_with_sso(user) -> bool:
    """Check all live memberships, not just the account's primary organization."""
    organization_ids = OrganizationMembership.no_workspace_objects.filter(
        user=user, is_active=True
    ).values_list("organization_id", flat=True)
    return SAMLMetadataModel.no_workspace_objects.filter(
        deleted=False, is_enabled=True, organization_id__in=organization_ids
    ).exists()


def issue_password_reset(email: str) -> tuple[str, str] | None:
    with transaction.atomic():
        # Serialize issuance with other resets and password changes, including
        # the first reset when there is no token row to lock yet.
        try:
            user = User.objects.select_for_update(no_key=True).get(
                email=email, is_active=True
            )
        except User.DoesNotExist:
            return None
        if signs_in_with_sso(user):
            return None

        retire_password_reset_links(user)
        access = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
            auth_origin=PASSWORD_RESET_ORIGIN,
        )
        token = generate_encrypted_message(
            {
                "user_id": str(user.pk),
                "id": str(access.pk),
                "purpose": PASSWORD_RESET_PURPOSE,
            }
        )

    logger.info(
        "password_reset_link_issued", user_id=str(user.pk), reset_token_id=str(access.pk)
    )
    properties = get_mixpanel_properties(user=user)
    properties.pop("email", None)
    track_mixpanel_event(MixpanelEvents.RESET_PASS.value, properties)
    return urlsafe_base64_encode(force_bytes(user.pk)), token


@temporal_activity(max_retries=0, time_limit=120, queue="default")
def send_password_reset_email(email: str) -> None:
    # A console backend prints the full message instead of delivering it.
    if not email_delivery_configured():
        raise RuntimeError("Password reset email delivery is not configured.")
    try:
        issued = issue_password_reset(email)
        if issued is None:
            return
        uid, token = issued
        email_helper(
            "Reset Password",
            "reset_password.html",
            {"uid": uid, "token": token, "app_url": settings.APP_URL, "ssl": ssl},
            [email],
        )
    except Exception:
        # Temporal logs activity exceptions. Provider errors can quote the
        # recipient or the rendered message; neither belongs in that log.
        raise RuntimeError("Password reset email processing failed.") from None
