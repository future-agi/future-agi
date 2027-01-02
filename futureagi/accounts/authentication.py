import base64
import hashlib
import hmac
import json
import re
import time
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any

import structlog
from cryptography.fernet import Fernet
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import NON_FIELD_ERRORS
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import (
    DatabaseError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    transaction,
)
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, Subquery, When
from django.http import HttpRequest, JsonResponse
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
    ErrorDetail,
    PermissionDenied,
    Throttled,
)
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response

from accounts.api_key_policy import APIKeyRetired, reject_if_retired
from accounts.key_scopes import refuse_scoped_key_request
from accounts.models import AuthScopeRevision, OrgApiKey, User
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    PASSWORD_RESET_ORIGIN,
    SOS_ORIGIN,
    SOS_SESSION_LIFETIME_MINUTES,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import refuse_without_workspace
from accounts.saml_credential import SamlCredentialInvalid, validate_saml_credential
from accounts.services.api_key_user import INVALID_API_KEY_MESSAGE, api_key_user
from accounts.services.auth_security_rate import admission_route, admit
from accounts.services.client_usage import record_client_seen
from accounts.services.default_workspace import get_or_create_default_workspace
from accounts.services.org_api_key_secret import get_org_api_key_for_secret
from accounts.services.scope_selection import (
    credential_organization_id,
    explicit_scope_id,
    selection_denied,
)
from accounts.services.workspace_membership import create_workspace_membership
from accounts.waitlist.gate import enforce_waitlist_gate
from tfc.constants.levels import Level
from tfc.constants.roles import RolePermissions
from tfc.ee_gating import is_oss
from tfc.middleware.workspace_context import bind_membership_memo
from tfc.permissions.utils import (
    VIEWER_READ_ONLY_CODE,
    is_operator,
    viewer_denied_message,
)
from tfc.routers import force_primary, primary_required
from tfc.utils.api_errors import (
    ApiErrorCode,
    build_error_envelope,
    error_details,
    exception_code,
)
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS
from tfc.utils.client_ip import (  # noqa: F401 (re-exported for existing callers)
    _PRIVATE_IPV4_NETWORKS,
    get_client_ip,
)
from tfc.utils.compose_secrets import FORMER_COMPOSE_SECRET_KEY
from tfc.utils.error_codes import get_error_message
from tfc.utils.path_redaction import redact_token_path

logger = structlog.get_logger(__name__)
security_logger = structlog.get_logger("saml2_auth.security")
# Cache-outage warnings of the auth rate limiter. They fire inside anonymous
# login-form requests, so this logger is one of the auth-flow loggers whose
# events drop the request identity (tfc.logging.processors.AUTH_FLOW_LOGGERS).
rate_limit_logger = structlog.get_logger("accounts.auth_rate_limit")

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
        r"(?:annotations/submit|pairwise/submit|complete|skip|release|review)/?$"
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
    them and read-only roles (viewers) can reach them.

    Prefer this over adding the path to a string allow-list: the intent
    lives at the view definition, so it cannot drift out of sync when the
    route changes, and it is impossible to add a read-only POST endpoint
    without the marker travelling with it.
    """
    view_cls.workspace_write_exempt = True
    return view_cls


class ViewerReadOnly(PermissionDenied):
    default_code = VIEWER_READ_ONLY_CODE

    def __init__(self, action=None, advice=None, *, operator=False):
        self.action = action
        super().__init__(
            viewer_denied_message(action, advice, operator=operator),
            code=VIEWER_READ_ONLY_CODE,
        )


WORKSPACE_WRITE_DENIED = "Write access denied to this workspace"
_VIEWER_REASON_PREFIX = "/simulate/"

# These paths are excluded from workspace write checks because they:
# - Don't modify workspace data (switch operations, profile updates)
# - Or need to be accessible regardless of workspace role
WORKSPACE_WRITE_EXEMPT_PATHS = (
    "/accounts/workspace/switch/",
    "/accounts/organizations/switch/",
    "/accounts/update-user-full-name/",  # Users can always update their own profile
    "/accounts/onboarding/",  # Users can always update their own onboarding profile
    "/accounts/logout/",  # Users can always invalidate their own access token
    "/accounts/2fa/",  # Users can always manage their own second factor state
    "/accounts/passkey/",  # Users can always manage their own passkey challenges
    "/accounts/passkeys/",  # Users can always manage their own passkey records
)
_WRITE_METHODS = ("post", "put", "patch", "delete")
NO_ORGANIZATION_WRITE_DENIED = "You're not a member of any organization."
# Codes the web app reads to recover a tab whose scope was taken away while it
# was open: ``workspace_unavailable`` moves the tab to a workspace the user can
# still use, and ``no_active_organization`` opens the organization-removed
# screen (frontend/src/utils/axios.js).
NO_ACTIVE_ORGANIZATION_CODE = "no_active_organization"
WORKSPACE_UNAVAILABLE_CODE = "workspace_unavailable"
WORKSPACE_ACCESS_DENIED = "Access denied to this workspace"
WORKSPACE_STARTUP_READ_PATH = "/accounts/user-info/"
ORGANIZATION_MEMBERSHIP_DENIED = "You're not a member of this organization."
NO_ORGANIZATION_WRITE_PATHS = (
    "/accounts/organizations/create/",
    "/accounts/organizations/new/",
)
NO_ORGANIZATION_READ_PREFIX = "/accounts/"
# Someone in no organization still reads and manages their own account and
# sign-in, and creates an organization; on these routes a selection left over
# from an organization they have left is set aside.
NO_ORGANIZATION_SELF_SERVICE_PATHS = (
    *NO_ORGANIZATION_WRITE_PATHS,
    "/accounts/user-info/",
    "/accounts/update-user-full-name/",
    "/accounts/onboarding/",
    "/accounts/logout/",
    "/accounts/2fa/",
    "/accounts/passkey/",
    "/accounts/passkeys/",
)


def _is_workspace_write(request) -> bool:
    if (getattr(request, "method", "") or "").lower() not in _WRITE_METHODS:
        return False
    return not (
        _is_workspace_write_exempt_view(request)
        or request.path.startswith(WORKSPACE_WRITE_EXEMPT_PATHS)
        or _is_annotation_queue_role_scoped_write_path(request.path)
    )


def _with_viewer_refusal(schema):
    from tfc.utils.api_serializers import ViewerReadOnlyErrorSerializer

    return {
        **schema,
        "responses": {
            403: ViewerReadOnlyErrorSerializer,
            **schema.get("responses", {}),
        },
    }


def viewer_denied(action, *, advice=None):
    """Name what a Viewer tried. ``advice`` says who can do it when the Member role
    isn't enough."""

    def mark(handler):
        handler._viewer_denied_action = action
        handler._viewer_denied_advice = advice
        schema = getattr(handler, "_swagger_auto_schema", None) or {}
        methods = [method for method in _WRITE_METHODS if method in schema]
        if methods:
            handler._swagger_auto_schema = {
                **schema,
                **{method: _with_viewer_refusal(schema[method]) for method in methods},
            }
        else:
            handler._swagger_auto_schema = _with_viewer_refusal(schema)
        return handler

    return mark


