from datetime import datetime, timedelta

import structlog
from django.http import JsonResponse
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from tfc.utils.api_errors import build_error_envelope

logger = structlog.get_logger(__name__)

_TWO_FACTOR_GRACE_ATTR = "_two_factor_grace_ends"

EXEMPT_2FA_PATHS = (
    "/accounts/2fa/",
    "/accounts/passkey/",
    "/accounts/passkeys/",
    "/accounts/user-info/",
    # The Profile page, where the second factor is set up, reads the caller's
    # own name, address and password state.
    "/accounts/get-user-profile-details/",
    "/accounts/logout/",
    "/accounts/token/",
    "/accounts/organizations/",
)


def _user_has_2fa(user):
    """Check if user has 2FA via fresh DB queries (avoids stale cached relations)."""
    from accounts.models.totp_device import UserTOTPDevice
    from accounts.models.webauthn_credential import WebAuthnCredential

    has_totp = UserTOTPDevice.objects.filter(user=user, confirmed=True).exists()
    if has_totp:
        return True
    return WebAuthnCredential.objects.filter(user=user).exists()


def is_2fa_exempt_path(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in EXEMPT_2FA_PATHS)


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


def evaluate_org_2fa_policy(
    user,
    org,
    *,
    path: str = "",
    api_key=None,
    has_2fa: bool | None = None,
) -> tuple[str, datetime | None]:
    """Evaluate organization-required 2FA policy for a resolved ``(user, org)``.

    Returns ``("allow", None)``, ``("grace", grace_end)``, or ``("deny", None)``.
    Machine organization API keys (system, coding agent, RL trainer) are exempt
    because they are non-human automation credentials, never checked against
    the acting user's second factor; minting or revealing one needs the
    caller's own second factor instead (``org_requires_caller_2fa``). Dashboard
    bearer tokens, personal API keys (including Langfuse Basic auth), and
    MCP/Falcon user sessions are all enforced.
    """
    from accounts.services.api_key_user import TWO_FACTOR_EXEMPT_KEY_TYPES

    if user is None or not getattr(user, "is_authenticated", False):
        return "allow", None
    if (
        api_key is not None
        and getattr(api_key, "type", None) in TWO_FACTOR_EXEMPT_KEY_TYPES
    ):
        return "allow", None
    if path and is_2fa_exempt_path(path):
        return "allow", None
    if not org or not getattr(org, "require_2fa", False):
        return "allow", None
    if has_2fa is None:
        has_2fa = _user_has_2fa(user)
    if has_2fa:
        return "allow", None

    grace_end = org_2fa_grace_end(org)
    if grace_end is not None and timezone.now() < grace_end:
        return "grace", grace_end

    return "deny", None


def two_factor_required_envelope() -> dict:
    return build_error_envelope(
        "2FA required",
        status_code=403,
        code="2fa_required",
        error_type="permission_error",
    )


def enforce_org_2fa_for_request(
    user,
    org,
    *,
    request=None,
    path: str = "",
    api_key=None,
    has_2fa: bool | None = None,
) -> None:
    """Enforce org-required 2FA after DRF auth or before MCP/Falcon dispatch.

    - Within grace period: records ``grace_end`` on the underlying HTTP request
      so ``Require2FAMiddleware`` attaches ``X-2FA-Required`` and
      ``X-2FA-Grace-Ends`` response headers.
    - After grace period: raises ``PermissionDenied`` (HTTP 403) with the
      standard ``2fa_required`` error envelope before any view query executes.
    """
    effective_path = path or (
        getattr(request, "path", "") if request is not None else ""
    )
    effective_key = (
        api_key
        if api_key is not None
        else (getattr(request, "org_api_key", None) if request is not None else None)
    )
    decision, grace_end = evaluate_org_2fa_policy(
        user,
        org,
        path=effective_path,
        api_key=effective_key,
        has_2fa=has_2fa,
    )
    if decision == "grace" and request is not None and grace_end is not None:
        http_request = getattr(request, "_request", request)
        setattr(http_request, _TWO_FACTOR_GRACE_ATTR, grace_end)
        return
    if decision == "deny":
        raise PermissionDenied(
            detail=two_factor_required_envelope(),
            code="2fa_required",
        )


class Require2FAMiddleware:
    """If the user's organization requires 2FA and the user doesn't have it,
    restrict access to non-2FA-setup endpoints after the grace period.
    """

    EXEMPT_PATHS = list(EXEMPT_2FA_PATHS)

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        decision, grace_end = evaluate_org_2fa_policy(
            getattr(request, "user", None),
            getattr(request, "organization", None),
            path=getattr(request, "path", ""),
            api_key=getattr(request, "org_api_key", None),
        )
        if decision == "deny":
            return JsonResponse(two_factor_required_envelope(), status=403)

        response = self.get_response(request)
        effective_grace = grace_end or getattr(request, _TWO_FACTOR_GRACE_ATTR, None)
        if effective_grace is not None:
            response["X-2FA-Required"] = "grace-period"
            response["X-2FA-Grace-Ends"] = effective_grace.isoformat()
        return response
