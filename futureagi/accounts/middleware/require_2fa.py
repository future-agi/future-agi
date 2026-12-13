from datetime import datetime, timedelta

import structlog
from django.http import JsonResponse
from django.utils import timezone

from tfc.utils.api_errors import build_error_envelope

logger = structlog.get_logger(__name__)


def _user_has_2fa(user):
    """Check if user has 2FA via fresh DB queries (avoids stale cached relations)."""
    from accounts.models.totp_device import UserTOTPDevice
    from accounts.models.webauthn_credential import WebAuthnCredential

    has_totp = UserTOTPDevice.objects.filter(user=user, confirmed=True).exists()
    if has_totp:
        return True
    return WebAuthnCredential.objects.filter(user=user).exists()


def org_2fa_grace_end(org) -> datetime | None:
    """When the organization's Require-2FA grace period ends.

    ``require_2fa_enforced_at`` plus ``require_2fa_grace_period_days``, or
    ``None`` when the policy has no enforcement start.
    """
    enforced_at = getattr(org, "require_2fa_enforced_at", None)
    if not enforced_at:
        return None
    grace_end: datetime = enforced_at + timedelta(
        days=org.require_2fa_grace_period_days
    )
    return grace_end


def org_requires_caller_2fa(user, org) -> bool:
    """Whether ``user`` must set up a second factor before acting here.

    True when ``org`` has its Require-2FA policy on and ``user`` has neither a
    confirmed authenticator app nor a passkey. The grace period counts as on:
    revealing the organization's system key or minting a machine key (system,
    coding agent, RL trainer) needs the caller's own second factor from the
    moment the policy is switched on, because those keys are never checked
    against a second factor later.
    """
    if not org or not getattr(org, "require_2fa", False):
        return False
    return not _user_has_2fa(user)


def evaluate_org_2fa(request, user, org) -> tuple[str, datetime | None]:
    """Evaluate organization 2FA enforcement for an authenticated request.

    Returns:
        ("allow", None) when the request is allowed without warning,
        ("grace", grace_end) when within the organization grace period,
        ("block", None) when the grace period has expired and 2FA is missing.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return "allow", None

    path = getattr(request, "path", "") or ""
    if any(path.startswith(p) for p in Require2FAMiddleware.EXEMPT_PATHS):
        return "allow", None

    if not org or not getattr(org, "require_2fa", False):
        return "allow", None

    if _user_has_2fa(user):
        return "allow", None

    grace_end = org_2fa_grace_end(org)
    if grace_end is not None and timezone.now() < grace_end:
        return "grace", grace_end

    return "block", None


def org_2fa_decision_for(user, org) -> tuple[str, datetime | None]:
    """The organization Require-2FA decision for ``user`` outside Django routing.

    For an entry point with no Django request, such as the MCP endpoint. It
    gives the same answer as ``evaluate_org_2fa`` with no request path, so no
    path in ``Require2FAMiddleware.EXEMPT_PATHS`` applies.
    """
    return evaluate_org_2fa(None, user, org)


class Require2FAMiddleware:
    """If the user's organization requires 2FA and the user doesn't have it,
    restrict access to non-2FA-setup endpoints after the grace period.

    DRF endpoints authenticate after Django middleware runs, so APIKeyAuthentication
    calls evaluate_org_2fa() directly and stashes grace metadata on the underlying
    Django request for this middleware to attach response headers.
    """

    EXEMPT_PATHS = [
        "/accounts/2fa/",
        "/accounts/passkey/",
        "/accounts/passkeys/",
        "/accounts/user-info/",
        "/accounts/logout/",
        "/accounts/token/",
        "/accounts/organizations/",
        "/api/capabilities/",
        "/api/deployment-info/",
    ]

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if hasattr(request, "user") and request.user.is_authenticated:
            decision, grace_end = evaluate_org_2fa(
                request,
                request.user,
                getattr(request, "organization", None),
            )
            if decision == "block":
                return JsonResponse(
                    build_error_envelope(
                        "2FA required",
                        status_code=403,
                        code="2fa_required",
                        error_type="permission_error",
                    ),
                    status=403,
                )
            response = self.get_response(request)
            if decision == "grace" and grace_end is not None:
                response["X-2FA-Required"] = "grace-period"
                response["X-2FA-Grace-Ends"] = grace_end.isoformat()
            return response

        response = self.get_response(request)
        grace_end = getattr(request, "_two_factor_grace_ends", None)
        if grace_end is not None and "X-2FA-Required" not in response:
            response["X-2FA-Required"] = "grace-period"
            response["X-2FA-Grace-Ends"] = grace_end.isoformat()
        return response