def _is_simulation_route(request: HttpRequest) -> bool:
    return (
        request.path.startswith(_VIEWER_REASON_PREFIX)
        or getattr(request, "urlconf", None) == "simulate.rl_root_urls"
    )


def workspace_write_denied(request, user=None, workspace=None) -> PermissionDenied:
    """The refusal of a write the user's role doesn't allow: simulation routes say
    what a Viewer or an Operator tried; every other route keeps its original
    response. ``user`` is given where the request does not carry its user yet."""
    if _is_simulation_route(request):
        handler = _write_handler(request)
        return ViewerReadOnly(
            _handler_text(handler, "_viewer_denied_action"),
            _handler_text(handler, "_viewer_denied_advice"),
            operator=is_operator(user, workspace),
        )
    return PermissionDenied(WORKSPACE_WRITE_DENIED)


def require_workspace_write(request) -> None:
    """Refuse a read-only workspace caller on GET routes that start or extend state."""
    if request is None:
        return
    user = getattr(request, "user", None)
    organization = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or organization is None
    ):
        return
    cached = getattr(request, "_workspace_write_access", None)
    if cached is not None:
        org_level, can_write = cached
    elif getattr(request, "org_api_key", None) is not None:
        org_level, can_write = APIKeyAuthentication._key_workspace_permissions(
            user, organization, workspace
        )
    elif workspace is None:
        org_level = user.get_membership_level(organization)
        can_write = org_level is not None and org_level >= Level.ADMIN
    else:
        org_level = user.get_membership_level(organization)
        can_write = bool(user.can_write_to_workspace(workspace))
    if not can_write:
        if workspace is None and org_level is not None and org_level >= Level.MEMBER:
            raise PermissionDenied(
                "Ask an admin to add you to a workspace before making changes."
            )
        raise workspace_write_denied(request, user, workspace)


def _handler_text(handler, name):
    value = getattr(handler, name, None)
    return value if isinstance(value, str) else None


def _write_handler(request):
    view_cls = _resolve_view_class(request)
    if view_cls is None:
        return None
    callback = request.resolver_match.func
    method = (getattr(request, "method", "") or "").lower()
    if hasattr(callback, "actions"):
        actions = callback.actions if isinstance(callback.actions, dict) else {}
        handler_name = actions.get(method)
    else:
        handler_name = method
    if not isinstance(handler_name, str):
        return None
    return getattr(view_cls, handler_name, None)


def _resolve_view_class(request):
    """Return the class-based view handling this request, if resolvable.

    Django attaches ``.cls`` to the function produced by ``View.as_view()``;
    by the time authentication runs the URL is already resolved, so
    ``request.resolver_match`` is populated.
    """
    match = getattr(request, "resolver_match", None)
    return getattr(getattr(match, "func", None), "cls", None)


def _is_workspace_write_exempt_view(request):
    """Honor legacy read-only views or the exact resolved read-POST handler.

    Fail-closed: if the view cannot be resolved, returns ``False`` so the
    write check still runs — a resolution failure can never grant write
    access.
    """
    view_cls = _resolve_view_class(request)
    if getattr(view_cls, "workspace_write_exempt", False):
        return True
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
    handler = getattr(view_cls, handler_name, None)
    if getattr(handler, "_read_query_post", False) is True:
        return True
    # A POST that serves both reads and writes says per request which reads
    # skip this check; the view still authorizes the call it then makes.
    exempt_when = getattr(handler, "_workspace_write_exempt_when", None)
    return callable(exempt_when) and exempt_when(request) is True


def _bound_workspace_id(org_api_key):
    """The workspace an API key is limited to, if any.

    The organization's system key acts for the whole organization: its
    workspace is a default, not a limit.
    """
    if org_api_key is None or org_api_key.type == "system":
        return None
    return org_api_key.workspace_id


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


def is_support_session(request) -> bool:
    """Whether ``request``'s bearer is a session support started for the user.

    Its access row carries ``SOS_ORIGIN``. A cached session does not say how it
    began, so the row is read here. A bearer whose row is not the user's own
    counts as one too. A request with no bearer, such as an API key or a call
    forced in, is not one."""
    authenticator = getattr(request, "successful_authenticator", None)
    token = getattr(request, "auth", None)
    if not isinstance(authenticator, APIKeyAuthentication):
        return False
    if not isinstance(token, str) or not token:
        return False
    return bearer_is_support_session(request.user, token)


def bearer_is_support_session(user, token: str) -> bool:
    """Whether ``token``, a bearer already accepted for ``user``, is a session
    support started for the user, read from its access row. A bearer that
    cannot be read or whose row is not the user's own counts as one."""
    try:
        token_id = decrypt_message(token).get("id")
    except AuthenticationFailed:
        return True
    if token_id is None:
        return True
    own_sign_in = (
        AuthToken.objects.using("default")
        .filter(id=token_id, user_id=user.pk)
        .exclude(auth_origin=SOS_ORIGIN)
        .exists()
    )
    return not own_sign_in


def _selector_input(request, kind):
    param = f"{kind}_id"
    values = None
    if param in request.GET:
        values = (
            tuple(request.GET.getlist(param))
            if hasattr(request.GET, "getlist")
            else (request.GET[param],)
        )
    return request.headers.get(f"X-{kind.title()}-Id"), values


