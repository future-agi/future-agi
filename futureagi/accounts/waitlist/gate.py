"""The launch waitlist gate: switches, the per-org check and the open routes."""

from __future__ import annotations

import uuid
from typing import Any

import structlog
from django.conf import settings
from rest_framework.exceptions import PermissionDenied

from accounts.models.organization import Organization
from accounts.models.waitlist import WaitlistSettings
from tfc.constants.email import normalize_email_domain
from tfc.ee_loader import is_cloud_env
from tfc.routers import force_primary
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.error_codes import get_error_message
from tfc.utils.path_redaction import redact_token_path

logger = structlog.get_logger(__name__)

# Resolved URL patterns (ResolverMatch.route), not request paths. No prefixes:
# every other route is gated, including any endpoint added later.
WAITLIST_OPEN_ROUTES = frozenset(
    {
        "accounts/user-info/",
        "accounts/onboarding/",
        "accounts/waitlist/",
        "accounts/waitlist/post/",
        "accounts/token/",
        "accounts/token/refresh/",
        "accounts/logout/",
        "accounts/signup/",
        "accounts/password-reset-initiate/",
        "accounts/password-reset-confirm/<uidb64>/<token>/",
        "accounts/accept-invitation/<uidb64>/<token>/",
        "accounts/config/",
        "accounts/aws-marketplace/verify-token/",
        "accounts/aws-marketplace/signup/",
        "accounts/gcp-marketplace/verify-token/",
        "accounts/gcp-marketplace/signup/",
    }
)


class Waitlisted(PermissionDenied):
    default_code = ApiErrorCode.WAITLISTED.value
    default_detail = get_error_message("WAITLISTED")


def waitlist_env_enabled() -> bool:
    """The deploy switch. Never on outside Future AGI Cloud."""
    return bool(settings.LAUNCH_WAITLIST_ENABLED) and is_cloud_env(
        settings.CLOUD_DEPLOYMENT
    )


def waitlist_active() -> bool:
    """New signups are gated and gated orgs are refused."""
    return waitlist_env_enabled() and WaitlistSettings.load().enabled


def org_is_gated(org: Organization | uuid.UUID | str | None) -> bool:
    """Read per request; a True on the instance is re-read on the primary."""
    if org is None or not waitlist_env_enabled():
        return False
    if isinstance(org, Organization):
        # The flag only ever goes True -> False, so a False is trusted as is.
        if not org.waitlist_gated:
            return False
        org_id: Any = org.pk
    else:
        try:
            org_id = uuid.UUID(str(org))
        except (AttributeError, TypeError, ValueError):
            # Not an org id, so no org it could name is gated.
            return False
    if not WaitlistSettings.load().enabled:
        return False
    with force_primary():
        return Organization.objects.filter(pk=org_id, waitlist_gated=True).exists()


def is_waitlist_open_request(request: Any) -> bool:
    """Open only by the view Django resolved; no resolver match means gated."""
    match = getattr(request, "resolver_match", None)
    return getattr(match, "route", None) in WAITLIST_OPEN_ROUTES


def enforce_waitlist_gate(request: Any, organization: Organization | None) -> None:
    """Raise ``Waitlisted`` (403 ``waitlisted``) for a gated org outside the open routes."""
    if not waitlist_env_enabled() or is_waitlist_open_request(request):
        return
    if organization is not None and org_is_gated(organization):
        logger.info(
            "access_denied",
            reason="waitlisted",
            organization_id=str(organization.id),
            path=redact_token_path(getattr(request, "path_info", None) or ""),
        )
        raise Waitlisted()


def signup_is_gated(email: str, *, email_verified: bool) -> bool:
    """Whether a self-serve signup joins the waitlist. Only a verified address is exempt."""
    if not waitlist_active():
        return False
    if not email_verified:
        return True
    allowed = WaitlistSettings.load().allowed_domains or []
    return normalize_email_domain(email) not in set(allowed)
