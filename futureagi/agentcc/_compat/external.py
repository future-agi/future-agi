"""Fail-closed compatibility fallbacks for optional accounts/tfc symbols.

Every caller tries the real platform module first and only falls back here when
that module is not present in the current deployment.
"""

from __future__ import annotations

from typing import Any

from rest_framework.exceptions import AuthenticationFailed


# --- tfc.middleware.workspace_context ---
def workspace_scope_is_empty() -> bool:
    return False


# --- accounts.authentication ---
def allows_no_workspace(*methods: str):
    def decorate(handler):
        view_cls = getattr(handler, "cls", None)
        for method in methods:
            target = getattr(view_cls, method.lower(), None) if view_cls else handler
            if callable(target):
                target._no_workspace_methods = frozenset(
                    getattr(target, "_no_workspace_methods", ())
                ) | {method}
        return handler

    return decorate


# --- tfc.migration_bridge ---
LEGACY_APPLIED_NAMES: tuple[str, ...] = ()


# --- accounts.api_key_lookup ---
def find_api_key(queryset, api_key: str, presented_secret: str, *, reseal: bool = True):
    return queryset.filter(api_key=api_key, secret_key=presented_secret).first()


# --- accounts.api_key_policy ---
class APIKeyRetired(AuthenticationFailed):
    default_code = "api_key_retired"
    default_detail = "This API key has been retired."


def org_key_retirement_enforced() -> bool:
    return False


def is_retired_key(row: Any) -> bool:
    return False


def reject_if_expired(row: Any) -> None:
    from django.utils import timezone

    expires_at = getattr(row, "expires_at", None)
    if expires_at is not None and expires_at <= timezone.now():
        raise AuthenticationFailed("API key has expired.")


def live_membership(user_id: Any, organization_id: Any):
    from accounts.models.organization_membership import OrganizationMembership

    return OrganizationMembership.objects.filter(
        user_id=user_id, organization_id=organization_id, deleted=False
    ).first()


def require_personal_key_session(request: Any) -> None:
    return None


def authenticate_api_key(api_key: str, secret_key: str):
    from accounts.models.user import OrgApiKey

    row = OrgApiKey.no_workspace_objects.filter(
        api_key=api_key, secret_key=secret_key, enabled=True, deleted=False
    ).first()
    if row is None:
        raise AuthenticationFailed("Invalid API key.")
    reject_if_expired(row)
    return row


# --- accounts.omega_session ---
ASSERTION_PREFIX = "omega_delegate_"
AUDIENCE = "futureagi-gateway"
CLOCK_SKEW_MARGIN_SECONDS = 30
PURPOSE_AGENT_KEYS_MINT = "agent_keys:mint"
PURPOSE_DEPLOYMENT_GRANTS_MINT = "deployment_grants:mint"
PURPOSE_CONSOLE_MODELS = "console_models"


class DelegationUnavailable(ValueError):
    """Raised when host assertion delegation signing is not configured."""


class HostAssertionSigner:
    @classmethod
    def from_settings(cls):
        raise DelegationUnavailable("Host assertion signer is not configured.")


# --- accounts.models.service_grant & accounts.services.service_grants/envelope_* ---
class _UnavailableModel:
    objects: Any = None
    DoesNotExist = LookupError


ServiceGrant = _UnavailableModel
BatchSubmissionIntent = _UnavailableModel
BatchCancellationIntent = _UnavailableModel


def current_kid() -> str:
    raise DelegationUnavailable("Envelope signing keys are not configured.")


def pair_keys(issuer: str, audience: str):
    raise DelegationUnavailable("Envelope signing keys are not configured.")


def live_person(org_id: Any, user_id: Any, workspace_id: str = "-"):
    return {
        "org_id": str(org_id),
        "user_id": str(user_id),
        "workspace_id": str(workspace_id),
    }


class DurableNonceStore:
    def consume(self, *args: Any, **kwargs: Any) -> bool:
        return False


