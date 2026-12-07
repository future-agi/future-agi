"""Python MCP server backed by OpenAPI-generated Django API tools.

Authentication: API key or OAuth Bearer token on each request.

Streamable HTTP uses a single /mcp endpoint (stateless) — no persistent connections,
no session affinity, survives server restarts, horizontally scalable.
"""

import json
import os
import time
from contextvars import ContextVar

import structlog
from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_server.api_executor import (
    APIExecutionError,
    MCPRequestContext,
    ensure_urlconf_loaded,
    executor,
)
from mcp_server.generated_registry import registry
from mcp_server.response_limits import ResponseTooLargeError, bounded_response
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization,
    get_current_user,
    get_current_workspace,
    set_workspace_context,
)
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.error_codes import get_error_message

logger = structlog.get_logger(__name__)

# The exact tenant each request authenticated as. Kept separately from the
# workspace context so the executor also receives the OrgApiKey that granted it.
_request_context: ContextVar[MCPRequestContext | None] = ContextVar(
    "mcp_request_context", default=None
)

# Build allowed hosts from MCP_SERVER_BASE_URL for DNS rebinding protection.
_mcp_base_url = os.environ.get("MCP_SERVER_BASE_URL", "")
_allowed_hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*"]
if _mcp_base_url:
    from urllib.parse import urlparse

    _parsed = urlparse(_mcp_base_url)
    if _parsed.hostname:
        _allowed_hosts.append(_parsed.hostname)
        if _parsed.port:
            _allowed_hosts.append(f"{_parsed.hostname}:{_parsed.port}")

# Create the low-level MCP server so inputSchema comes directly from OpenAPI.
mcp = Server(
    "Future AGI",
    instructions=(
        "You are connected to the Future AGI platform. "
        "Use the available tools to explore evaluations, datasets, traces, "
        "and other resources in your workspace."
    ),
)

_transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=_allowed_hosts,
)


class APIKeyExpired(Exception):
    """The key pair matched a key whose ``expires_at`` has passed."""


class WorkspaceDenied(Exception):
    """An unbound key named a workspace it may not use, or a token's user can
    no longer open the token's workspace."""


