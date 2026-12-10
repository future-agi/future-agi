import base64
import hashlib
import json
import re
import time
from datetime import datetime, timedelta
from typing import Any

import structlog
from cryptography.fernet import Fernet
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import DatabaseError, InterfaceError, OperationalError
from django.http import JsonResponse
from django.utils import timezone
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework import status
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    PermissionDenied,
)
from rest_framework.response import Response

from accounts.api_key_lookup import find_api_key
from accounts.api_key_policy import authenticate_api_key, reject_if_expired
from accounts.models import OrgApiKey, User
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    PASSWORD_RESET_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.saml_credential import SamlCredentialInvalid, validate_saml_credential
from accounts.services.auth_cache import (
    cache_access_token,
    get_cached_access_token,
    matches,
    revoke_cached_access_token,
)
from accounts.services.client_usage import record_client_seen
from accounts.services.workspace_landing import resolve_user_workspace
from accounts.services.workspace_selection import accessible_workspace_selections
from tfc.ee_gating import is_oss
from tfc.permissions.utils import VIEWER_READ_ONLY_CODE, viewer_denied_message
from tfc.utils.client_ip import (  # noqa: F401 (re-exported for existing callers)
    _PRIVATE_IPV4_NETWORKS,
    _parse_client_ip,
    get_client_ip,
)
from tfc.utils.error_codes import get_error_message


WORKSPACE_WRITE_DENIED = "Write access denied to this workspace"
NO_ORGANIZATION_WRITE_DENIED = "You're not a member of any organization."
NO_ORGANIZATION_WRITE_PATHS = (
    "/accounts/organizations/create/",
    "/accounts/organizations/new/",
)
NO_ORGANIZATION_READ_PREFIX = "/accounts/"


class ViewerReadOnly(PermissionDenied):
    """403 raised when a workspace Viewer attempts a write action."""

    default_code = VIEWER_READ_ONLY_CODE

    def __init__(self, action=None, detail=None, advice=None):
        self.action = action
        super().__init__(
            detail=detail or viewer_denied_message(action=action, advice=advice),
            code=VIEWER_READ_ONLY_CODE,
        )


def workspace_write_denied(request=None, action=None, advice=None):
    """Return the appropriate 403 PermissionDenied for a blocked workspace write."""
    if action:
        return ViewerReadOnly(action=action, advice=advice)
    return PermissionDenied(
        detail=WORKSPACE_WRITE_DENIED,
        code="permission_denied",
    )
from tfc.utils.api_errors import (
    build_error_envelope,
    error_details,
    exception_code,
)

logger = structlog.get_logger(__name__)
security_logger = structlog.get_logger("saml2_auth.security")

# Postgres or Redis being slow or down says nothing about a credential.
INFRASTRUCTURE_ERRORS = (
    DatabaseError,
    InterfaceError,
    ConnectionInterrupted,
    RedisError,
)


def _has_nul(*values):
    """A credential containing a NUL byte can never match a stored one.

    PostgreSQL refuses NUL in a text value with a DataError, which the token
    path treats as an infrastructure failure and answers with a 500. Refuse it
    as an invalid credential before any lookup instead.
    """
    return any(isinstance(value, str) and "\x00" in value for value in values)


# The cache could not be reached; any other Redis error is a bug and stays a 500.
_CACHE_UNAVAILABLE_ERRORS = (
    ConnectionInterrupted,
    RedisConnectionError,
    RedisTimeoutError,
)

# Rate limiting settings with defaults
MAX_LOGIN_ATTEMPTS_PER_HOUR: int = getattr(settings, "MAX_LOGIN_ATTEMPTS_PER_HOUR", 10)
IP_BLOCK_DURATION: int = getattr(settings, "IP_BLOCK_DURATION", 3600)
RATE_LIMIT_WINDOW_SECONDS: int = 3600

ANNOTATION_QUEUE_ROLE_SCOPED_WRITE_PATHS = (
    re.compile(
        r"/model-hub/annotation-queues/[^/]+/items/" r"(?:assign|bulk-review)/?$"
    ),
    re.compile(
        r"/model-hub/annotation-queues/[^/]+/items/[^/]+/"
        r"(?:annotations/submit|complete|skip|release|review)/?$"
    ),
    re.compile(r"/model-hub/annotation-queues/[^/]+/items/[^/]+/" r"discussion/?$"),
    re.compile(
        r"/model-hub/annotation-queues/[^/]+/items/[^/]+/"
        r"discussion/comments/[^/]+(?:/reaction)?/?$"
    ),
    re.compile(
        r"/model-hub/annotation-queues/[^/]+/items/[^/]+/"
        r"discussion/[^/]+/(?:resolve|reopen)/?$"
    ),
)


def _is_annotation_queue_role_scoped_write_path(path):
    """Allow queue-role checks in the annotation views to own these writes."""
    return any(
        pattern.search(path or "")
        for pattern in ANNOTATION_QUEUE_ROLE_SCOPED_WRITE_PATHS
    )


def workspace_read_only(view_cls):
    """Mark a view whose write-method requests perform NO workspace writes.

    Some read-only endpoints use a POST body only to carry filters or a
    search query — they read, they don't mutate. Decorate those views with
    ``@workspace_read_only`` so the workspace write-permission check skips
    them and read-only roles (viewers) can reach them. A POST declared on the
    decorated class also skips the landing requirement; inherited handlers
    are not marked by this decorator.

    Prefer this over adding the path to a string allow-list: the intent
    lives at the view definition, so it cannot drift out of sync when the
    route changes, and it is impossible to add a read-only POST endpoint
    without the marker travelling with it.
    """
    view_cls.workspace_write_exempt = True
    post = vars(view_cls).get("post")
    if callable(post):
        allows_no_workspace("POST")(post)
    return view_cls


def workspace_read_only_when(predicate):
    """Authorize only matching POST bodies as reads; keep workspace selection strict.

    The predicate must validate the same read/write discriminator as the handler.
    Unlike workspace_read_only, this never exempts the whole view or an empty landing.
    """

    def decorate(handler):
        handler._workspace_read_only_when = predicate
        return handler

    return decorate


NO_ACTIVE_ORGANIZATION = "no_active_organization"


def allows_no_workspace(*methods):
    """Exempt only named methods on an account/recovery handler, never a path.

    Place above @api_view for function views; on APIViews/ViewSets decorate the
    concrete method/action. Its existing permission and ownership gates still run.
    """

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


def _view_allows_no_workspace(request):
    """Resolve the exact HTTP handler/action, independent of legacy role skips."""
    view_cls = _resolve_view_class(request)
    if view_cls is None:
        return False
    method = request.method
    callback = request.resolver_match.func
    actions = getattr(callback, "actions", None)
    if actions is not None:
        if not isinstance(actions, dict):
            return False
        name = actions.get(method.lower())
    else:
        name = method.lower()
    if not isinstance(name, str):
        return False
    handler = getattr(view_cls, name, None)
    return method in getattr(handler, "_no_workspace_methods", ()) or (
        method == "POST" and getattr(handler, "_read_query_post", False) is True
    )