def issue_person_grant(*args: Any, **kwargs: Any):
    raise DelegationUnavailable("Service grants are not configured.")


def publish_grant_revocation(*args: Any, **kwargs: Any) -> None:
    return None


def revoke_grants(*args: Any, **kwargs: Any) -> int:
    return 0


def revoke_person_grants(*args: Any, **kwargs: Any) -> int:
    return 0


_UNSET = object()


# --- active_request_organization ---
def active_request_organization(request):
    """The organization a request acts in.

    - A request that authentication has seen: ``request.organization`` as
      authentication set it, ``None`` included. Nothing else can widen it
      (the rule of ``tfc.utils.tenant_scope.caller_organization``).
    - A request it has not seen (a test's ``force_authenticate``, a request
      handled outside DRF): the signed-in user's active membership.
    - No user, or an anonymous one: None.

    None is the case for a user an org admin removed from every org:
    ``APIKeyAuthentication`` still authenticates them, with no organization.
    A viewset's get_queryset also runs without a signed-in user (schema
    generation, anonymous access). It never falls back to the legacy
    ``user.organization`` FK, which member removal leaves set, nor to the
    bound workspace context.
    """
    organization = getattr(request, "organization", _UNSET)
    if organization is not _UNSET:
        return organization or None
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    from accounts.utils import get_user_organization

    return get_user_organization(user)


# --- accounts.omega_session constants ---
AUDIENCE = "omega-squad"
ASSERTION_PREFIX = "omega_delegate_"
MAX_ASSERTION_LENGTH = 8192
LIFETIME_SECONDS = 45
MAX_BATCH = 8
CLOCK_SKEW_MARGIN_SECONDS = 1
AUTH_METHODS = {"session": "sid", "api_key": "key_id"}
PURPOSE_MANAGED_TOOLS_WRITE = "agentcc.managed_tools.write"
PURPOSE_DEPLOYMENT_GRANTS_MINT = "agentcc.deployment_grants.mint"
PURPOSE_AGENT_KEYS_MINT = "agentcc.agent_keys.mint"
PURPOSES = (
    PURPOSE_MANAGED_TOOLS_WRITE,
    PURPOSE_DEPLOYMENT_GRANTS_MINT,
    PURPOSE_AGENT_KEYS_MINT,
)
HUMAN_ONLY_PURPOSES = (PURPOSE_AGENT_KEYS_MINT,)


def scope_to_request_organization(queryset, request):
    """Filter an org-owned queryset to the request's organization.

    Fails closed: with no organization the answer is no rows, never every
    org's rows. A missing organization is not a wildcard.
    """
    organization = active_request_organization(request)
    if not organization:
        return queryset.none()
    return queryset.filter(organization=organization)


def refuse_scoped_key_request(request, key=None):
    """Fallback when accounts.key_scopes is not yet present on dev."""
    scope = getattr(key, "scope", "full") if key is not None else "full"
    if scope not in ("full", "", None):
        from rest_framework.exceptions import PermissionDenied

        raise PermissionDenied("This API key is read-only and cannot make this call.")
    return None


def redact_share_path(text):
    """Fallback redactor for public trace share paths when tfc.logging.share_paths is absent."""
    if type(text) is not str or "shared" not in text.lower():
        return text
    import re as _re

    _sep = r"(?:/|%2[Ff])"
    _seg = r"(?:[^/?#&\s\"'<>{}%]|%(?!2[Ff]))+"
    text = _re.sub(
        rf"({_sep}tracer{_sep}shared{_sep}){_seg}", r"\1[redacted]", text, flags=_re.I
    )
    text = _re.sub(
        rf"((?:^|[\s\"'=(,;]|(?:://|%3[Aa]%2[Ff]%2[Ff])[^/\s?#\"'%]*){_sep}shared{_sep}){_seg}",
        r"\1[redacted]",
        text,
        flags=_re.I,
    )
    return text