def _authenticate_and_set_context(
    api_key: str, secret_key: str, workspace_id: str | None = None
) -> MCPRequestContext | None:
    """Authenticate via API key and set per-request context.

    Raises ``APIKeyExpired`` for an expired key so the caller can answer with
    the same distinct error the REST API gives instead of "Invalid credentials".
    """
    from accounts.models.user import OrgApiKey
    from accounts.models.workspace import Workspace
    from accounts.services.api_key_user import api_key_user
    from mcp_server.usage_helpers import connection_turned_off

    try:
        # Use .all() to skip BaseModelManager workspace filtering. Not
        # filtered on enabled: REST auth disables a key once it expires, and
        # that key must still read as expired here, not as a wrong key.
        org_api_key = (
            OrgApiKey.objects.all()
            .select_related("organization", "workspace")
            .get(api_key=api_key, secret_key=secret_key, deleted=False)
        )
    except OrgApiKey.DoesNotExist:
        logger.warning("mcp_auth_failed", api_key_prefix=api_key[:8] if api_key else "")
        return None

    if org_api_key.is_expired:
        logger.warning("mcp_auth_key_expired", api_key_prefix=api_key[:8])
        raise APIKeyExpired
    if not org_api_key.enabled:
        logger.warning("mcp_auth_failed", api_key_prefix=api_key[:8])
        return None

    # An ingest key may only write spans to the collector, even if a user was
    # attached to it.
    if org_api_key.type == "ingest":
        logger.warning("mcp_auth_ingest_key_refused", org=str(org_api_key.organization))
        return None
    # The platform's own per-workspace key only sends spans to the collector.
    if org_api_key.type == "platform_emit":
        logger.warning(
            "mcp_auth_platform_emit_key_refused", org=str(org_api_key.organization)
        )
        return None
    # A coding agent's key may make only the simulate calls its loop needs, and no
    # MCP tool is one of them.
    if org_api_key.type == "coding_agent":
        logger.warning(
            "mcp_auth_coding_agent_key_refused", org=str(org_api_key.organization)
        )
        return None
    # An RL trainer's key may call only the RL front door.
    if org_api_key.type == "rl_trainer":
        logger.warning(
            "mcp_auth_rl_trainer_key_refused", org=str(org_api_key.organization)
        )
        return None

    # A system key acts as its organization's earliest linked user and is refused
    # if that user is deactivated or not an active member; it never acts as a later
    # user. Any other key acts as its own user. A missing or deactivated user is
    # refused like a wrong key pair.
    user = api_key_user(org_api_key)
    if user is None:
        logger.warning(
            "mcp_auth_no_user",
            key_type=org_api_key.type,
            org=str(org_api_key.organization),
        )
        return None

    # A user who is no longer a member of the key's organization is refused
    # the same way, as the OAuth entry does.
    organization = org_api_key.organization
    if user.get_membership_level(organization) is None:
        logger.warning(
            "mcp_auth_not_a_member",
            key_type=org_api_key.type,
            user_id=str(user.id),
            org=str(organization),
        )
        return None

    workspace = org_api_key.workspace
    if workspace is None and workspace_id:
        # An unbound key may name its target workspace, as on the REST API. The
        # workspace must be active, in the key's organization and open to the
        # acting user; otherwise refuse rather than write elsewhere.
        try:
            workspace = (
                Workspace.objects.all()
                .filter(id=workspace_id, organization=organization, is_active=True)
                .first()
            )
        except (ValueError, ValidationError):
            workspace = None
        if workspace is None:
            logger.warning("mcp_auth_workspace_denied", org=str(organization))
            raise WorkspaceDenied
    if workspace is None:
        workspace = (
            Workspace.objects.all()
            .filter(organization=organization, is_default=True, is_active=True)
            .first()
        )
    # However the workspace was resolved (named, stored on the key, or the
    # default), it must still be active and open to the acting user. tools/list
    # never reaches the executor, which checks this for tool calls.
    if workspace is not None and (
        workspace.deleted
        or not workspace.is_active
        or workspace.organization_id != organization.id
        or not user.can_access_workspace(workspace)
    ):
        logger.warning("mcp_auth_workspace_denied", org=str(organization))
        raise WorkspaceDenied
    # Turning the connection off in settings stops key access too.
    if connection_turned_off(user, workspace):
        logger.warning("mcp_auth_connection_inactive", user_id=str(user.id))
        return None

    return _bind_context(
        MCPRequestContext(
            user=user,
            organization=organization,
            workspace=workspace,
            api_key=org_api_key,
        )
    )