def allows_no_organization(view):
    """Mark a view that serves an account with no organization.

    Authentication answers 403 ``no_active_organization`` when it resolves no
    organization for a signed-in account (an account whose membership rows
    are all inactive or removed: e-mail, OAuth and SSO sign-ups all create the
    account's first organization), unless the view handling the request
    carries this marker. Mark only the views such an account needs: signing
    in and out, its own profile, and creating, choosing or joining an
    organization. Works on a view class and on a function view built by
    ``@api_view`` (place it above ``@api_view``).

    A view that only a signed-out visitor reaches needs no marker: a request
    without credentials never reaches this check. The AWS and GCP Marketplace
    sign-up endpoints are such views; the register page that calls them is
    shown only to signed-out visitors (``GuestGuard``).
    """
    view_cls = getattr(view, "cls", view)
    view_cls.allows_no_organization = True
    # Account recovery also works without a landing, but only for the concrete
    # handlers declared now. A future write/action does not inherit a wildcard.
    for method in ("post", "put", "patch", "delete"):
        handler = vars(view_cls).get(method)
        if callable(handler):
            allows_no_workspace(method.upper())(handler)
    return view


def _view_allows_no_organization(request):
    """Fail-closed: a view that cannot be resolved does not carry the marker."""
    return getattr(_resolve_view_class(request), "allows_no_organization", False)


def _require_an_organization(request):
    """Refuse a signed-in request that resolved no organization.

    The organization context comes only from an active membership. Views that
    serve an account without one carry ``@allows_no_organization``.
    """
    if getattr(request, "organization", None) is not None:
        return
    if _view_allows_no_organization(request):
        return
    raise PermissionDenied(
        "This account has no active organization membership.",
        code=NO_ACTIVE_ORGANIZATION,
    )


def _resolve_view_class(request):
    """Return the class-based view handling this request, if resolvable.

    Django attaches ``.cls`` to the function produced by ``View.as_view()``;
    by the time authentication runs the URL is already resolved, so
    ``request.resolver_match`` is populated.
    """
    match = getattr(request, "resolver_match", None)
    return getattr(getattr(match, "func", None), "cls", None)


def _is_dataset_access_request(request):
    # Only this resolved self-service handler, never its management PUT.
    from model_hub.views.dataset_share import DatasetAccessView

    return (
        request.method == "POST" and _resolve_view_class(request) is DatasetAccessView
    )


def _is_workspace_write_exempt_view(request):
    """Honor legacy read-only views or the exact resolved read-POST handler.

    Fail-closed: if the view cannot be resolved, returns ``False`` so the
    write check still runs — a resolution failure can never grant write
    access.
    """
    view_cls = _resolve_view_class(request)
    if getattr(view_cls, "workspace_write_exempt", False) or _is_read_query_post(
        request
    ):
        return True
    if view_cls is None or getattr(request, "method", None) != "POST":
        return False
    callback = request.resolver_match.func
    # Conditional previews opt in on a concrete APIView POST, not every action.
    if hasattr(callback, "actions"):
        return False
    predicate = getattr(
        getattr(view_cls, "post", None), "_workspace_read_only_when", None
    )
    return callable(predicate) and predicate(request) is True


def _is_read_query_post(request):
    """Only the concrete, resolved read-query POST is a read, not every exemption."""
    view_cls = _resolve_view_class(request)
    if view_cls is None or getattr(request, "method", None) != "POST":
        return False
    callback = request.resolver_match.func
    if hasattr(callback, "actions"):
        if not isinstance(callback.actions, dict):
            return False
        handler_name = callback.actions.get("post")
    else:
        handler_name = "post"
    if not isinstance(handler_name, str):
        return False
    return (
        getattr(getattr(view_cls, handler_name, None), "_read_query_post", False)
        is True
    )


WORKSPACE_ACCOUNT_ROUTES = frozenset(
    {
        "switch_workspace",
        "switch_organization",
        "update-user-full-name",
        "user-onboarding",
        "user-logout",
        "2fa_status",
        "2fa_totp_setup",
        "2fa_totp_confirm",
        "2fa_totp_disable",
        "2fa_verify_totp",
        "2fa_verify_recovery",
        "2fa_verify_passkey_options",
        "2fa_verify_passkey",
        "2fa_recovery_codes",
        "2fa_recovery_regenerate",
        "passkey_register_options",
        "passkey_register_verify",
        "passkey_list",
        "passkey_detail",
        "passkey_auth_options",
        "passkey_auth_verify",
    }
)


def _is_workspace_write(request):
    return request.method in {
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
    } and not _is_read_query_post(request)


def _workspace_selection_optional(request):
    # No-workspace markers alone are NOT enough: key creation can carry that
    # marker but still consumes request.workspace when a landing exists.
    return _view_allows_no_organization(request) or _is_workspace_account_route(request)


def _is_workspace_account_route(request):
    match = getattr(request, "resolver_match", None)
    route = getattr(match, "url_name", None)
    # Listing accessible destinations is navigation, not a read of the stale
    # selected workspace. Keep this exemption exact to the registered read.
    return route in WORKSPACE_ACCOUNT_ROUTES or (
        route == "workspace_list" and request.method in {"GET", "HEAD"}
    )


def _refuse_unavailable_workspace(request):
    return _is_workspace_write(request) and not _workspace_selection_optional(request)


class ServiceEnvelopeEvalAuthentication(BaseAuthentication):
    """The gateway service credential is valid only on standalone eval."""

    def authenticate_header(self, request):
        return "ServiceEnvelope"

    def authenticate(self, request):
        if "X-FA-Envelope" not in request.headers:
            return None
        from accounts.services.eval_envelope import authenticate_eval
        from tfc.service_envelope import EnvelopeRejected

        try:
            return authenticate_eval(request)
        except (EnvelopeRejected, PermissionDenied) as exc:
            raise AuthenticationFailed("service_envelope_rejected") from exc


def is_coding_agent_key(request) -> bool:
    """Whether ``request`` authenticated with a coding agent's key."""
    org_api_key = getattr(request, "org_api_key", None)
    return org_api_key is not None and org_api_key.type == "coding_agent"


def is_browser_session(request) -> bool:
    """Whether ``request`` authenticated as a person's signed-in session: the JWT branch of
    ``APIKeyAuthentication``, whose ``request.auth`` is the token. An allowlist, so a new
    way in, a subclass included, is not a session: an API key's ``request.auth`` is None,
    and an MCP call is forced in (``ForcedAuthentication``) with none either."""
    authenticator = getattr(request, "successful_authenticator", None)
    return (
        type(authenticator) is APIKeyAuthentication
        and isinstance(getattr(request, "auth", None), str)
        and bool(request.auth)
        and getattr(request, "org_api_key", None) is None
    )