def _enforce_org_api_rate_limit(request, organization):
    try:
        from ee.usage.middleware.rate_limit import check_org_api_rate_limit
    except ImportError:
        denied = None
    else:
        denied = check_org_api_rate_limit(request, organization)
    if denied is not None:
        raise Throttled(
            wait=denied.retry_after,
            detail=denied.reason or "Rate limit exceeded",
            code="RATE_LIMITED",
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

    def _reject_if_expired(self, org_api_key):
        """Raise and disable ``org_api_key`` if its expiry has passed.

        ``expires_at=None`` means the key never expires (backward compatible
        default for existing keys). Disabling on expiry gives admins
        visibility in the keys list without needing a separate status field.
        The key is only written while it is still enabled, so retries against
        an expired key do not each cost an UPDATE. The ``api_key_expired``
        code lets clients tell this apart from a wrong or disabled key.
        """
        if org_api_key.is_expired:
            if org_api_key.enabled:
                updated = OrgApiKey.no_workspace_objects.filter(
                    pk=org_api_key.pk,
                    enabled=True,
                    deleted=False,
                    expires_at=org_api_key.expires_at,
                ).update(enabled=False)
                if updated:
                    org_api_key.enabled = False
            raise AuthenticationFailed(
                get_error_message("API_KEY_EXPIRED"),
                code=ApiErrorCode.API_KEY_EXPIRED,
            )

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
                user, token, auth_scope = decode_token(
                    auth_token, scope_request=request
                )
                # Allow org-less users to authenticate (they were removed
                # from their org).  View layer handles access control via
                # request.organization being None.
                # Validate that user is active
                if not user.is_active:
                    raise AuthenticationFailed("User account is inactive")
                # Validate that organization is active

                # Bind user context for structured logging
                bind_membership_memo(request, user)
                request.auth_scope = auth_scope
                self._bind_user_context(user, auth_scope)

                # Set workspace context after JWT authentication
                with force_primary():
                    self._set_workspace_context(request, user)
                if request.method not in ("GET", "HEAD", "OPTIONS"):
                    # The view may change its own memberships during a mutation.
                    request._membership_user = None
                return user, token
            except SamlCredentialInvalid as exc:
                security_logger.warning(
                    "saml_credential_denied", reason=exc.reason, transport="http"
                )
                raise
            except (PermissionDenied, Throttled, *INFRASTRUCTURE_ERRORS):
                raise  # Authorization denials, rate limits, and database or cache failures are not bad tokens.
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

    @primary_required
    def _authenticate_key_pair(self, request, api_key, secret_key):
        """The user an organization API key pair acts as, with every key refusal applied."""
        if _has_nul(api_key, secret_key):
            raise AuthenticationFailed("Invalid API key")
        try:
            org_api_key = get_org_api_key_for_secret(
                OrgApiKey.no_workspace_objects.select_related(
                    "organization", "workspace", "minted_by"
                ),
                api_key,
                secret_key,
            )

            self._reject_if_expired(org_api_key)
            reject_if_retired(org_api_key, request=request)

            self._refuse_key_type(request, org_api_key)
            refuse_scoped_key_request(request, org_api_key)

            # Validate that the API key has a valid organization
            if not org_api_key.organization:
                raise AuthenticationFailed("API key has no organization")

            # Before the enabled check: a gated org's disabled system key answers
            # 403 waitlisted, and a key enabled by mistake is still refused.
            enforce_waitlist_gate(request, org_api_key.organization)

            # Validate that the API key is enabled
            if not org_api_key.enabled:
                raise AuthenticationFailed("API key is disabled")

            # A system key acts as its organization's earliest linked user and is
            # refused if that user is deactivated or not an active member; it never
            # acts as a later user. A coding agent or RL trainer key's user is null,
            # so an older build refuses it; its minter acts. A key whose user is missing or
            # deactivated is refused like a wrong key pair.
            user = api_key_user(org_api_key, minter_acts=True)
            if user is None:
                raise AuthenticationFailed(INVALID_API_KEY_MESSAGE)

            self._set_api_key_context(request, user, org_api_key)
            record_client_seen(
                getattr(request, "workspace", None),
                request.headers.get("User-Agent"),
                api_key_type=org_api_key.type,
            )
            return user, None
        except OrgApiKey.DoesNotExist as e:
            raise AuthenticationFailed("Invalid API key or secret key") from e

    def _set_api_key_context(self, request, user, org_api_key):
        request.org_api_key = org_api_key
        self._bind_user_context(user)
        self._set_workspace_context(request, user)
        if org_api_key.type == "mcp":
            # This dedicated agent key also works outside the tool dispatcher.
            from mcp_server.held_back import mcp_key_read_marker

            mark = mcp_key_read_marker(org_api_key)
            mark()
            # DRF authenticates its wrapper; middleware receives the Django request.
            http_request = getattr(request, "_request", request)
            http_request._close_mcp_key_read = mark

    @staticmethod
    def _bind_request_scope(
        request, *, organization, workspace, no_workspace_access=False
    ):
        request.organization = organization
        request.workspace = workspace
        # Read by the viewset mixin and the request-bound workspace filters
        # (tfc.utils.base_viewset): True means the request reads no workspace rows.
        setattr(request, NO_WORKSPACE_ACCESS, no_workspace_access)
        # Response middleware receives the underlying Django request, not DRF's wrapper.
        http_request = getattr(request, "_request", request)
        http_request._authenticated_request_scope = (organization, workspace)
        setattr(http_request, NO_WORKSPACE_ACCESS, no_workspace_access)
        if organization is not None:
            _enforce_org_api_rate_limit(request, organization)

    def _set_workspace_context(self, request, user):
        """Bind the authorized scope for views, response middleware and model code."""
        from tfc.middleware.workspace_context import set_workspace_context

        require_active_membership = getattr(request, "org_api_key", None) is not None
        session = (
            None
            if require_active_membership
            else getattr(request, "_rest_scope_cache", None)
        )
        saved = None
        if session is not None:
            selection = (
                _selector_input(request, "organization"),
                _selector_input(request, "workspace"),
                self._membership_profile(request),
            )
            saved = session.get("scope")
            if saved is not None and saved["selection"] != selection:
                saved = None

        writable = None
        if saved is not None:
            organization, workspace = saved["organization"], saved["workspace"]
            org_level, writable = saved["org_level"], saved["writable"]
            no_workspace_access = saved["no_workspace_access"]
            request._organization_memberships.update(saved["memberships"])
            if organization is not None:
                from accounts.middleware.require_2fa import enforce_org_2fa_for_request

                enforce_org_2fa_for_request(
                    user, organization, request=request, has_2fa=saved["has_2fa"]
                )
                # The saved scope may come from a route that is open to a
                # waitlisted organization, so every request checks its own route.
                enforce_waitlist_gate(request, organization)
        else:
            organization = self._resolve_organization(request, user)
            org_revision = None
            if session is not None and organization is not None:
                organization = (
                    Organization.objects.using("default")
                    .annotate(
                        scope_revision=AuthScopeRevision.for_subject(OuterRef("pk"))
                    )
                    .filter(pk=organization.pk)
                    .first()
                )
                if organization is None:
                    raise selection_denied(request, "organization")
                org_revision = organization.scope_revision

            if organization is None:
                workspace, org_level, no_workspace_access = None, None, True
            else:
                workspace, org_level, no_workspace_access = (
                    self._resolve_workspace_access(
                        request, user, organization, require_active_membership
                    )
                )
            if session is not None:
                writable = workspace is not None and self._can_write_to_workspace(
                    user, workspace
                )
                record = {
                    "selection": selection,
                    "organization": organization,
                    "workspace": workspace,
                    "org_level": org_level,
                    "no_workspace_access": no_workspace_access,
                    "writable": writable,
                    "memberships": dict(request._organization_memberships),
                    "org_revision": org_revision,
                }
                entry = {**session["entry"], "scope": record}
                if transaction.get_connection().in_atomic_block:
                    entry = deepcopy(entry)
                transaction.on_commit(
                    lambda: session["cache"].call(
                        "set",
                        session["key"],
                        entry,
                        timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
                    )
                )

        if organization is None:
            self._bind_orgless_scope(request, user)
            return

        # A marked request reads only the routes on NO_WORKSPACE_ALLOWED_URL_NAMES
        # and writes only the routes on NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES
        # (accounts.no_workspace_access), by exact resolved URL name; any other
        # marked request answers 403 with the code ``no_workspace_access`` here,
        # before its view runs. That is the whole write check for a marked
        # request. A request without the mark takes the write check below.
        if no_workspace_access:
            refuse_without_workspace(request)

        is_write = not no_workspace_access and _is_workspace_write(request)
        # Workspace access was verified above. Any member may remove their own
        # queue membership; the action checks workspace write access before
        # removing anyone else.
        removes_own_queue_membership = (
            is_write
            and workspace is not None
            and request.method == "POST"
            and re.fullmatch(
                r"/model-hub/annotation-queues/[^/]+/remove-member/?", request.path
            )
        )
        if require_active_membership:
            org_level, key_can_write = self._key_workspace_permissions(
                user, organization, workspace
            )
            request._workspace_write_access = (org_level, key_can_write)
            can_write = key_can_write or bool(removes_own_queue_membership)
        elif workspace is None:
            can_write = not is_write or org_level >= Level.ADMIN
        else:
            can_write = (
                not is_write
                or bool(removes_own_queue_membership)
                or (
                    writable
                    if writable is not None
                    else self._can_write_to_workspace(user, workspace)
                )
            )

        if is_write and not can_write:
            logger.info(
                "access_denied",
                reason="read_only" if workspace else "no_workspace",
                user_id=str(user.id),
                organization_id=str(organization.id),
                path=redact_token_path(request.path),
                method=request.method,
            )
            if workspace is None and org_level >= Level.MEMBER:
                raise PermissionDenied(
                    "Ask an admin to add you to a workspace before making changes."
                )
            raise workspace_write_denied(request, user, workspace)

        self._bind_request_scope(
            request,
            organization=organization,
            workspace=workspace,
            no_workspace_access=no_workspace_access,
        )
        # The mark also goes into the workspace context, which the model
        # managers and the scope helpers without a request read: no
        # workspace-owned rows while no workspace is bound. Every other request
        # binds it False.
        set_workspace_context(
            workspace=workspace,
            organization=organization,
            user=user,
            no_workspace_access=no_workspace_access,
        )

    def _resolve_workspace_access(
        self, request, user, organization, require_active_membership
    ):
        if require_active_membership:
            membership = user.get_membership(organization)
            org_level = membership.level_or_legacy if membership is not None else None
        else:
            org_level = user.get_membership_level(organization)
        if org_level is None:
            logger.warning(
                "access_denied",
                reason="not_an_organization_member",
                user_id=str(user.id),
                organization_id=str(organization.id),
                path=redact_token_path(request.path),
                method=request.method,
            )
            raise PermissionDenied(ORGANIZATION_MEMBERSHIP_DENIED)

        from accounts.middleware.require_2fa import enforce_org_2fa_for_request

        enforce_org_2fa_for_request(user, organization, request=request)

        # Launch waitlist: the one gate for every auth class that calls this.
        # Before workspace resolution, so a refused request writes nothing.
        enforce_waitlist_gate(request, organization)

        # --- Step 2: Resolve workspace within that org ---
        workspace = self._get_requested_workspace(request, user, organization)

        if not workspace:
            if getattr(request, "auth_scope", None) is not None:
                workspace = self._get_scoped_default_workspace(user, organization)
            else:
                caller_key = getattr(request, "org_api_key", None)
                prefer_writable = (
                    caller_key is not None
                    and caller_key.type == "user"
                    and caller_key.workspace_id is None
                )
                workspace = self._get_user_default_workspace(
                    user,
                    organization,
                    require_active_membership=require_active_membership,
                    prefer_writable=prefer_writable,
                )

        # Reads without a current workspace stay in the caller's workspaces.
        # Below organization Admin, that is the organization's default
        # workspace when the caller has a seat there; with no seat the request
        # keeps no workspace and is marked (NO_WORKSPACE_ACCESS) to read none.
        # Organization Admins and Owners without one read every workspace.
        no_workspace_access = False
        if workspace is None and not user.has_global_workspace_access(organization):
            workspace = self._seated_default_workspace(user, organization)
            no_workspace_access = workspace is None

        # A key's workspace access is checked with its grants below.
        if (
            not require_active_membership
            and workspace
            and not self._user_has_workspace_access(user, workspace)
        ):
            raise PermissionDenied(WORKSPACE_ACCESS_DENIED)

        return workspace, org_level, no_workspace_access

    def _bind_orgless_scope(self, request, user):
        if hasattr(user, "role"):
            user.role = None
        if not request.path.startswith(NO_ORGANIZATION_READ_PREFIX) or (
            _is_workspace_write(request)
            and not request.path.startswith(NO_ORGANIZATION_WRITE_PATHS)
        ):
            logger.info(
                "access_denied",
                reason="no_organization",
                user_id=str(user.id),
                path=redact_token_path(request.path),
                method=request.method,
            )
            raise PermissionDenied(
                NO_ORGANIZATION_WRITE_DENIED, code=NO_ACTIVE_ORGANIZATION_CODE
            )
        self._refuse_selection_without_organization(request)
        self._bind_request_scope(
            request,
            organization=None,
            workspace=None,
            no_workspace_access=True,
        )

    def _resolve_organization(self, request, user):
        """Resolve the current organization for this request.

        Priority:
        1. Credential's bound organization (explicit selectors must agree)
        2. Explicit organization header or query parameter
        3. user.config["currentOrganizationId"] (last switched org)
        4. First active OrganizationMembership
        5. user.organization (legacy FK fallback)

        An explicit organization the user cannot use is refused, except for
        someone in no organization at all: they get None, and with it the
        no-organization answers of ``_set_workspace_context``.
        """
        logger = structlog.get_logger("auth.resolve_org")

        bound_id = credential_organization_id(request)
        org_id = explicit_scope_id(request, "organization", bound_id=bound_id)
        if bound_id is not None:
            key = getattr(request, "org_api_key", None)
            if key is not None:
                return key.organization
            return Organization.objects.get(pk=bound_id)

        if org_id is not None:
            org = Organization.objects.filter(pk=org_id).first()
            if org is not None and user.can_access_organization(org):
                logger.debug("org_resolved", source="explicit", org_id=str(org.id))
                return org
            if self._default_organization(request, user) is None:
                return None
            raise selection_denied(request, "organization")

        return self._default_organization(request, user)

    @staticmethod
    def _membership_profile(request):
        path = getattr(request, "path_info", getattr(request, "path", ""))
        return path.removeprefix("/api/").lstrip("/") in {
            "accounts/user-info/",
            "accounts/first-checks/",
            "accounts/organizations/current/",
        }

    def _default_organization(self, request, user):
        """The organization a request without a selection resolves to, if any.

        ``request`` decides the profile reads, which describe current
        memberships only.
        """
        from accounts.models.organization_membership import OrganizationMembership

        logger = structlog.get_logger("auth.resolve_org")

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

        # Profile reads describe current memberships only. In particular, do
        # not provision a default workspace for a historical FK on these reads.
        if self._membership_profile(request):
            return None

        # 5. Legacy fallback: user.organization FK (for old accounts without membership records)
        # Only use if user has no memberships at all (truly legacy account). A
        # soft-deleted one in that organization counts, as it does in
        # User.get_membership_level: that organization would refuse every
        # request, the accept of a new invite to it included.
        if (
            user.organization
            and not OrganizationMembership._base_manager.filter(
                Q(deleted=False) | Q(organization_id=user.organization_id),
                user=user,
            ).exists()
        ):
            logger.debug(
                "org_resolved", source="user_fk", org_id=str(user.organization_id)
            )
            return user.organization

        logger.warning("org_resolved", source="none", user_id=str(user.id))
        return None

    def _get_requested_workspace(self, request, user, organization):
        """The workspace the request selects, or ``None`` to use the default.

        A workspace-bound key always selects its own workspace, whatever a header
        or query parameter names; a route naming another is refused. Every other
        caller selects by header or query parameter. With no selection, a system
        key uses its stored workspace while that is usable. A selected workspace
        that is not active in ``organization``, or that the user cannot access, is
        refused, and no other workspace takes its place.
        """

        key = getattr(request, "org_api_key", None)
        bound_id = _bound_workspace_id(key)
        selected = explicit_scope_id(
            request, "workspace", bound_id=bound_id, bound_route_only=True
        )
        if bound_id is not None:
            # A workspace-bound key acts in its own workspace; a header or query
            # parameter naming another does not move it. The admin and member
            # checks refuse such a request, saying the key acts only in its own
            # workspace.
            workspace_id = bound_id
        elif selected is not None:
            workspace_id = selected
        else:
            return self._key_default_workspace(key, user, organization)

        # A workspace-bound key has exactly one candidate, and the acting
        # user's access is checked for the workspace selected.
        workspace = Workspace.no_workspace_objects.filter(
            pk=workspace_id, organization=organization, is_active=True
        ).first()
        if workspace is None:
            raise selection_denied(request, "workspace")
        if not self._user_has_workspace_access(user, workspace):
            raise self._unseated_workspace_refusal(request, user, organization)
        return workspace

    def _unseated_workspace_refusal(self, request, user, organization):
        """The 403 for a live workspace, named by ``request``, in which ``user``
        holds no seat.

        A browser session gets ``workspace_unavailable``: its seat was most
        likely removed while the tab was open, and the web app moves the tab to
        a workspace the user can still use. The start-up read (user-info) keeps
        the answers the web app's start-up handles, and API keys keep theirs.
        """
        if getattr(request, "auth_scope", None) is not None:
            return selection_denied(request, "workspace")
        if getattr(request, "org_api_key", None) is None and not (
            request.path.startswith(WORKSPACE_STARTUP_READ_PATH)
        ):
            return PermissionDenied(
                WORKSPACE_ACCESS_DENIED, code=WORKSPACE_UNAVAILABLE_CODE
            )
        if self._is_seatless_sub_admin(user, organization):
            return selection_denied(request, "workspace")
        # A live workspace with no membership is not a stale tab selection.
        return PermissionDenied(WORKSPACE_ACCESS_DENIED)

    @staticmethod
    def _is_seatless_sub_admin(user, organization) -> bool:
        """Whether ``user`` is below org Admin and holds no active workspace seat in ``organization``."""
        org_membership = (
            OrganizationMembership.no_workspace_objects.filter(
                user=user, organization=organization, is_active=True, deleted=False
            )
            .only("level", "role")
            .first()
        )
        if org_membership is None or org_membership.level_or_legacy >= Level.ADMIN:
            return False
        return not WorkspaceMembership.no_workspace_objects.filter(
            user=user,
            workspace__organization=organization,
            workspace__is_active=True,
            workspace__deleted=False,
            is_active=True,
        ).exists()

    def _key_default_workspace(self, key, user, organization):
        """The system key's workspace, used when nothing is selected.

        It is used only while active and usable by the key's user; otherwise the
        user's default workspace answers, as for a request without a key.
        """
        workspace = getattr(key, "workspace", None)
        if (
            workspace is None
            or workspace.deleted
            or not workspace.is_active
            or workspace.organization_id != organization.id
            or not self._user_has_workspace_access(user, workspace)
        ):
            return None
        return workspace

    @staticmethod
    def _refuse_selection_without_organization(request):
        """Refuse a selection made by someone in no organization.

        A selection left over from an organization they have left is set aside
        on the routes that let them read and manage their own account and
        sign-in, and create an organization.
        """
        workspace_id = explicit_scope_id(request, "workspace")
        if request.path.startswith(NO_ORGANIZATION_SELF_SERVICE_PATHS):
            return
        if explicit_scope_id(request, "organization") is not None:
            raise selection_denied(request, "organization")
        if workspace_id is not None:
            raise selection_denied(request, "workspace")

    @staticmethod
    def _key_workspace_permissions(user, organization, workspace):
        """Read the key user's active membership and workspace grant together."""
        memberships = OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization, is_active=True
        )
        if workspace is not None:
            if workspace.organization_id != organization.pk:
                raise PermissionDenied(WORKSPACE_ACCESS_DENIED)
            grants = WorkspaceMembership.no_workspace_objects.filter(
                Q(organization_membership=OuterRef("pk"))
                | Q(organization_membership__isnull=True),
                user=user,
                workspace=workspace,
                is_active=True,
            ).annotate(
                writable=Case(
                    When(level=Level.WORKSPACE_VIEWER, then=False),
                    When(
                        level__in=(Level.WORKSPACE_MEMBER, Level.WORKSPACE_ADMIN),
                        then=True,
                    ),
                    default=Q(role__in=RolePermissions.WRITE_ACCESS_ROLES),
                    output_field=BooleanField(),
                )
            )
            memberships = memberships.annotate(
                grant_writable=Subquery(grants.values("writable")[:1])
            )
        membership = memberships.first()
        if membership is None:
            raise PermissionDenied(ORGANIZATION_MEMBERSHIP_DENIED)
        org_level = membership.level_or_legacy
        if workspace is None:
            return org_level, org_level >= Level.ADMIN
        # The queryset annotation above; None means no grant row.
        grant_writable = getattr(membership, "grant_writable", None)
        if org_level < Level.ADMIN and grant_writable is None:
            raise PermissionDenied(WORKSPACE_ACCESS_DENIED)
        can_write = org_level in (Level.ADMIN, Level.OWNER) or bool(grant_writable)
        return org_level, can_write

    def _user_has_workspace_access(self, user, workspace):
        """Check if user has access to the workspace"""
        return user.can_access_workspace(workspace)

    def _can_write_to_workspace(self, user, workspace):
        """Check if user has write access to the workspace"""
        return user.can_write_to_workspace(workspace)

    def _workspace_is_writable_for_key(self, user, organization, workspace) -> bool:
        try:
            _, can_write = self._key_workspace_permissions(
                user, organization, workspace
            )
        except PermissionDenied:
            return False
        return bool(can_write)

    def _get_user_default_workspace(
        self,
        user,
        organization,
        *,
        require_active_membership=False,
        prefer_writable: bool = False,
    ):
        """Get user's preferred workspace within the given organization."""
        if not organization:
            return None

        # Token-cached users can retain old preferences after a workspace
        # switch. Read persisted config just as organization fallback does,
        # without mutating the cached user or overriding explicit scope.
        fresh_config = (
            User.objects.filter(pk=user.pk).values_list("config", flat=True).first()
        ) or {}

        # Check org-specific workspace preference
        org_workspace_map = fresh_config.get("orgWorkspaceMap", {})
        workspace_id = org_workspace_map.get(str(organization.id))

        # Fallback: legacy currentWorkspaceId (only if it belongs to this org)
        if not workspace_id:
            workspace_id = fresh_config.get("currentWorkspaceId") or fresh_config.get(
                "defaultWorkspaceId"
            )

        viewer_fallback = None
        if workspace_id:
            try:
                workspace = Workspace.objects.get(
                    id=workspace_id,
                    organization=organization,
                    is_active=True,
                )
                if user.can_access_workspace(workspace):
                    if not prefer_writable or self._workspace_is_writable_for_key(
                        user, organization, workspace
                    ):
                        return workspace
                    viewer_fallback = workspace
            except (Workspace.DoesNotExist, ValueError):
                pass

        # Fallback: use first existing workspace membership in this org
        workspace_grants = WorkspaceMembership.no_workspace_objects.filter(
            user=user,
            workspace__organization=organization,
            workspace__is_active=True,
            workspace__deleted=False,
            is_active=True,
        ).select_related("workspace")
        if prefer_writable:
            workspace_grants = workspace_grants.order_by(
                "-workspace__is_default", "workspace__created_at", "workspace_id"
            )
        for existing_ws_membership in workspace_grants.all():
            candidate = existing_ws_membership.workspace
            if not user.can_access_workspace(candidate):
                continue
            if not prefer_writable or self._workspace_is_writable_for_key(
                user, organization, candidate
            ):
                return candidate
            if viewer_fallback is None:
                viewer_fallback = candidate

        if viewer_fallback is not None:
            return viewer_fallback

        # Only org Admins and Owners can bootstrap a missing seat.
        if require_active_membership:
            from accounts.utils import lock_account_and_membership

            with transaction.atomic():
                membership = lock_account_and_membership(
                    organization, user, no_key=True
                )
                if membership is None or not membership.is_active:
                    raise PermissionDenied(ORGANIZATION_MEMBERSHIP_DENIED)
                # Honor any workspace assigned while this request waited for the locks.
                for existing_ws_membership in workspace_grants.all():
                    candidate = existing_ws_membership.workspace
                    if not user.can_access_workspace(candidate):
                        continue
                    if not prefer_writable or self._workspace_is_writable_for_key(
                        user, organization, candidate
                    ):
                        return candidate
                    if viewer_fallback is None:
                        viewer_fallback = candidate
                if viewer_fallback is not None:
                    return viewer_fallback
                return self._get_or_create_default_workspace(
                    user, organization, locked_membership=membership
                )
        return self._get_or_create_default_workspace(user, organization)

    def _get_scoped_default_workspace(self, user, organization):
        """Resolve a bound-org workspace without consulting mutable user config."""

        memberships = WorkspaceMembership.no_workspace_objects.filter(
            user=user,
            workspace__organization=organization,
            workspace__is_active=True,
            workspace__deleted=False,
            is_active=True,
        ).select_related("workspace")
        for membership in memberships:
            if user.can_access_workspace(membership.workspace):
                return membership.workspace
        workspace = Workspace.objects.filter(
            organization=organization, is_default=True, is_active=True
        ).first()
        return workspace if workspace and user.can_access_workspace(workspace) else None

    @staticmethod
    def _seated_default_workspace(user, organization):
        """The organization's default workspace when ``user`` has an active seat
        in it, else None. Never creates a workspace or a seat."""
        membership = (
            WorkspaceMembership.no_workspace_objects.filter(
                user=user,
                workspace__organization=organization,
                workspace__is_default=True,
                workspace__is_active=True,
                workspace__deleted=False,
                is_active=True,
            )
            .select_related("workspace")
            .first()
        )
        return membership.workspace if membership else None

    def _get_or_create_default_workspace(
        self, user, organization, *, locked_membership=None
    ):
        """Bootstrap the default workspace only for a current org Admin or Owner.

        ``locked_membership`` is the caller's already locked membership; it is
        used as is instead of locking the account again.
        """
        from accounts.utils import lock_account_and_membership

        with transaction.atomic():
            membership = locked_membership or lock_account_and_membership(
                organization, user
            )
            if (
                membership is None
                or not membership.is_active
                or membership.level_or_legacy < Level.ADMIN
            ):
                return None
            try:
                # A concurrent first login may create it between our read and
                # insert; the helper then returns that workspace instead.
                default_workspace, _created = get_or_create_default_workspace(
                    organization, created_by=user
                )
            except Exception as e:  # noqa: BLE001 - auth falls back to no workspace
                logger.error(
                    "default_workspace_create_failed",
                    error_type=type(e).__name__,
                )
                return None

            if not WorkspaceMembership.no_workspace_objects.filter(
                user=user, workspace=default_workspace, is_active=True
            ).exists():
                ws_level = Level.get_default_ws_level(membership.level_or_legacy)
                try:
                    with transaction.atomic():
                        create_workspace_membership(
                            workspace=default_workspace,
                            user=user,
                            role=Level.to_ws_role(ws_level),
                            invited_by=user,
                            organization_membership=membership,
                        )
                except IntegrityError:
                    # A concurrent assignment may already have created the seat.
                    pass
            return default_workspace