def _authenticate_via_oauth(token: str) -> MCPRequestContext | None:
    """Authenticate via OAuth Bearer token and set per-request context."""
    from accounts.models.organization import Organization
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from mcp_server.models.connection import MCPConnection
    from mcp_server.oauth_provider import (
        access_token_connection_id,
        access_token_is_revoked,
    )
    from mcp_server.oauth_utils import decrypt_oauth_token
    from mcp_server.usage_helpers import connection_turned_off

    payload = decrypt_oauth_token(token)
    if not payload or payload.get("type") != "mcp_oauth":
        return None
    # The token decrypts until it expires, so a revoked one is refused here.
    if access_token_is_revoked(token):
        logger.warning("mcp_oauth_token_revoked", user_id=payload.get("user_id"))
        return None

    try:
        user = (
            User.objects.all().select_related("organization").get(id=payload["user_id"])
        )
    except User.DoesNotExist:
        return None
    if not user.is_active:
        logger.warning("mcp_oauth_user_inactive", user_id=str(user.id))
        return None

    # Resolve the tenant from the token claim, not from mutable user state: a
    # token minted for one organization must not silently authenticate as
    # whatever organization the user belongs to now.
    org_id = payload.get("org_id")
    if not org_id:
        logger.warning("mcp_oauth_missing_org_claim", user_id=str(user.id))
        return None
    organization = Organization.objects.filter(id=org_id).first()
    if organization is None or user.get_membership_level(organization) is None:
        logger.warning(
            "mcp_oauth_org_claim_mismatch",
            user_id=str(user.id),
            org_id=str(org_id),
        )
        return None

    workspace = None
    claimed_workspace_id = payload.get("workspace_id")
    if claimed_workspace_id:
        workspace = (
            Workspace.objects.all()
            .filter(
                id=claimed_workspace_id,
                organization=organization,
                is_active=True,
            )
            .first()
        )
        if workspace is None:
            # The workspace named by the token is gone, inactive, or belongs to
            # another organization. Fail closed instead of falling back.
            logger.warning(
                "mcp_oauth_workspace_claim_invalid",
                user_id=str(user.id),
                org_id=str(organization.id),
                workspace_id=str(claimed_workspace_id),
            )
            return None
    else:
        workspace = (
            Workspace.objects.all()
            .filter(organization=organization, is_default=True, is_active=True)
            .first()
        )

    # The token must still be on record, and so must the connection it is bound
    # to: a provider token until it is revoked, bound to the connection its
    # grant named; a token from the legacy views while its connection still
    # holds it. A deleted connection is never replaced for a bearer.
    connections = MCPConnection.no_workspace_objects.filter(user=user, deleted=False)
    bound_id = access_token_connection_id(token)
    try:
        if bound_id is not None:
            connection = connections.filter(id=bound_id).first()
        else:
            connection = connections.filter(
                is_active=True, oauth_token_encrypted=token
            ).first()
    except (ValueError, ValidationError):
        connection = None
    if connection is None:
        logger.warning("mcp_oauth_token_not_on_record", user_id=str(user.id))
        return None
    if workspace is not None and not user.can_access_workspace(workspace):
        logger.warning("mcp_oauth_workspace_denied", user_id=str(user.id))
        raise WorkspaceDenied
    if not connection.is_active or connection_turned_off(user, workspace):
        logger.warning("mcp_oauth_connection_inactive", user_id=str(user.id))
        return None
    # A grant bound to another workspace (the default moved since consent) is
    # refused, never switched to this one.
    if connection.workspace_id != (workspace.id if workspace else None):
        logger.warning("mcp_oauth_connection_workspace_mismatch", user_id=str(user.id))
        return None

    return _bind_context(
        MCPRequestContext(
            user=user,
            organization=organization,
            workspace=workspace,
            oauth_scopes=_parse_oauth_scopes(payload.get("scope")),
            connection_id=connection.id,
        )
    )


def _parse_oauth_scopes(raw) -> frozenset[str]:
    """The tool groups an access token's ``scope`` claim grants.

    Tokens carry a list of group slugs; a space- or comma-separated string is
    accepted too. Anything else grants nothing, so a malformed claim fails
    closed rather than falling back to every group.
    """
    if isinstance(raw, str):
        items = raw.replace(",", " ").split()
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [item.strip() for item in raw if isinstance(item, str)]
    else:
        items = []
    return frozenset(item for item in items if item)


def _tool_in_token_scope(context: MCPRequestContext, tool) -> bool:
    """Whether the caller's OAuth token, if any, was granted the tool's group."""
    return context.oauth_scopes is None or tool.group in context.oauth_scopes


def _bind_context(context: MCPRequestContext) -> MCPRequestContext:
    set_workspace_context(
        workspace=context.workspace,
        organization=context.organization,
        user=context.user,
    )
    _request_context.set(context)
    return context


def _clear_context() -> None:
    _request_context.set(None)
    clear_workspace_context()


def _current_context() -> MCPRequestContext | None:
    context = _request_context.get()
    if context is not None:
        return context
    organization = get_current_organization()
    workspace = get_current_workspace()
    user = get_current_user()
    if not organization or not user:
        return None
    return MCPRequestContext(user=user, organization=organization, workspace=workspace)