class APIKeyAuthentication(BaseAuthentication):
    # Only the RL front door's authenticator turns this on: a trainer key is refused
    # everywhere else, so a trainer holding one cannot reach the held-out test split.
    accepts_rl_trainer_keys = False

    def authenticate_header(self, request):
        return "ApiKey"

    def _refuse_key_type(self, request, org_api_key):
        """Raise if ``org_api_key``'s type may not make ``request``."""
        # An ingest key lives inside a customer's untrusted process and may
        # only write spans to the collector; refused before a user is chosen
        # so it can never act as the organisation's system user.
        if org_api_key.type == "ingest":
            raise AuthenticationFailed("ingest keys cannot call the API")
        # The platform's own per-workspace key only sends spans to the
        # collector.
        if org_api_key.type == "platform_emit":
            raise AuthenticationFailed("platform emit keys cannot call the API")
        # A coding agent's key runs on the developer's machine beside the
        # agent being fixed; it may make only its loop's calls, on its own
        # environment.
        if org_api_key.type == "coding_agent":
            # Imported here: accounts cannot depend on simulate at load.
            from simulate.authentication import refuse_coding_agent_request

            refuse_coding_agent_request(request, org_api_key)
        if org_api_key.type == "rl_trainer" and not self.accepts_rl_trainer_keys:
            raise PermissionDenied(
                "An RL trainer key cannot make this call",
                code="rl_trainer_route_refused",
            )

    def _bind_user_context(self, user, auth_scope=None):
        """Bind user context to structlog for all subsequent logs in this request."""
        structlog.contextvars.bind_contextvars(user_id=str(user.id))
        if auth_scope is not None:
            structlog.contextvars.bind_contextvars(
                organization_id=str(auth_scope.org_id)
            )
            return
        if hasattr(user, "email") and user.email:
            structlog.contextvars.bind_contextvars(user_email=user.email)
        if hasattr(user, "organization") and user.organization:
            structlog.contextvars.bind_contextvars(
                organization_id=str(user.organization.id)
            )

    def _decode_bearer(self, token):
        return decode_token(token)

    def _find_api_key(self, queryset, api_key, secret_key):
        return find_api_key(queryset, api_key, secret_key)

    def _reject_if_expired(self, org_api_key):
        """Refuse an expired key with its own answer; the key policy owns the rule."""
        reject_if_expired(org_api_key)

    def authenticate(self, request):
        scheme = request.META.get("HTTP_AUTHORIZATION", "").split()
        if scheme and scheme[0].lower() == "context":
            # Only explicitly opted-in purpose views accept isolated credentials.
            # Do not fall back to a broad key or select an organization's user.
            raise AuthenticationFailed(
                "Context credentials are not accepted on this endpoint.",
                code="credential_operation_forbidden",
            )
        # Check for JWT token first
        auth_token = (
            request.META.get("HTTP_AUTHORIZATION", "")
            .replace("Bearer", "")
            .replace(" ", "")
        )

        if auth_token:
            if _has_nul(auth_token):
                raise AuthenticationFailed("Invalid token")
            try:
                user, token, auth_scope = self._decode_bearer(auth_token)
                # An account with no active membership still authenticates,
                # but only views marked @allows_no_organization serve it
                # (_require_an_organization below).
                # Validate that user is active
                if not user.is_active:
                    raise AuthenticationFailed("User account is inactive")
                # Validate that organization is active

                # Bind user context for structured logging
                request.auth_scope = auth_scope
                # decode_token validates a live browser access-session row; API
                # pairs, OAuth tool tokens and service identities never set this.
                request.credential_provenance = "interactive_session"
                self._bind_user_context(user, auth_scope)

                # Set workspace context after JWT authentication
                self._set_workspace_context(request, user)
                _require_an_organization(request)
                return user, token
            except SamlCredentialInvalid as exc:
                security_logger.warning(
                    "saml_credential_denied", reason=exc.reason, transport="http"
                )
                raise
            except (PermissionDenied, *INFRASTRUCTURE_ERRORS):
                raise  # Authorization denials and database or cache failures are not bad tokens.
            except AuthenticationFailed:
                # A refused token already carries its message; decode_token logs it.
                raise
            except Exception as e:
                logger.warning(
                    "auth_bearer_unexpected_error", error_type=type(e).__name__
                )
                raise AuthenticationFailed(f"Invalid Token parsed: {e}") from e

        # Fallback to API key authentication
        api_key = request.headers.get("X-Api-Key")
        secret_key = request.headers.get("X-Secret-Key")

        if not api_key or not secret_key:
            return None
        return self._authenticate_key_pair(request, api_key, secret_key)

    def _authenticate_key_pair(self, request, api_key, secret_key):
        """The user an organization API key pair acts as, with every key refusal applied."""
        if _has_nul(api_key, secret_key):
            raise AuthenticationFailed("Invalid API key")
        try:
            # Look the key up by its public id; the secret is checked against its
            # keyed hash in constant time (accounts/api_key_lookup.py, L03).
            org_api_key = authenticate_api_key(
                api_key,
                secret_key,
                workspace_unavailable_on_write=_refuse_unavailable_workspace(request),
                coding_agent_request=request,
            )
            user = (
                org_api_key.minted_by
                if org_api_key.type == "coding_agent"
                else org_api_key.user
            )

            # Store the API key info in request for workspace context
            request.org_api_key = org_api_key

            # Bind user context for structured logging
            self._bind_user_context(user)

            # Set workspace context after API key authentication
            self._set_workspace_context(request, user)
            record_client_seen(
                getattr(request, "workspace", None),
                request.headers.get("User-Agent"),
                api_key_type=org_api_key.type,
            )
            return user, None
        except OrgApiKey.DoesNotExist as e:
            raise AuthenticationFailed("Invalid API key or secret key") from e

    @staticmethod
    def _bind_request_scope(request, *, organization, workspace):
        request.organization = organization
        request.workspace = workspace
        # Response middleware receives the underlying Django request, not DRF's wrapper.
        http_request = getattr(request, "_request", request)
        http_request._authenticated_request_scope = (organization, workspace)

    def _set_workspace_context(self, request, user):
        """Bind the authorized scope for views, response middleware and model code."""
        from tfc.middleware.workspace_context import set_workspace_context
        from tfc.utils.tenant_scope import (
            acts_in_organization,
            align_legacy_organization,
        )

        # --- Step 1: Resolve current organization ---
        organization = self._resolve_organization(request, user)

        # The organization context comes only from an active membership: the
        # in-memory user record must not name an organization the account
        # can no longer act in.
        align_legacy_organization(user, organization)

        if not organization:
            if not request.path.startswith(NO_ORGANIZATION_READ_PREFIX) or (
                _is_workspace_write(request)
                and not request.path.startswith(NO_ORGANIZATION_WRITE_PATHS)
            ):
                logger.info(
                    "access_denied",
                    reason="no_organization",
                    user_id=str(user.id),
                    path=request.path,
                    method=request.method,
                )
                raise PermissionDenied(NO_ORGANIZATION_WRITE_DENIED)
            self._bind_request_scope(request, organization=None, workspace=None)
            set_workspace_context(
                workspace=None, organization=None, user=user, require_workspace=True
            )
            return

        # An API key names its organization (every other source above already
        # requires an active membership); the account acting for the key must
        # still act in it. Refused here, before the workspace lookup runs.
        if getattr(request, "org_api_key", None) is not None and not (
            acts_in_organization(user, organization)
        ):
            raise PermissionDenied("Access denied to this workspace")

        # --- Step 2: Resolve workspace within that org ---
        workspace = self._get_requested_workspace(request, user, organization)

        if not workspace:
            if getattr(request, "auth_scope", None) is not None:
                workspace = self._get_scoped_default_workspace(user, organization)
            else:
                workspace = self._get_user_default_workspace(user, organization)

        # A bound session must resolve an accessible workspace (742s/T-048).
        # A global org role is not permission to run a workspace-less request.
        if workspace is None and getattr(request, "auth_scope", None) is not None:
            request.workspace = None
            request.organization = organization
            set_workspace_context(
                workspace=None,
                organization=organization,
                user=user,
                require_workspace=True,
            )
            raise PermissionDenied(
                "This session has no accessible workspace in its organization.",
                code="workspace_required",
            )

        # Check workspace access permissions
        if workspace and not self._user_has_workspace_access(user, workspace):
            raise PermissionDenied("Access denied to this workspace")

        is_write = _is_workspace_write(request)
        # Empty landing is not permission to insert NULL-workspace data, even
        # for global org roles. Exemptions require a resolved handler/method
        # marker (including account/recovery), a read-query POST marker, or a
        # workspace_read_only POST marker. Each handler owns its authorization.
        # Legacy role-check path skips below must never waive this boundary.
        if is_write and workspace is None and not _view_allows_no_workspace(request):
            raise PermissionDenied(
                "This request needs an accessible workspace.",
                code="workspace_required",
            )

        # Check write permissions for write operations
        # These resolved account routes skip workspace write checks because they:
        # - Don't modify workspace data (switch operations, profile updates)
        # - Or need to be accessible regardless of workspace role
        should_skip_write_check = (
            _is_workspace_write_exempt_view(request)
            or _is_workspace_account_route(request)
            or _is_annotation_queue_role_scoped_write_path(request.path)
            or _is_dataset_access_request(request)
        )

        if is_write and not should_skip_write_check and workspace is not None:
            if not self._can_write_to_workspace(user, workspace):
                raise PermissionDenied("Write access denied to this workspace")

        # Per-request attributes (safe, no race condition)
        self._bind_request_scope(
            request, organization=organization, workspace=workspace
        )
        # None means no accessible workspace, never an unscoped data query.
        # Organization-level operations remain available without a landing.
        set_workspace_context(
            workspace=workspace,
            organization=organization,
            user=user,
            require_workspace=True,
        )

    def _resolve_organization(self, request, user):
        """Resolve the current organization for this request.

        Explicit header/query selectors must be accessible and agree with any
        credential binding. Only an absent selector permits config, active
        membership, then truly legacy organization fallback.
        """
        from accounts.models.organization_membership import OrganizationMembership

        logger = structlog.get_logger("auth.resolve_org")
        requested_org_ids = [
            value
            for value in (
                request.headers.get("X-Organization-Id"),
                request.GET.get("organization_id"),
            )
            if value is not None
        ]

        auth_scope = getattr(request, "auth_scope", None)
        if auth_scope is not None:
            if any(
                str(org_id) != str(auth_scope.org_id) for org_id in requested_org_ids
            ):
                raise PermissionDenied(
                    "This session is bound to the organization that signed you in",
                    code="saml_scope_conflict",
                )
            return Organization.objects.get(id=auth_scope.org_id)

        # Do not distinguish absent rows, malformed IDs or missing membership
        # in the response, and never substitute a different write destination.
        unavailable = PermissionDenied(
            "The selected organization is unavailable. Select an accessible organization and retry.",
            code="organization_unavailable",
        )
        try:
            requested_org_ids = [
                Organization._meta.pk.to_python(value) for value in requested_org_ids
            ]
        except (ValidationError, ValueError, TypeError):
            raise unavailable from None
        if len(set(requested_org_ids)) > 1:
            raise unavailable

        # A key stays pinned to its own org, even if its owner can access others.
        if hasattr(request, "org_api_key") and request.org_api_key:
            org = request.org_api_key.organization
            if any(org_id != org.pk for org_id in requested_org_ids):
                raise unavailable
            logger.debug("org_resolved", source="api_key", org_id=str(org.pk))
            return org

        if requested_org_ids:
            try:
                org = Organization.objects.get(id=requested_org_ids[0])
            except Organization.DoesNotExist:
                raise unavailable from None
            if not user.can_access_organization(org):
                raise unavailable
            logger.debug("org_resolved", source="explicit", org_id=str(org.pk))
            return org

        # 3. Last-switched org from user config
        # Read config fresh from DB since the cached user object (from token
        # cache) may have stale config after an org switch.
        from accounts.models import User as UserModel

        fresh_config = (
            UserModel.objects.filter(pk=user.pk)
            .values_list("config", flat=True)
            .first()
        ) or {}
        config_org_id = fresh_config.get("currentOrganizationId") or fresh_config.get(
            "selected_organization_id"
        )
        if config_org_id:
            try:
                org = Organization.objects.get(id=config_org_id)
                if user.can_access_organization(org):
                    logger.debug("org_resolved", source="config", org_id=str(org.id))
                    return org
            except (Organization.DoesNotExist, ValueError):
                pass
            # Stale config — fall through

        # 4. First active membership (source of truth)
        first_membership = (
            OrganizationMembership.no_workspace_objects.filter(
                user=user, is_active=True
            )
            .select_related("organization")
            .first()
        )
        if first_membership:
            logger.debug(
                "org_resolved",
                source="membership",
                org_id=str(first_membership.organization_id),
            )
            return first_membership.organization

        # 5. Legacy fallback: user.organization FK (for old accounts without membership records)
        # Only use if user has no membership rows at all, in any state (truly
        # legacy account): an inactive or removed row grants nothing.
        from tfc.utils.tenant_scope import has_membership_rows

        if user.organization and not has_membership_rows(user):
            logger.debug(
                "org_resolved", source="user_fk", org_id=str(user.organization_id)
            )
            return user.organization

        logger.warning("org_resolved", source="none", user_id=str(user.id))
        return None

    def _get_requested_workspace(self, request, user, organization):
        """Get the requested workspace from headers, query params, or API key."""

        auth_scope = getattr(request, "auth_scope", None)
        if auth_scope is not None:
            workspace_id = request.headers.get("X-Workspace-Id") or request.GET.get(
                "workspace_id"
            )
            if not workspace_id:
                return None
            workspace = Workspace.objects.filter(
                id=workspace_id, organization_id=auth_scope.org_id, is_active=True
            ).first()
            if workspace is None or not self._user_has_workspace_access(
                user, workspace
            ):
                raise PermissionDenied(
                    "This session is bound to the organization that signed you in",
                    code="saml_scope_conflict",
                )
            return workspace

        is_write = _is_workspace_write(request)
        selection_optional = _workspace_selection_optional(request)
        refuse_unavailable = is_write and not selection_optional

        # A pinned credential is an explicit destination, not a landing hint.
        # Re-read its workspace: cached credential relations can be stale.
        if hasattr(request, "org_api_key") and request.org_api_key:
            org_api_key = request.org_api_key
            if refuse_unavailable and org_api_key.workspace_id is not None:
                workspace = (
                    accessible_workspace_selections(user)
                    .filter(pk=org_api_key.workspace_id, organization=organization)
                    .first()
                )
                if workspace is None:
                    raise PermissionDenied(
                        "The selected workspace is unavailable. Select an accessible workspace and retry.",
                        code="workspace_unavailable",
                    )
                return workspace
            if org_api_key.workspace and org_api_key.workspace.is_active:
                if self._user_has_workspace_access(user, org_api_key.workspace):
                    return org_api_key.workspace

        # Check for workspace ID in header
        workspace_id = request.headers.get("X-Workspace-Id")

        # Fallback to query parameter
        if not workspace_id:
            workspace_id = request.GET.get("workspace_id")

        if workspace_id:
            try:
                if refuse_unavailable:
                    # A write destination is never an existence probe. Inaccessible
                    # and missing IDs both miss this already-authorized lookup.
                    return accessible_workspace_selections(user).get(
                        id=workspace_id, organization=organization
                    )
                workspace = Workspace.objects.get(
                    id=workspace_id, organization=organization, is_active=True
                )
                if self._user_has_workspace_access(user, workspace):
                    return workspace
                if selection_optional:
                    return (
                        None  # Account/navigation operations do not use this selector.
                    )
                # User explicitly requested a workspace they can't access.
                # Only reject if they already have workspace memberships in
                # this org (meaning they were assigned to specific workspaces).
                # With no memberships, the access-checked landing may be None;
                # authentication does not auto-assign a workspace.
                has_any_ws = WorkspaceMembership.no_workspace_objects.filter(
                    user=user,
                    workspace__organization=organization,
                    is_active=True,
                ).exists()
                if has_any_ws:
                    raise PermissionDenied(
                        "The selected workspace is unavailable. Select an accessible workspace and retry.",
                        code="workspace_unavailable",
                    )
            except (Workspace.DoesNotExist, ValueError):
                pass
            except ValidationError:
                if not is_write:
                    raise  # Preserve the existing read behavior for malformed IDs.
            if refuse_unavailable:
                raise PermissionDenied(
                    "The selected workspace is unavailable. Select an accessible workspace and retry.",
                    code="workspace_unavailable",
                )

        return None

    def _user_has_workspace_access(self, user, workspace):
        """Check if user has access to the workspace"""
        return user.can_access_workspace(workspace)

    def _can_write_to_workspace(self, user, workspace):
        """Check if user has write access to the workspace"""
        return user.can_write_to_workspace(workspace)

    def _get_user_default_workspace(self, user, organization):
        """Select existing access only; authentication never provisions access.

        Workspace creation and membership grants belong to the explicit
        onboarding, organization creation and invitation flows. A denied
        landing must remain None, including for a first-time org member.
        """
        return resolve_user_workspace(user, organization)

    def _get_scoped_default_workspace(self, user, organization):
        """Apply the same landing policy inside the immutable signed-in org."""
        return resolve_user_workspace(user, organization)