class MemberWorkspaceAuthentication(APIKeyAuthentication):
    """Resolve a bound key on member endpoints to the key's own workspace.

    A key whose workspace is missing, deleted, inactive or outside the
    organization is refused. The key's user is not given a seat there:
    ``_set_workspace_context`` checks the user's access to the workspace, and
    MemberWorkspaceScope refuses a request that names another one. Every other
    caller selects a workspace as in APIKeyAuthentication.
    """

    def _get_requested_workspace(self, request, user, organization):
        from tfc.permissions.rbac import (
            BOUND_KEY_OTHER_WORKSPACE,
            _is_workspace_bound_key,
        )

        if not _is_workspace_bound_key(request):
            return super()._get_requested_workspace(request, user, organization)

        # As on every route a bound key reaches: a route naming another
        # workspace, or selections that disagree, are an unavailable selection.
        # A header or query parameter naming another workspace on its own is
        # refused by MemberWorkspaceScope.
        explicit_scope_id(
            request,
            "workspace",
            bound_id=_bound_workspace_id(request.org_api_key),
            bound_route_only=True,
        )
        workspace = request.org_api_key.workspace
        if (
            workspace is None
            or workspace.deleted
            or not workspace.is_active
            or workspace.organization_id != organization.pk
        ):
            raise PermissionDenied(BOUND_KEY_OTHER_WORKSPACE)
        # The caller checks the user's read and write access to this workspace.
        return workspace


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

    @primary_required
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
        try:
            org_api_key = get_org_api_key_for_secret(
                OrgApiKey.objects.select_related("organization", "workspace"),
                public_key,
                secret_key,
            )
        except OrgApiKey.DoesNotExist as e:
            raise AuthenticationFailed("Invalid API key or secret key") from e

        self._reject_if_expired(org_api_key)
        reject_if_retired(org_api_key, request=request)

        if not org_api_key.organization:
            raise AuthenticationFailed("API key has no organization")

        enforce_waitlist_gate(request, org_api_key.organization)

        if not org_api_key.enabled:
            raise AuthenticationFailed("API key is disabled")

        self._refuse_key_type(request, org_api_key)
        refuse_scoped_key_request(request, org_api_key)

        # Same resolution as the parent class, except a coding agent key, whose
        # user is null, is never accepted here.
        user = api_key_user(org_api_key)
        if user is None:
            raise AuthenticationFailed(INVALID_API_KEY_MESSAGE)

        self._set_api_key_context(request, user, org_api_key)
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
        # The edition check comes first: the OSS edition skips admission too.
        if is_oss():
            return self.get_response(request)
        route = admission_route(request.path_info)
        if route is not None:
            return admit(request, route, self.get_response)
        # Other login forms (including Django admin) keep their own policy.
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
            rate_limit_logger.warning(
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
                rate_limit_logger.warning(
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
        if getattr(request, "_pre_auth_validation_error", False):
            return False
        data = getattr(response, "data", None)
        if isinstance(data, dict) and data.get("requires_2fa"):
            return True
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
        from tfc.utils.client_ip import trusted_proxies_configured

        client_ip, routable = get_client_ip(request)
        if not trusted_proxies_configured() and not routable:
            return None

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
    key = base64.urlsafe_b64encode(hashlib.sha256(secret_key_bytes).digest())
    f = Fernet(key)

    # Encrypt the message
    encrypted = f.encrypt(message.encode())

    return encrypted.decode()


def decrypt_message(
    encrypted_message: str, *, secret_key: str | bytes | None = None
) -> dict[str, Any]:
    """
    Decrypt an encrypted message back to the original key-value pairs.

    Args:
        encrypted_message (str): The encrypted message to decrypt
        secret_key: The key it was encrypted under; settings.SECRET_KEY if None

    Returns:
        dict: Original key-value pairs
    """
    try:
        # Generate key from settings secret key
        if secret_key is None:
            secret_key = settings.SECRET_KEY
        if isinstance(secret_key, bytes):
            secret_key_bytes = secret_key
        else:
            secret_key_bytes = secret_key.encode()
        key = base64.urlsafe_b64encode(hashlib.sha256(secret_key_bytes).digest())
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


def decrypt_stored_message(encrypted_message: str) -> dict[str, Any]:
    """
    Decrypt a message this server keeps in its database.

    A stored row outlives the SECRET_KEY of a Distributed install from v1.68 or
    earlier that set none, so it is also read under the key used then. Never for
    a token that a caller presents: use decrypt_message for those.
    """
    try:
        return decrypt_message(encrypted_message)
    except AuthenticationFailed:
        return decrypt_message(encrypted_message, secret_key=FORMER_COMPOSE_SECRET_KEY)


def _touch_live_token(rows, now, *, throttle):
    if throttle:
        rows = rows.using("default")
        cutoff = now - timedelta(seconds=60)
        if rows.filter(last_used_at__gt=cutoff).exists():
            return True
        if rows.filter(last_used_at__lte=cutoff).update(last_used_at=now):
            return True
        # A concurrent request may already have advanced this live token.
        return rows.filter(last_used_at__gt=cutoff).exists()
    return rows.update(last_used_at=now) == 1


def _sos_session_cutoff(now):
    """Support session rows created before this no longer authenticate."""
    return now - timedelta(minutes=SOS_SESSION_LIFETIME_MINUTES)


def _live_non_saml_tokens(token_id, user_id, now):
    """Validate the backing token before recording activity.

    A row backing a password reset link is never a session, so it neither
    passes here nor has its ``last_used_at`` moved forward. A support session
    passes only within ``SOS_SESSION_LIFETIME_MINUTES`` of its creation, on
    the cached path as on the database one, however recently it was used."""
    return (
        AuthToken.objects.filter(
            id=token_id,
            user_id=user_id,
            user__is_active=True,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at__gte=now
            - timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES),
        )
        .exclude(auth_origin=AuthTokenOrigin.SAML)
        .exclude(auth_origin=PASSWORD_RESET_ORIGIN)
        .exclude(auth_origin=SOS_ORIGIN, created_at__lt=_sos_session_cutoff(now))
    )


def _current_rest_scope(cache_data, token_id, user, now):
    saved = cache_data["scope"]
    org = saved["organization"]
    live = _live_non_saml_tokens(token_id, user.pk, now).using("default")
    # Check enrollment in the same primary read. Device changes do not bump scope revisions.
    enrollment = {}
    if org is not None and org.require_2fa:
        from accounts.models.totp_device import UserTOTPDevice
        from accounts.models.webauthn_credential import WebAuthnCredential

        enrollment["has_2fa"] = Exists(
            UserTOTPDevice.objects.filter(user=user, confirmed=True)
        ) | Exists(WebAuthnCredential.objects.filter(user=user))
    state = (
        live.annotate(
            **enrollment,
            user_rev=AuthScopeRevision.for_subject(user.pk),
            primary_rev=AuthScopeRevision.for_subject(user.organization_id),
            org_rev=AuthScopeRevision.for_subject(org.pk if org else None),
        )
        .values_list("user_rev", "primary_rev", "org_rev", "last_used_at", *enrollment)
        .first()
    )
    if (
        state is not None
        and state[0] is not None
        and (org is None or state[2] is not None)
        and state[:3] == (*cache_data["user_revisions"], saved["org_revision"])
        and (
            state[3] > now - timedelta(seconds=60)
            or _touch_live_token(live, now, throttle=True)
        )
    ):
        return {**saved, "has_2fa": state[4] if enrollment else None}
    return None


def _touch_non_saml_access_token(token_id, user_id, now, *, throttle=False):
    return _touch_live_token(
        _live_non_saml_tokens(token_id, user_id, now), now, throttle=throttle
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
                fallback="database_validated"
                if operation == "set"
                else "validate_database",
                **_cache_unavailable_metadata(exc),
            )
            return None


def access_token_cache_digest(token: str) -> str:
    """Return the hex SHA-256 digest stored in cache instead of the raw bearer token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _cached_token_matches(cache_data: dict[str, Any], token_digest: str) -> bool:
    """Compare a cached access-token digest in constant time.

    Rejects legacy cache entries that stored raw ``"token"`` without
    ``"token_digest"`` so they are evicted, re-validated against the database,
    and rewritten in digest-only form.
    """
    stored = cache_data.get("token_digest")
    if not isinstance(stored, str) or not stored:
        return False
    return hmac.compare_digest(stored, token_digest)


def decode_token(
    token: str, *, transport: str = "http", touch: bool = True, scope_request=None
):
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
        token_digest = access_token_cache_digest(token)
        cache_key = f"access_token_{token_id}"
        # Even a cache read may evict an expired entry, so bypass it entirely
        # in no-touch mode rather than just suppressing set/delete calls.
        cache_data = token_cache.call("get", cache_key) if touch else None
        # Older pods may cache SAML as ordinary. Only this code writes the
        # versioned marker, after authoritative classification and validation.
        # Keep the existing cache key so all revocation paths still evict it.
        if cache_data and cache_data.get("non_saml_v1") is True:
            user = cache_data.get("user")
            if (
                user is not None
                and str(user.pk) == str(user_id)
                and user.is_active
                and _cached_token_matches(cache_data, token_digest)
            ):
                if scope_request is not None and cache_data.get("scope") is not None:
                    saved = _current_rest_scope(cache_data, token_id, user, now)
                    if saved is not None:
                        scope_request._rest_scope_cache = {
                            "cache": token_cache,
                            "key": cache_key,
                            "entry": cache_data,
                            "scope": saved,
                        }
                        outcome = "authenticated"
                        return user, token, None
                if scope_request is None and _touch_non_saml_access_token(
                    token_id, user_id, now, throttle=transport == "http"
                ):
                    reload_user = "organization" not in user._state.fields_cache
                    if reload_user:
                        user = (
                            User.objects.using("default")
                            .select_related("organization")
                            .get(pk=user.pk)
                        )
                    if reload_user or transport != "http":
                        token_cache.call(
                            "set",
                            cache_key,
                            {
                                "token_digest": token_digest,
                                "user": user,
                                "non_saml_v1": True,
                            },
                            timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
                        )
                    outcome = "authenticated"
                    return user, token, None

        # Legacy and failed cache hits must be reclassified, not promoted.
        if cache_data:
            token_cache.call("delete", cache_key)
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
                .get(id=user_id)
            )
            if touch and not _touch_live_token(
                AuthToken.objects.filter(id=token_id, is_active=True),
                now,
                throttle=transport == "http",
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
            # or perform any cleanup from a read-only no-touch check.
            if touch:
                AuthToken.objects.filter(
                    id=token_id, last_used_at=token_row["last_used_at"]
                ).update(is_active=False)
            raise AuthenticationFailed(
                f"Access token expired due to inactivity since {AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES} minutes"
            )
        if (
            token_row["auth_origin"] == SOS_ORIGIN
            and not AuthToken.objects.using("default")
            .filter(id=token_row["id"], created_at__gte=_sos_session_cutoff(now))
            .exists()
        ):
            # A read-only no-touch check refuses it but cleans nothing up.
            if touch:
                AuthToken.objects.filter(id=token_row["id"]).update(is_active=False)
            raise AuthenticationFailed("Support session expired")

        users = (
            User.objects.using("default")
            .select_related("organization")
            .filter(id=user_id, is_active=True)
        )
        if not touch:
            user = users.get()
            outcome = "authenticated"
            return user, token, None

        if scope_request is None:
            user = users.get()
        else:
            scoped_user = (
                users.using("default")
                .annotate(
                    user_rev=AuthScopeRevision.for_subject(OuterRef("pk")),
                    primary_rev=AuthScopeRevision.for_subject(
                        OuterRef("organization_id")
                    ),
                )
                .get()
            )
            user = scoped_user
        if not _touch_non_saml_access_token(
            token_id, user_id, now, throttle=transport == "http"
        ):
            raise AuthenticationFailed("Invalid auth token")

        entry: dict[str, Any] = {
            "token_digest": token_digest,
            "user": user,
            "non_saml_v1": True,
        }
        if scope_request is not None:
            entry["user_revisions"] = (scoped_user.user_rev, scoped_user.primary_rev)
            scope_request._rest_scope_cache = {
                "cache": token_cache,
                "key": cache_key,
                "entry": entry,
            }
        else:
            token_cache.call(
                "set",
                cache_key,
                entry,
                timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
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


def _django_validation_error_to_drf(exc: DjangoValidationError) -> DRFValidationError:
    """Convert an unhandled Django ValidationError into a DRF ValidationError."""
    error_dict = getattr(exc, "error_dict", None)
    if isinstance(error_dict, dict):
        details: dict[str, list[ErrorDetail]] = {}
        for field, errors in error_dict.items():
            key = "non_field_errors" if field == NON_FIELD_ERRORS else str(field)
            bucket = details.setdefault(key, [])
            for err in errors:
                code = str(getattr(err, "code", None) or "invalid")
                messages = getattr(err, "messages", None) or [str(err)]
                for msg in messages:
                    bucket.append(ErrorDetail(str(msg), code=code))
        if details:
            return DRFValidationError(details)

    error_list = getattr(exc, "error_list", None)
    if isinstance(error_list, list):
        items: list[ErrorDetail] = []
        for err in error_list:
            code = str(getattr(err, "code", None) or "invalid")
            messages = getattr(err, "messages", None) or [str(err)]
            for msg in messages:
                items.append(ErrorDetail(str(msg), code=code))
        if items:
            return DRFValidationError(items)

    return DRFValidationError(
        [ErrorDetail(str(exc) or "Invalid input.", code="invalid")]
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
        "cause_class": bounded_name(type(cause).__name__)
        if cause is not None
        else None,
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
    Credentials in the error text are always masked (``sk-proj-***``); field
    names and the envelope's shape are kept.
    """
    from tfc.logging.credential_scrub import scrub_error_payload

    response = _error_response(exc, context)
    if response is not None:
        try:
            response.data = scrub_error_payload(response.data)
        except Exception:  # noqa: BLE001 - fail closed: never send unchecked text
            logger.warning("api_error_scrub_failed", status_code=response.status_code)
            response.data = build_error_envelope(
                "Request failed.", status_code=response.status_code
            )
    return response


def _error_response(exc, context):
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
            method=method
            if method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
            else None,
            route_template=route
            if isinstance(route, str) and len(route) <= 256
            else None,
            **_cache_unavailable_metadata(exc),
        )
        exc = CacheUnavailable()
    elif isinstance(exc, DjangoValidationError):
        exc = _django_validation_error_to_drf(exc)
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
        extra = None
        if isinstance(exc, ViewerReadOnly) and exc.action:
            extra = {"action": exc.action}
        elif isinstance(exc, APIKeyRetired) and getattr(exc, "create_url", None):
            extra = {"create_url": exc.create_url}
        response.data = build_error_envelope(
            response.data,
            status_code=response.status_code,
            code=exception_code(exc),
            details=error_details(response.data),
            extra=extra,
        )

    return response