def _enabled_tools_for_context(context: MCPRequestContext):
    from mcp_server.models.connection import MCPConnection
    from mcp_server.usage_helpers import get_enabled_tools, get_or_create_connection

    if context.oauth_scopes is not None or context.connection_id is not None:
        # A bearer lists and calls through the connection its grant is bound
        # to and never creates one. Deleted, turned off, or for another
        # workspace than the request acts in: nothing.
        connection = MCPConnection.no_workspace_objects.filter(
            id=context.connection_id,
            workspace=context.workspace,
            deleted=False,
            is_active=True,
        ).first()
        if connection is None:
            return None, set()
    else:
        connection = get_or_create_connection(
            context.user, context.organization, context.workspace
        )
    enabled = get_enabled_tools(connection)
    if context.oauth_scopes is not None:
        enabled = {
            name
            for name in enabled
            if (tool := registry.get(name)) is not None
            and _tool_in_token_scope(context, tool)
        }
    return connection, enabled


def _json_safe(value):
    return json.loads(json.dumps(value, default=str))


def _error_result(message: str, *, code: str, data=None) -> CallToolResult:
    payload = {"error": {"code": code, "message": message[:2000]}}
    if data is not None:
        try:
            payload["error"]["details"] = bounded_response(_json_safe(data))
        except ResponseTooLargeError:
            payload["error"]["details"] = "Error details exceeded the MCP size limit."
    return CallToolResult(
        content=[
            TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
        ],
        structuredContent=payload,
        isError=True,
    )


@mcp.list_tools()
async def list_generated_tools():
    context = _current_context()
    if context is None:
        return []
    _, enabled_names = await sync_to_async(_enabled_tools_for_context)(context)
    return [
        tool.to_mcp_tool() for tool in registry.list_all() if tool.name in enabled_names
    ]


# The executor validates with a cached validator on its Django worker thread.
@mcp.call_tool(validate_input=False)
async def call_generated_tool(name: str, arguments: dict):
    context = _current_context()
    if context is None:
        return _error_result("Not authenticated", code="UNAUTHENTICATED")

    tool = registry.get(name)
    if tool is None:
        return _error_result(f"Tool not found: {name}", code="NOT_FOUND")
    # Refuse out-of-scope tools before any bookkeeping, rate limiting or dispatch.
    if not _tool_in_token_scope(context, tool):
        return _error_result(
            f"Tool is outside the token's granted scopes: {name}",
            code="FORBIDDEN",
            data={"required_scope": tool.group},
        )

    from mcp_server.exceptions import RateLimitExceededError
    from mcp_server.rate_limiter import check_rate_limit, get_rate_limit_tier
    from mcp_server.usage_helpers import (
        get_or_create_session,
        record_usage,
        update_session_counters,
    )

    connection, enabled_names = await sync_to_async(_enabled_tools_for_context)(context)
    if name not in enabled_names:
        return _error_result(f"Tool is disabled: {name}", code="FORBIDDEN")

    try:
        tier = await sync_to_async(get_rate_limit_tier)(context.organization)
        await sync_to_async(check_rate_limit)(str(context.organization.id), tier)
    except RateLimitExceededError as exc:
        return _error_result(str(exc), code="RATE_LIMITED")

    session = await sync_to_async(get_or_create_session)(
        connection, transport="streamable_http"
    )
    started_at = time.time()
    try:
        data = await executor.execute(tool, arguments, context)
        payload = _json_safe(data if isinstance(data, dict) else {"result": data})
        is_error = False
        error_message = ""
        result = CallToolResult(
            content=[
                TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
            ],
            structuredContent=payload,
            isError=False,
        )
    except APIExecutionError as exc:
        is_error = True
        error_message = str(exc)
        result = _error_result(str(exc), code=f"HTTP_{exc.status_code}", data=exc.data)
    except Exception as exc:
        logger.exception("mcp_generated_tool_failed", tool=name)
        is_error = True
        error_message = str(exc)
        result = _error_result(str(exc), code="INTERNAL_ERROR")

    latency_ms = int((time.time() - started_at) * 1000)
    try:
        await sync_to_async(record_usage)(
            session=session,
            tool_name=name,
            tool_group=tool.group,
            params=arguments,
            status="error" if is_error else "success",
            error_msg=error_message,
            latency_ms=latency_ms,
        )
        await sync_to_async(update_session_counters)(session, is_error)
    except Exception:
        logger.exception("usage_recording_failed", tool=name)
    return result