class LangfuseBasicAuthentication(APIKeyAuthentication):
    """Authenticate Langfuse SDK requests that use HTTP Basic Auth.

    The Langfuse Python SDK (v3+) sends::

        Authorization: Basic base64(LANGFUSE_PUBLIC_KEY:LANGFUSE_SECRET_KEY)
        x-langfuse-sdk-name: python
        x-langfuse-public-key: <public_key>

    This class decodes the Basic auth header and maps:
        LANGFUSE_PUBLIC_KEY → OrgApiKey.api_key
        LANGFUSE_SECRET_KEY → OrgApiKey.secret_key

    Must be listed *before* ``APIKeyAuthentication`` in
    ``authentication_classes`` so it intercepts the Basic header before
    ``APIKeyAuthentication`` tries (and fails) to JWT-decode it.
    """

    def authenticate(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")

        if not auth_header[:6].lower() == "basic ":
            return None  # Not Basic auth — let next authenticator try

        # Decode Basic auth credentials
        try:
            encoded = auth_header[6:]  # Strip "Basic " (case-insensitive)
            decoded = base64.b64decode(encoded).decode("utf-8")
        except Exception as e:
            raise AuthenticationFailed("Invalid Basic auth encoding") from e

        if ":" not in decoded:
            raise AuthenticationFailed("Invalid Basic auth format")

        public_key, secret_key = decoded.split(":", 1)

        if not public_key or not secret_key:
            raise AuthenticationFailed("Empty credentials in Basic auth")
        if _has_nul(public_key, secret_key):
            raise AuthenticationFailed("Invalid Basic auth format")

        # Look up OrgApiKey using the Langfuse credentials
        org_api_key = authenticate_api_key(
            public_key,
            secret_key,
            workspace_unavailable_on_write=_refuse_unavailable_workspace(request),
            coding_agent_request=request,
        )
        user = (
            org_api_key.minted_by
            if org_api_key.type == "coding_agent"
            else org_api_key.user
        )

        request.org_api_key = org_api_key
        self._bind_user_context(user)
        self._set_workspace_context(request, user)
        return user, None


def login_service_unavailable_result() -> dict[str, str]:
    return {
        "error": "Login temporarily unavailable",
        "error_code": "LOGIN_SERVICE_UNAVAILABLE",
        "message": get_error_message("LOGIN_SERVICE_UNAVAILABLE"),
    }


class AuthMonitoringMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _json_forbidden(error_code, error_message, **extra):
        """Return a JSON 403 response with a structured error_code."""
        body = {
            "status": False,
            "result": {
                "error": error_message,
                "error_code": error_code,
                **extra,
            },
        }
        return JsonResponse(body, status=403)

    def __call__(self, request):
        if is_oss():
            return self.get_response(request)
        try:
            refused = self._refuse_throttled(request)
        except _CACHE_UNAVAILABLE_ERRORS as exc:
            if _cache_transport_category(exc) is None:
                raise
            # Signup and reset rely on this middleware for their IP limit.
            limit_required = request.method == "POST" and request.path_info in (
                "/accounts/signup/",
                "/accounts/password-reset-initiate/",
            )
            logger.warning(
                "auth_rate_limit_cache_unavailable",
                component="auth_rate_limit",
                fallback="service_unavailable" if limit_required else "not_throttled",
                **_cache_unavailable_metadata(exc),
            )
            if limit_required:
                return JsonResponse(
                    build_error_envelope(
                        login_service_unavailable_result(), status_code=503
                    ),
                    status=503,
                )
            refused = None
        if refused is not None:
            return refused
        response = self.get_response(request)
        reserved = getattr(request, "_sign_in_reservation", None)
        if reserved and not self._sign_in_failed(request, response):
            # Only failed sign-ins count: refund the reservation for a success, a
            # sign-in that continues to two-factor, or a server error.
            try:
                self._refund(reserved)
            except _CACHE_UNAVAILABLE_ERRORS as exc:
                if _cache_transport_category(exc) is None:
                    raise
                logger.warning(
                    "auth_rate_limit_cache_unavailable",
                    component="auth_rate_limit",
                    fallback="not_refunded",
                    **_cache_unavailable_metadata(exc),
                )
        return response

    @staticmethod
    def _is_sign_in(request):
        return request.path.endswith("login/") or request.path.endswith("token/")

    @staticmethod
    def _sign_in_failed(request, response):
        if 400 <= response.status_code < 500:
            return True
        # The Django admin's login form redirects when it succeeds and shows the
        # form again, with 200, when it fails.
        return request.path.endswith("/admin/login/") and response.status_code == 200

    @staticmethod
    def _recent(key):
        now = time.time()
        return now, [
            at for at in cache.get(key, []) if now - at < RATE_LIMIT_WINDOW_SECONDS
        ]

    @staticmethod
    def _reserve(key):
        """Atomically take one slot in the address's window; returns the count."""
        cache.add(key, 0, RATE_LIMIT_WINDOW_SECONDS)
        try:
            return cache.incr(key)
        except ValueError:
            # The window expired between add and incr: start a new one.
            cache.add(key, 0, RATE_LIMIT_WINDOW_SECONDS)
            return cache.incr(key)

    @staticmethod
    def _refund(key):
        try:
            cache.decr(key)
        except ValueError:
            # The window already expired; nothing to give back.
            pass

    def _refuse_throttled(self, request):
        """The 403 for a throttled IP, or None to let the request through."""
        client_ip, _ = get_client_ip(request)

        if request.path.endswith("password-reset-initiate/"):
            # Check if IP is blocked
            if cache.get(f"rate_limit_{client_ip}"):
                return self._json_forbidden(
                    "LOGIN_PASSWORD_RESET_RATE_LIMITED",
                    "Rate limit exceeded. Too many password reset requests.",
                )

            # Check rate limiting
            requests = cache.get(f"rate_limit_requests_{client_ip}", [])
            now = time.time()

            # Remove requests older than 1 hour
            requests = [
                req for req in requests if now - req < RATE_LIMIT_WINDOW_SECONDS
            ]

            if len(requests) >= MAX_LOGIN_ATTEMPTS_PER_HOUR:
                cache.set(f"rate_limit_{client_ip}", True, IP_BLOCK_DURATION)
                return self._json_forbidden(
                    "LOGIN_PASSWORD_RESET_RATE_LIMITED",
                    "Rate limit exceeded. Too many password reset requests.",
                )

            requests.append(now)
            cache.set(
                f"rate_limit_requests_{client_ip}", requests, RATE_LIMIT_WINDOW_SECONDS
            )

        if self._is_sign_in(request) or request.path.endswith("signup/"):
            if cache.get(f"blocked_ip_{client_ip}"):
                return self._json_forbidden(
                    "LOGIN_IP_BLOCKED",
                    "IP address temporarily blocked after too many attempts",
                    blocked=True,
                )

        if self._is_sign_in(request) and request.method == "POST":
            # Each sign-in reserves a slot before the view runs, so concurrent
            # requests cannot overrun the limit; the slot is refunded afterwards
            # unless the sign-in failed. Only failed sign-ins stay counted.
            key = f"sign_in_failures_{client_ip}"
            if self._reserve(key) > MAX_LOGIN_ATTEMPTS_PER_HOUR:
                self._refund(key)
                cache.set(f"blocked_ip_{client_ip}", True, IP_BLOCK_DURATION)
                return self._json_forbidden(
                    "LOGIN_IP_RATE_LIMITED",
                    "Too many failed sign-in attempts from this IP address",
                    blocked=True,
                )
            request._sign_in_reservation = key
        elif request.path.endswith("signup/"):
            # Every sign-up attempt counts, as before.
            key = f"signup_requests_{client_ip}"
            now, attempts = self._recent(key)
            if len(attempts) >= MAX_LOGIN_ATTEMPTS_PER_HOUR:
                cache.set(f"blocked_ip_{client_ip}", True, IP_BLOCK_DURATION)
                return self._json_forbidden(
                    "LOGIN_IP_RATE_LIMITED",
                    "Too many sign-up attempts from this IP address",
                    blocked=True,
                )
            attempts.append(now)
            cache.set(key, attempts, RATE_LIMIT_WINDOW_SECONDS)

        return None


def generate_encrypted_message(key_value_pairs: dict) -> str:
    """
    Generate a deterministic encrypted message from key-value pairs.
    Returns same encrypted value for same input key-value pairs.

    Args:
        key_value_pairs (dict): Dictionary of key-value pairs to encrypt

    Returns:
        str: Encrypted message string
    """
    # Convert datetime objects to ISO format strings
    processed_pairs = {}
    for key, value in key_value_pairs.items():
        if isinstance(value, datetime):
            processed_pairs[key] = value.isoformat()
        else:
            processed_pairs[key] = value

    # Sort the dictionary by keys to ensure consistent ordering
    sorted_pairs = dict(sorted(processed_pairs.items()))

    # Convert dict to JSON string
    message = json.dumps(sorted_pairs, sort_keys=True)

    # Generate key from settings secret key
    secret_key = settings.SECRET_KEY
    if isinstance(secret_key, bytes):
        secret_key_bytes = secret_key
    else:
        secret_key_bytes = secret_key.encode()
    key = base64.b64encode(hashlib.sha256(secret_key_bytes).digest())
    f = Fernet(key)

    # Encrypt the message
    encrypted = f.encrypt(message.encode())

    return encrypted.decode()


def decrypt_message(encrypted_message: str) -> dict[str, Any]:
    """
    Decrypt an encrypted message back to the original key-value pairs.

    Args:
        encrypted_message (str): The encrypted message to decrypt

    Returns:
        dict: Original key-value pairs
    """
    try:
        # Generate key from settings secret key
        secret_key = settings.SECRET_KEY
        if isinstance(secret_key, bytes):
            secret_key_bytes = secret_key
        else:
            secret_key_bytes = secret_key.encode()
        key = base64.b64encode(hashlib.sha256(secret_key_bytes).digest())
        f = Fernet(key)

        # Decrypt the message
        try:
            decrypted = f.decrypt(encrypted_message.encode())
        except Exception as e:
            raise AuthenticationFailed("Invalid token encryption") from e

        # Parse JSON
        try:
            key_value_pairs = json.loads(decrypted)
        except json.JSONDecodeError as e:
            raise AuthenticationFailed("Malformed token data") from e

        # Convert ISO format strings back to datetime objects
        processed_pairs: dict[str, Any] = {}
        for key, value in key_value_pairs.items():
            if isinstance(value, str) and key == "expires_at":
                try:
                    processed_pairs[key] = datetime.fromisoformat(value)
                except ValueError:
                    processed_pairs[key] = value
            else:
                processed_pairs[key] = value

        return processed_pairs

    except AuthenticationFailed as e:
        raise e
    except Exception as ex:
        raise AuthenticationFailed("Invalid token format") from ex


def _touch_non_saml_access_token(token_id, user_id, now, *, user):
    """Validate cached authority on the primary in the existing liveness write.

    A bulk update or a racing cache refill can bypass signal eviction. A changed
    authority bit makes the cache hit miss, so decode_token reloads the User
    before any permission sees it. Ordinary hits still need only one query.
    """
    return (
        AuthToken.objects.using("default")
        .filter(
            id=token_id,
            user_id=user_id,
            user__is_active=True,
            user__is_staff=user.is_staff,
            user__is_superuser=user.is_superuser,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at__gte=now
            - timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES),
        )
        .exclude(auth_origin=AuthTokenOrigin.SAML)
        .exclude(auth_origin=PASSWORD_RESET_ORIGIN)
        .update(last_used_at=now)
        == 1
    )


def _cache_transport_category(exc):
    """Only known transport errors qualify; Redis auth/config errors do not.

    django-redis wraps transport AND command errors in ConnectionInterrupted.
    Do not infer availability from the wrapper or an exception's message.
    """
    for _ in range(4):
        if type(exc) is RedisTimeoutError:
            return "timeout"
        if type(exc) is RedisConnectionError:
            return "connection"
        if type(exc) is not ConnectionInterrupted:
            return None
        exc = exc.__cause__
    return None


def _cache_unavailable_metadata(exc):
    # Same bounded source attribution as database errors; never log values,
    # exception text, frame locals, cache keys or connection URLs.
    metadata = _database_unavailable_metadata(exc)
    metadata.pop("sqlstate")
    metadata["transport_category"] = _cache_transport_category(exc) or "unknown"
    metadata["transport_phase"] = "unknown"
    options = settings.CACHES.get("default", {}).get("OPTIONS", {})
    for key in ("SOCKET_TIMEOUT", "SOCKET_CONNECT_TIMEOUT"):
        value = options.get(key)
        metadata[key.lower()] = (
            value if type(value) in (int, float) and 0 <= value <= 10 else None
        )
    pool = options.get("CONNECTION_POOL_KWARGS", {})
    retry = pool.get("retry_on_timeout")
    metadata["retry_on_timeout"] = retry if type(retry) is bool else None
    # RequestMiddleware already binds the correlation ID to structlog context;
    # do not read raw headers here or serialize a retry object/connection config.
    return metadata