_streamable_app = None
_session_manager = None
_oauth_app = None


class _OAuthRegistrationJSONErrorMiddleware:
    """Turn malformed registration JSON into an OAuth metadata error.

    Wraps only the registration route's app, so the route has already matched;
    no path check here, because a mounted app keeps its prefix in scope["path"].
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        try:
            await self.app(scope, receive, send)
        except (json.JSONDecodeError, UnicodeDecodeError):
            response = JSONResponse(
                {
                    "error": "invalid_client_metadata",
                    "error_description": "Request body must contain valid JSON.",
                },
                status_code=400,
            )
            await response(scope, receive, send)


def get_mcp_oauth_app():
    """Get cached Starlette app with MCP OAuth routes.

    Creates auth routes (metadata, register, authorize, token, revoke) and
    protected resource metadata routes using the MCP SDK's built-in handlers,
    backed by our FutureAGIOAuthProvider.
    """
    global _oauth_app
    if _oauth_app is None:
        import os

        from mcp.server.auth.routes import (
            create_auth_routes,
            create_protected_resource_routes,
        )
        from mcp.server.auth.settings import (
            ClientRegistrationOptions,
            RevocationOptions,
        )
        from pydantic import AnyHttpUrl
        from starlette.applications import Starlette

        from mcp_server.constants import TOOL_GROUPS
        from mcp_server.oauth_provider import FutureAGIOAuthProvider

        base_url = os.environ.get("MCP_SERVER_BASE_URL", "http://localhost:8000")

        provider = FutureAGIOAuthProvider()

        auth_routes = create_auth_routes(
            provider=provider,
            issuer_url=AnyHttpUrl(base_url),
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=list(TOOL_GROUPS.keys()),
                default_scopes=list(TOOL_GROUPS.keys()),
            ),
            revocation_options=RevocationOptions(enabled=True),
        )

        resource_routes = create_protected_resource_routes(
            resource_url=AnyHttpUrl(f"{base_url}/mcp"),
            authorization_servers=[AnyHttpUrl(base_url)],
            scopes_supported=list(TOOL_GROUPS.keys()),
        )

        from mcp_server.oauth_registration_limit import RegistrationLimit

        app = Starlette(routes=auth_routes + resource_routes)
        for route in auth_routes:
            if route.path == "/register":
                route.app = _OAuthRegistrationJSONErrorMiddleware(route.app)
                break
        # The limiter wraps the whole app, so malformed registrations count too.
        _oauth_app = RegistrationLimit(app)
    return _oauth_app


def get_mcp_streamable_app():
    """Get the cached MCP Streamable HTTP Starlette app.

    Returns a Starlette app with a single /mcp route.
    Stateless mode — no persistent sessions, survives restarts.
    """
    global _session_manager, _streamable_app
    if _streamable_app is None:
        _session_manager = StreamableHTTPSessionManager(
            app=mcp,
            event_store=None,
            json_response=True,
            stateless=True,
            security_settings=_transport_security,
            # MCP 1.30 defaults this to 4 MiB, which 413s tool calls carrying
            # inline base64 media (e.g. add_dataset_rows cells) that the rest
            # of the ingress path already accepts; match the same ceiling
            # Django and nginx enforce everywhere else (DATA_UPLOAD_MAX_MEMORY_SIZE).
            max_request_body_size=settings.DATA_UPLOAD_MAX_MEMORY_SIZE,
        )

        class StreamableHTTPASGIApp:
            async def __call__(self, scope, receive, send):
                await _session_manager.handle_request(scope, receive, send)

        _streamable_app = Starlette(
            routes=[Route("/mcp", endpoint=StreamableHTTPASGIApp())],
            lifespan=lambda app: _session_manager.run(),
        )
    return _streamable_app


async def mcp_streamable_with_auth(scope, receive, send):
    """Keep each MCP request's synchronous work off other clients' executor."""
    from django.db import close_old_connections

    async with ThreadSensitiveContext():
        _clear_context()
        await sync_to_async(close_old_connections)()
        # Import view modules before this request's workspace is bound; see
        # ensure_urlconf_loaded for why the order matters on a cold worker.
        await sync_to_async(ensure_urlconf_loaded)()
        try:
            await _mcp_streamable_with_auth(scope, receive, send)
        finally:
            _clear_context()
            await sync_to_async(close_old_connections)()


async def _mcp_streamable_with_auth(scope, receive, send):
    """ASGI middleware that authenticates every request before delegating to MCP.

    Unlike SSE (which authenticated once on connect), Streamable HTTP is stateless
    so every POST /mcp request must carry credentials.

    Supports: Bearer token (OAuth) or X-Api-Key + X-Secret-Key headers.
    """
    import os

    from asgiref.sync import sync_to_async
    from starlette.responses import Response as StarletteResponse

    headers = dict(scope.get("headers", []))
    headers_str = {k.decode(): v.decode() for k, v in headers.items()}

    method = scope.get("method", "GET")

    # Build WWW-Authenticate header for 401 responses (RFC 9728)
    base_url = os.environ.get("MCP_SERVER_BASE_URL", "http://localhost:8000")
    www_auth = f'Bearer resource_metadata="{base_url}/.well-known/oauth-protected-resource/mcp"'

    async def deny_workspace():
        response = StarletteResponse(
            content='{"error":"access_denied","error_description":"Access denied to this workspace"}',
            status_code=403,
            headers={"Content-Type": "application/json"},
        )
        await response(scope, receive, send)

    # Authenticate every request (GET for session init, POST for tool calls, DELETE for cleanup)
    context = None

    # Try Bearer token first (OAuth)
    auth_header = headers_str.get("authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
        try:
            context = await sync_to_async(_authenticate_via_oauth)(token)
        except WorkspaceDenied:
            await deny_workspace()
            return
        if not context:
            response = StarletteResponse(
                content='{"error":"invalid_token","error_description":"Invalid or expired token"}',
                status_code=401,
                headers={
                    "Content-Type": "application/json",
                    "WWW-Authenticate": www_auth,
                },
            )
            await response(scope, receive, send)
            return

    # Fall back to API key auth
    if not context:
        api_key = headers_str.get("x-api-key", "")
        secret_key = headers_str.get("x-secret-key", "")

        if not api_key or not secret_key:
            response = StarletteResponse(
                content='{"error":"invalid_token","error_description":"Authentication required"}',
                status_code=401,
                headers={
                    "Content-Type": "application/json",
                    "WWW-Authenticate": www_auth,
                },
            )
            await response(scope, receive, send)
            return

        try:
            context = await sync_to_async(_authenticate_and_set_context)(
                api_key, secret_key, headers_str.get("x-workspace-id") or None
            )
        except WorkspaceDenied:
            await deny_workspace()
            return
        except APIKeyExpired:
            response = StarletteResponse(
                content=json.dumps(
                    {
                        "error": "invalid_token",
                        "error_description": get_error_message("API_KEY_EXPIRED"),
                        "code": ApiErrorCode.API_KEY_EXPIRED.value,
                    }
                ),
                status_code=401,
                headers={
                    "Content-Type": "application/json",
                    "WWW-Authenticate": www_auth,
                },
            )
            await response(scope, receive, send)
            return
        if not context:
            response = StarletteResponse(
                content='{"error":"invalid_token","error_description":"Invalid credentials"}',
                status_code=401,
                headers={
                    "Content-Type": "application/json",
                    "WWW-Authenticate": www_auth,
                },
            )
            await response(scope, receive, send)
            return

    logger.debug(
        "mcp_request_authenticated",
        method=method,
        org_id=str(context.organization.id),
        user=str(context.user.id),
    )

    # Delegate to MCP Streamable HTTP app
    # Session manager is started via ASGI lifespan in asgi.py
    app = get_mcp_streamable_app()
    await app(scope, receive, send)