class _AccessTokenCache:
    """One failed optional cache operation per decode, never a retry loop."""

    def __init__(self):
        self.unavailable = False

    def call(self, operation, *args, **kwargs):
        if self.unavailable:
            return None
        started = time.monotonic()
        try:
            return getattr(cache, operation)(*args, **kwargs)
        except _CACHE_UNAVAILABLE_ERRORS as exc:
            if _cache_transport_category(exc) is None:
                raise
            self.unavailable = True
            logger.warning(
                "access_token_cache_unavailable",
                component="access_token_cache",
                operation=operation,
                elapsed_ms=round((time.monotonic() - started) * 1000, 3),
                fallback=(
                    "database_validated" if operation == "set" else "validate_database"
                ),
                **_cache_unavailable_metadata(exc),
            )
            return None

    # The sign-in cache storage (accounts.services.auth_cache) reads, writes and
    # deletes entries through the get, set and delete of the backend it is given.
    def get(self, *args, **kwargs):
        return self.call("get", *args, **kwargs)

    def set(self, *args, **kwargs):
        return self.call("set", *args, **kwargs)

    def delete(self, *args, **kwargs):
        return self.call("delete", *args, **kwargs)


def decode_token(token: str, *, transport: str = "http", touch: bool = True):
    """Validate a bearer; optional read-only mode never reads or writes auth cache.

    Invitation previews/refusals must not extend token lifetimes or mutate cache
    state before the handler runs. That mode validates authoritative rows with
    all the same liveness, identity and SAML checks, but without bookkeeping.
    Ordinary authentication retains its existing sliding expiry/cache behavior.
    """
    token_cache = _AccessTokenCache()
    outcome = "credential_rejected"
    try:
        if not token:
            raise AuthenticationFailed("empty token")

        try:
            decrypted_token_obj = decrypt_message(token)
        except AuthenticationFailed as exc:
            # One bounded event per bearer that cannot be read; only a fixed
            # reason class is logged, never the token or the exception text.
            logger.warning(
                "auth_bearer_undecryptable",
                reason={
                    "Invalid token encryption": "invalid_encryption",
                    "Malformed token data": "malformed_data",
                    "Invalid token format": "invalid_format",
                }.get(str(exc.detail), "unknown"),
                transport=transport,
            )
            raise
        user_id = decrypted_token_obj.get("user_id")
        token_id = decrypted_token_obj.get("id")
        if not user_id:
            raise AuthenticationFailed("Invalid user id")
        # A token minted for one purpose, such as a password reset link, is
        # not a sign-in and never authenticates a request.
        if decrypted_token_obj.get("purpose") is not None:
            raise AuthenticationFailed("Invalid auth token")

        now = timezone.now()
        # Even a cache read may evict an expired entry, so bypass it entirely
        # in no-touch mode rather than just suppressing set/delete calls.
        cache_data = (
            get_cached_access_token(token_id, cache_backend=token_cache)
            if touch
            else None
        )
        # Older pods may cache SAML as ordinary. Only this code writes the
        # versioned marker, after authoritative classification and validation.
        # Keep the existing cache key so all revocation paths still evict it.
        if cache_data and cache_data.get("non_saml_v1") is True:
            user = cache_data.get("user")
            if (
                user is not None
                and str(user.pk) == str(user_id)
                and user.is_active
                and matches(cache_data, token)
                and _touch_non_saml_access_token(token_id, user_id, now, user=user)
            ):
                if "organization" not in user._state.fields_cache:
                    user = (
                        User.objects.using("default")
                        .select_related("organization")
                        .get(pk=user.pk)
                    )
                cache_access_token(
                    token_id,
                    token,
                    user,
                    timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
                    non_saml=True,
                    cache_backend=token_cache,
                )
                outcome = "authenticated"
                return user, token, None

        # Legacy and failed cache hits must be reclassified, not promoted.
        if cache_data:
            revoke_cached_access_token(token_id, cache_backend=token_cache)
        token_row = (
            AuthToken.objects.using("default")
            .filter(id=token_id)
            .values(
                "id",
                "user_id",
                "auth_type",
                "is_active",
                "last_used_at",
                "auth_origin",
                "scoped_organization_id",
                "origin_idp_id",
                "origin_idp_generation",
            )
            .first()
        )
        if token_row is None:
            raise AuthenticationFailed("Invalid auth token")
        # The row behind a password reset link only backs that link, whatever
        # payload names it, so it is refused before its expiry is touched.
        if token_row["auth_origin"] == PASSWORD_RESET_ORIGIN:
            raise AuthenticationFailed("Invalid auth token")
        if token_row["auth_origin"] == AuthTokenOrigin.SAML:
            credential = validate_saml_credential(
                token_row, user_id, now=now, transport=transport
            )
            user = (
                User.objects.using("default")
                .select_related("organization")
                .get(id=user_id, is_active=True)
            )
            if touch and (
                AuthToken.objects.filter(id=token_id, is_active=True).update(
                    last_used_at=now
                )
                != 1
            ):
                raise SamlCredentialInvalid("token_inactive")
            outcome = "authenticated"
            return user, token, credential
        if (
            str(token_row["user_id"]) != str(user_id)
            or token_row["auth_type"] != AuthTokenType.ACCESS.value
        ):
            raise AuthenticationFailed("Invalid auth token")
        if not token_row["is_active"]:
            raise AuthenticationFailed("Access token expired")

        expiration_threshold = now - timedelta(
            minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES
        )
        if (
            token_row["last_used_at"] is None
            or token_row["last_used_at"] < expiration_threshold
        ):
            # Do not deactivate a token concurrently touched by a live request,
            # or perform any cleanup from a read-only invitation request.
            if touch:
                AuthToken.objects.filter(
                    id=token_id, last_used_at=token_row["last_used_at"]
                ).update(is_active=False)
            raise AuthenticationFailed(
                f"Access token expired due to inactivity since {AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES} minutes"
            )

        user = (
            User.objects.using("default")
            .select_related("organization")
            .get(id=user_id, is_active=True)
        )
        if touch:
            if not _touch_non_saml_access_token(token_id, user_id, now, user=user):
                raise AuthenticationFailed("Invalid auth token")

            cache_access_token(
                token_id,
                token,
                user,
                timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
                non_saml=True,
                cache_backend=token_cache,
            )

        outcome = "authenticated"
        return user, token, None

    except (DatabaseError, InterfaceError):
        outcome = "database_unavailable"
        raise
    except (*INFRASTRUCTURE_ERRORS, SamlCredentialInvalid):
        raise
    except AuthenticationFailed:
        # Already a credential refusal with its own message; do not wrap it.
        raise
    except Exception as e:
        # An unexpected fault, not a bad token: record its type before refusing.
        logger.warning(
            "auth_bearer_unexpected_error",
            error_type=type(e).__name__,
            transport=transport,
        )
        raise AuthenticationFailed(f"Invalid Token parsed: {e}") from e
    finally:
        if token_cache.unavailable:
            logger.info(
                "access_token_cache_fallback_result",
                component="access_token_cache",
                outcome=outcome,
            )


def _pydantic_error_response(exc):
    errors = exc.errors()
    details = {}
    for err in errors[:10]:
        attr = ".".join(str(loc) for loc in err.get("loc", []))
        key = attr or "non_field_errors"
        details.setdefault(key, []).append(err.get("msg", str(exc)))
    code = errors[0].get("type", "invalid_input") if errors else "invalid_input"
    return build_error_envelope(
        details or str(exc),
        status_code=status.HTTP_400_BAD_REQUEST,
        code=code,
        error_type="validation_error",
        details=details,
    )


class DatabaseUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Database temporarily unavailable."
    default_code = "service_unavailable"


class CacheUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Cache temporarily unavailable."
    default_code = "service_unavailable"


def _database_unavailable_metadata(exc):
    """Allowlisted attribution only: never render exceptions or inspect locals."""

    def bounded_name(value):
        if isinstance(value, str) and re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_.]*|<[A-Za-z_]+>", value
        ):
            return value[:128]
        return None

    cause = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    metadata = {
        "error_class": bounded_name(type(exc).__name__),
        "cause_class": (
            bounded_name(type(cause).__name__) if cause is not None else None
        ),
        "sqlstate": None,
        "source_module": None,
        "source_function": None,
        "source_line": None,
    }
    for error in (cause, exc):
        for attribute in ("sqlstate", "pgcode"):
            value = getattr(error, attribute, None)
            if isinstance(value, str) and re.fullmatch(r"[A-Z0-9]{5}", value):
                metadata["sqlstate"] = value
                break
        if metadata["sqlstate"] is not None:
            break

    tb = exc.__traceback__
    if tb is not None:
        while tb.tb_next is not None:
            tb = tb.tb_next
        metadata.update(
            source_module=bounded_name(tb.tb_frame.f_globals.get("__name__")),
            source_function=bounded_name(tb.tb_frame.f_code.co_name),
            source_line=tb.tb_lineno,
        )
    return metadata


def custom_exception_handler(exc, context):
    """
    Global DRF exception handler.

    API errors return the same public envelope:
    {status: false, type, code, detail, message, result, attr?, details?}.
    """
    from rest_framework.views import exception_handler

    from tfc.ee_gating import FeatureUnavailable

    if isinstance(exc, (OperationalError, InterfaceError)):
        logger.warning(
            "api_database_unavailable", **_database_unavailable_metadata(exc)
        )
        # Keep raw database details private and use DRF's normal rollback path.
        exc = DatabaseUnavailable()
    elif isinstance(exc, _CACHE_UNAVAILABLE_ERRORS):
        request = context.get("request")
        method = getattr(request, "method", None)
        route = getattr(getattr(request, "resolver_match", None), "route", None)
        logger.warning(
            "api_cache_unavailable",
            method=(
                method
                if method
                in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
                else None
            ),
            route_template=(
                route if isinstance(route, str) and len(route) <= 256 else None
            ),
            **_cache_unavailable_metadata(exc),
        )
        exc = CacheUnavailable()
    response = exception_handler(exc, context)

    if isinstance(exc, FeatureUnavailable):
        detail = {"feature": exc.feature}
        detail.update(getattr(exc, "metadata", {}) or {})
        code = getattr(exc, "error_code", exc.default_code)
        message = str(exc.detail)
        body = {
            **build_error_envelope(
                message,
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                error_type="entitlement_error",
                code=code,
                details={"feature": [exc.feature], **error_details(detail)},
            ),
            "error": {
                "code": code,
                "message": message,
                "detail": detail,
            },
            "upgrade_required": True,
        }
        if exc.upgrade_cta is not None:
            body["upgrade_cta"] = exc.upgrade_cta
        return Response(body, status=status.HTTP_402_PAYMENT_REQUIRED)

    # Handle Pydantic ValidationError (not caught by DRF's default handler)
    if response is None:
        try:
            from pydantic import ValidationError as PydanticValidationError

            if isinstance(exc, PydanticValidationError):
                return Response(
                    _pydantic_error_response(exc),
                    status=status.HTTP_400_BAD_REQUEST,
                )
        except ImportError:
            pass

    if response is not None:
        response.data = build_error_envelope(
            response.data,
            status_code=response.status_code,
            code=exception_code(exc),
            details=error_details(response.data),
            extra=(
                {"action": exc.action}
                if isinstance(exc, ViewerReadOnly) and exc.action
                else None
            ),
        )

    if response is not None:
        from tfc.utils.refusals import RefusalError

        if isinstance(exc, RefusalError):
            # A refusal keeps the legacy fields and adds error.type "refusal".
            response.data = exc.response().data
            for header, value in exc.headers.items():
                response[header] = value
            return response

    if response is not None:
        from accounts.api_key_policy import APIKeyRetired

        if isinstance(exc, APIKeyRetired):
            response.data["create_url"] = exc.create_url
    return response


_VIEWER_WRITE_METHODS = ("post", "put", "patch", "delete")


def viewer_denied(action, *, advice=None):
    """Name what a Viewer tried. ``advice`` says who can do it when the Member role
    isn't enough."""

    def mark(handler):
        handler._viewer_denied_action = action
        handler._viewer_denied_advice = advice
        return handler

    return mark
