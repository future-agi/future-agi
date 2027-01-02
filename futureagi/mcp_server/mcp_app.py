"""Python MCP server backed by OpenAPI-generated Django API tools.

Authentication: API key or OAuth Bearer token on each request.

Streamable HTTP uses a single /mcp endpoint (stateless) — no persistent connections,
no session affinity, survives server restarts, horizontally scalable.
"""

import json
import time
from contextvars import ContextVar
from urllib.parse import urlsplit

import structlog
from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import McpError
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_REQUEST,
    CallToolResult,
    ErrorData,
    TextContent,
)
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp

from mcp_server.api_executor import (
    APIExecutionError,
    MCPRequestContext,
    ensure_urlconf_loaded,
    executor,
)
from mcp_server.generated_registry import registry
from mcp_server.public_url import absolute_mcp_public_url, mcp_public_url
from mcp_server.response_limits import ResponseTooLargeError, bounded_response
from mcp_server.surface import (
    DEFAULT_SURFACE,
    INSTRUCTIONS,
    META_GROUP,
    META_TOOLS,
    RUN_READ_TOOL,
    RUN_WRITE_TOOL,
    SEARCH_TOOL,
    Surface,
    SurfaceError,
    listed_tools,
    nearest,
    run_search,
    searchable,
    surface_from_request,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization,
    get_current_user,
    get_current_workspace,
    set_workspace_context,
)
from tfc.routers import primary_required
from tfc.utils.api_errors import ApiErrorCode, first_error_code
from tfc.utils.error_codes import get_error_message

logger = structlog.get_logger(__name__)

# The exact tenant each request authenticated as. Kept separately from the
# workspace context so the executor also receives the OrgApiKey that granted it.
_request_context: ContextVar[MCPRequestContext | None] = ContextVar(
    "mcp_request_context", default=None
)
_request_session_id: ContextVar[str | None] = ContextVar(
    "mcp_request_session_id", default=None
)

# The tool list this request asked for, from its URL or headers (see surface.py).
_request_surface: ContextVar[Surface] = ContextVar(
    "mcp_request_surface", default=DEFAULT_SURFACE
)

# Create the low-level MCP server so inputSchema comes directly from OpenAPI.
mcp = Server("Future AGI", instructions=INSTRUCTIONS)


def _transport_security_settings() -> TransportSecuritySettings:
    """Allow loopback on any port plus the MCP public URL's host, exactly.

    The public host never gets a port wildcard, and nothing comes from a
    request's Host header.
    """
    public = urlsplit(mcp_public_url())
    hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*"]
    origins = []
    if public.hostname:
        host = public.hostname
        if ":" in host:
            host = f"[{host}]"
        hosts.append(host)
        authority = host
        if public.port is not None:
            hosts.append(f"{host}:{public.port}")
            if (public.scheme, public.port) not in {("https", 443), ("http", 80)}:
                authority = f"{host}:{public.port}"
        origins.append(f"{public.scheme}://{authority}")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


class APIKeyExpired(Exception):
    """The key pair matched a key whose ``expires_at`` has passed."""


class WorkspaceDenied(Exception):
    """The key has no usable workspace for this request."""


class OrganizationWaitlisted(Exception):
    """The credential's organization is on the launch waitlist."""


@primary_required
def _authenticate_and_set_context(
    api_key: str, secret_key: str, workspace_id: str | None = None
) -> MCPRequestContext | None:
    """Authenticate via API key and set per-request context.

    Raises ``APIKeyExpired`` for an expired key so the caller can answer with
    the same distinct error the REST API gives instead of "Invalid credentials".
    """
    from accounts.api_key_policy import reject_if_retired
    from accounts.key_scopes import refuse_scoped_key_request
    from accounts.models.user import OrgApiKey
    from accounts.models.workspace import Workspace
    from accounts.services.api_key_user import api_key_user
    from accounts.services.org_api_key_secret import get_org_api_key_for_secret
    from accounts.waitlist.gate import org_is_gated
    from tfc.permissions.rbac import is_workspace_bound_org_key

    try:
        # Use no_workspace_objects to skip BaseModelManager workspace filtering.
        # Not filtered on enabled: REST auth disables a key once it expires, and
        # that key must still read as expired here, not as a wrong key.
        org_api_key = get_org_api_key_for_secret(
            OrgApiKey.no_workspace_objects.select_related("organization"),
            api_key,
            secret_key,
        )
    except OrgApiKey.DoesNotExist:
        logger.warning("mcp_auth_failed", api_key_prefix=api_key[:8] if api_key else "")
        return None

    if org_api_key.is_expired:
        logger.warning("mcp_auth_key_expired", api_key_prefix=api_key[:8])
        raise APIKeyExpired
    reject_if_retired(org_api_key)
    # Before the enabled check, as on the REST API: a gated org's disabled
    # system key reads as waitlisted, not as a wrong key.
    if org_is_gated(org_api_key.organization):
        logger.warning("mcp_auth_waitlisted", org=str(org_api_key.organization_id))
        raise OrganizationWaitlisted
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
    membership = user.get_membership(organization)
    if organization is None or membership is None:
        logger.warning(
            "mcp_auth_not_a_member",
            key_type=org_api_key.type,
            user_id=str(user.id),
            org=str(organization),
        )
        return None

    # Narrow-scope keys (e.g. observe:read, evaluations:run) cannot access MCP tools.
    refuse_scoped_key_request(None, org_api_key)

    # Only a workspace-bound key is fixed to its stored workspace. The system
    # key uses its stored workspace when no header is sent and that workspace
    # is usable, and otherwise chooses a workspace like an unbound key.
    bound_id = (
        org_api_key.workspace_id if is_workspace_bound_org_key(org_api_key) else None
    )
    target_id = bound_id or workspace_id
    workspaces = Workspace.objects.filter(organization=organization, is_active=True)
    if membership.level_or_legacy < Level.ADMIN:
        workspaces = workspaces.filter(
            Q(memberships__organization_membership=membership)
            | Q(memberships__organization_membership__isnull=True),
            memberships__user=user,
            memberships__is_active=True,
            memberships__deleted=False,
        )

    if target_id:
        try:
            workspace = workspaces.filter(pk=target_id).first()
        except (ValueError, ValidationError):
            workspace = None
    else:
        workspace = (
            workspaces.filter(pk=org_api_key.workspace_id).first()
            if org_api_key.type == "system" and org_api_key.workspace_id is not None
            else None
        )
        if workspace is None:
            # Prefer the default when it is accessible; otherwise use the
            # first accessible active workspace, without creating a membership.
            workspace = workspaces.order_by("-is_default", "created_at", "pk").first()
    if workspace is None:
        logger.warning("mcp_auth_workspace_denied", org=str(organization))
        raise WorkspaceDenied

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
    from accounts.waitlist.gate import org_is_gated
    from mcp_server.models.oauth_revocation import MCPOAuthAccessRevocation
    from mcp_server.oauth_provider import (
        access_token_is_active_in_cache,
        access_token_is_revoked,
        grant_is_revoked,
    )
    from mcp_server.oauth_revocation import (
        connection_is_usable,
        resolve_accessible_workspace,
    )
    from mcp_server.oauth_utils import (
        decrypt_oauth_token,
        is_canonical_oauth_token,
        session_hash_matches,
        widen_pre_split_scopes,
    )
    from mcp_server.refresh_tokens import refresh_family_revocation_reason

    if not is_canonical_oauth_token(token):
        return None
    payload = decrypt_oauth_token(token)
    if not payload or payload.get("type") != "mcp_oauth":
        return None
    # The token decrypts until it expires, so a revoked token or grant is
    # refused here.
    if access_token_is_revoked(token) or grant_is_revoked(payload.get("grant_id")):
        logger.warning("mcp_oauth_token_revoked", user_id=payload.get("user_id"))
        return None
    # Cache-backed SDK tokens also require their active allowlist entry, so
    # losing a revocation marker or flushing cache never resurrects a token.
    if payload.get("cache_backed") and not access_token_is_active_in_cache(token):
        logger.warning(
            "mcp_oauth_token_not_active_in_cache", user_id=payload.get("user_id")
        )
        return None
    if MCPOAuthAccessRevocation.is_revoked(token):
        logger.warning("mcp_oauth_token_revoked_db", user_id=payload.get("user_id"))
        return None
    family_revocation = refresh_family_revocation_reason(payload)
    if family_revocation is not None:
        logger.warning(
            "mcp_oauth_refresh_family_revoked",
            user_id=payload.get("user_id"),
            reason=family_revocation,
        )
        return None

    try:
        user = (
            User.objects.all().select_related("organization").get(id=payload["user_id"])
        )
    except (User.DoesNotExist, ValueError, ValidationError):
        return None
    if not user.is_active:
        logger.warning("mcp_oauth_user_inactive", user_id=str(user.id))
        return None
    if not session_hash_matches(user, payload.get("session_hash")):
        logger.warning("mcp_oauth_session_hash_mismatch", user_id=str(user.id))
        return None

    # Resolve the tenant from the token claim, not from mutable user state: a
    # token minted for one organization must not silently authenticate as
    # whatever organization the user belongs to now.
    org_id = payload.get("org_id")
    if not org_id:
        logger.warning("mcp_oauth_missing_org_claim", user_id=str(user.id))
        return None
    try:
        organization = Organization.objects.filter(id=org_id).first()
    except (ValueError, ValidationError):
        organization = None
    if organization is None or user.get_membership_level(organization) is None:
        logger.warning(
            "mcp_oauth_org_claim_mismatch",
            user_id=str(user.id),
            org_id=str(org_id),
        )
        return None
    if org_is_gated(organization):
        logger.warning("mcp_oauth_waitlisted", user_id=str(user.id))
        raise OrganizationWaitlisted

    claimed_workspace_id = payload.get("workspace_id")
    workspace, workspace_ok = resolve_accessible_workspace(
        user, organization, claimed_workspace_id
    )
    if not workspace_ok or workspace is None:
        # The workspace named by the token is gone, inactive, belongs to another
        # organization, or the user no longer has access to it. Fail closed.
        logger.warning(
            "mcp_oauth_workspace_claim_invalid",
            user_id=str(user.id),
            org_id=str(organization.id),
            workspace_id=str(claimed_workspace_id) if claimed_workspace_id else None,
        )
        return None

    connection_id = payload.get("connection_id")
    connection_generation = payload.get("connection_generation")
    api_key_id = payload.get("api_key_id")
    if not connection_is_usable(
        user,
        organization,
        workspace,
        connection_id=connection_id,
        require_row=bool(connection_id),
        expected_generation=connection_generation,
        require_generation=bool(connection_id),
        expected_api_key_id=api_key_id,
        expected_db_token=token if payload.get("db_backed") else None,
    ):
        logger.warning(
            "mcp_oauth_connection_inactive",
            user_id=str(user.id),
            org_id=str(organization.id),
            workspace_id=str(workspace.id),
        )
        return None

    oauth_scopes = _parse_oauth_scopes(payload.get("scope"))
    pre_split = payload.get("scope_version") is None
    if pre_split:
        oauth_scopes = frozenset(widen_pre_split_scopes(oauth_scopes))
    return _bind_context(
        MCPRequestContext(
            user=user,
            organization=organization,
            workspace=workspace,
            oauth_scopes=oauth_scopes,
            pre_split_scopes=pre_split,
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
    if context.oauth_scopes is None:
        return True
    return tool.group in context.oauth_scopes and not _needs_new_sign_in(context, tool)


def _needs_new_sign_in(context: MCPRequestContext, tool) -> bool:
    """Whether the tool joined its group after this token's sign-in was approved."""
    from mcp_server.oauth_utils import PRE_SPLIT_EVAL_WRITES

    return (
        context.pre_split_scopes
        and tool.group == "observability_eval_writes"
        and tool.name not in PRE_SPLIT_EVAL_WRITES
    )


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
    _request_session_id.set(None)
    _request_surface.set(DEFAULT_SURFACE)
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
    from mcp_server.usage_helpers import get_enabled_tools, get_or_create_connection

    connection = get_or_create_connection(
        context.user, context.organization, context.workspace
    )
    if not connection.is_active:
        return connection, set()
    enabled = get_enabled_tools(connection)
    if context.api_key is None:
        enabled = {
            name
            for name in enabled
            if (tool := registry.get(name)) is not None and not tool.requires_api_key
        }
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
    return listed_tools(_request_surface.get(), enabled_names)


CLIENT_ARGUMENT = "wait_for_previous"


def _unwrap_run(runner: str, arguments: dict):
    """The tool and arguments inside a run_* call, or the error to answer with."""
    name = arguments.get("name")
    inner = arguments.get("arguments")
    if isinstance(inner, str):
        # Some clients send nested objects as JSON text.
        try:
            inner = json.loads(inner) if inner.strip() else {}
        except (ValueError, RecursionError):
            pass  # Still a text, which is refused below.
    if not isinstance(name, str) or not name.strip():
        problem = "name is required: the tool name that search_tools returned."
    elif name in META_TOOLS:
        problem = f"{name} cannot be run through {runner}. Call it directly."
    elif inner is not None and not isinstance(inner, dict):
        problem = "arguments must be an object that matches the tool's input_schema."
    elif stray := sorted(set(arguments) - {"name", "arguments"}):
        problem = f"Put {', '.join(stray)} inside arguments, next to name."
    else:
        return name.strip(), inner or {}, None
    return None, {}, _error_result(problem, code="HTTP_400")


def _without_client_argument(arguments: dict, input_schema: dict) -> dict:
    """Gemini CLI adds ``wait_for_previous`` to every tool, for its own scheduler, and
    sends the value on. A tool that has no such input ignores it."""
    if CLIENT_ARGUMENT in (input_schema.get("properties") or {}):
        return arguments
    return {name: item for name, item in arguments.items() if name != CLIENT_ARGUMENT}


async def _tool_not_found(context: MCPRequestContext, name: str) -> CallToolResult:
    _, enabled_names = await sync_to_async(_enabled_tools_for_context)(context)
    offered = searchable(_request_surface.get(), enabled_names)
    close = nearest(name, [tool["name"] for tool in offered])
    hint = f" Did you mean {', '.join(close)}?" if close else ""
    return _error_result(
        f"Tool not found: {name[:100]}.{hint} Use search_tools to find a tool.",
        code="NOT_FOUND",
        data={"similar": close},
    )


async def _search_catalog(
    context: MCPRequestContext, arguments: dict
) -> CallToolResult:
    """Answer search_tools: only tools this caller could run right now."""
    from mcp_server.exceptions import RateLimitExceededError, SessionRevokedError
    from mcp_server.rate_limiter import check_rate_limit, get_rate_limit_tier
    from mcp_server.usage_helpers import get_or_create_session, is_session_revoked

    connection, enabled_names = await sync_to_async(_enabled_tools_for_context)(context)
    session_id = _request_session_id.get()
    if await sync_to_async(is_session_revoked)(
        connection, session_id, transport="streamable_http"
    ):
        return _error_result("Session has been revoked", code="SESSION_REVOKED")
    started_at = time.time()
    try:
        tier = await sync_to_async(get_rate_limit_tier)(context.organization)
        await sync_to_async(check_rate_limit)(str(context.organization.id), tier)
        payload = run_search(_request_surface.get(), enabled_names, arguments)
        session = await sync_to_async(get_or_create_session)(
            connection, session_id=session_id, transport="streamable_http"
        )
    except RateLimitExceededError as exc:
        return _error_result(str(exc), code="RATE_LIMITED")
    except SessionRevokedError:
        return _error_result("Session has been revoked", code="SESSION_REVOKED")
    except SurfaceError as exc:
        return _error_result(str(exc), code="HTTP_400")
    await _record_mcp_operation_usage(
        session=session,
        tool_name=SEARCH_TOOL,
        tool_group=META_GROUP,
        params=arguments,
        started_at=started_at,
    )
    return CallToolResult(
        content=[
            TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
        ],
        structuredContent=payload,
        isError=False,
    )


# The executor validates with a cached validator on its Django worker thread.
@mcp.call_tool(validate_input=False)
async def call_generated_tool(name: str, arguments: dict):
    context = _current_context()
    if context is None:
        return _error_result("Not authenticated", code="UNAUTHENTICATED")

    if name in META_TOOLS:
        arguments = _without_client_argument(arguments, {})
    if name == SEARCH_TOOL:
        return await _search_catalog(context, arguments)
    runner = name if name in META_TOOLS else None
    if runner is not None:
        # From here on the call is the inner tool's: its scope, settings, plan,
        # rate limit and usage record, exactly as if the client had named it.
        name, arguments, refusal = _unwrap_run(runner, arguments)
        if refusal is not None:
            return refusal

    tool = registry.get(name)
    if tool is None:
        return await _tool_not_found(context, name)
    reads = bool(tool.annotations.get("readOnlyHint"))
    arguments = _without_client_argument(arguments, tool.input_schema)
    if _request_surface.get().read_only and not reads:
        return _error_result(
            f"{name} changes data, and this connection is read-only (read_only=true "
            "in the MCP URL).",
            code="READ_ONLY",
        )
    if runner is not None and reads != (runner == RUN_READ_TOOL):
        right = RUN_READ_TOOL if reads else RUN_WRITE_TOOL
        return _error_result(
            f"{name} {'only reads' if reads else 'changes data'}: run it with {right}.",
            code="WRONG_RUNNER",
            data={"run_with": right},
        )
    # Refuse out-of-scope tools before any bookkeeping, rate limiting or dispatch.
    if not _tool_in_token_scope(context, tool):
        message = f"Tool is outside the token's granted scopes: {name}"
        if _needs_new_sign_in(context, tool):
            message += (
                ". This sign-in is older than the tool. Sign in to the MCP server "
                "again to approve it."
            )
        return _error_result(
            message,
            code="FORBIDDEN",
            data={"required_scope": tool.group},
        )

    from mcp_server.exceptions import RateLimitExceededError, SessionRevokedError
    from mcp_server.rate_limiter import check_rate_limit, get_rate_limit_tier
    from mcp_server.usage_helpers import (
        get_or_create_session,
        is_session_revoked,
        record_usage,
        update_session_counters,
    )

    connection, enabled_names = await sync_to_async(_enabled_tools_for_context)(context)
    if name not in enabled_names:
        return _error_result(
            f"Tool is disabled: {name}. Its group ({tool.group}) or the tool is off "
            "for this connection, or this server or its plan does not include it. A "
            "person can switch the group on in Settings > MCP Server.",
            code="FORBIDDEN",
            data={"group": tool.group},
        )

    request_session_id = _request_session_id.get()
    if await sync_to_async(is_session_revoked)(
        connection,
        request_session_id,
        transport="streamable_http",
    ):
        return _error_result("Session has been revoked", code="SESSION_REVOKED")

    try:
        tier = await sync_to_async(get_rate_limit_tier)(context.organization)
        await sync_to_async(check_rate_limit)(str(context.organization.id), tier)
    except RateLimitExceededError as exc:
        try:
            throttled_session = await sync_to_async(get_or_create_session)(
                connection, transport="streamable_http"
            )
            await sync_to_async(record_usage)(
                session=throttled_session,
                tool_name=name,
                tool_group=tool.group,
                params=arguments,
                status="rate_limited",
                error_msg=str(exc),
                latency_ms=0,
            )
        except Exception:
            logger.warning(
                "mcp_rate_limit_usage_record_failed", tool=name, exc_info=True
            )
        return _error_result(str(exc), code="RATE_LIMITED")

    try:
        session = await sync_to_async(get_or_create_session)(
            connection,
            session_id=request_session_id,
            transport="streamable_http",
        )
    except SessionRevokedError:
        return _error_result("Session has been revoked", code="SESSION_REVOKED")
    started_at = time.time()
    try:
        data = await executor.execute(tool, arguments, context)
        payload = _json_safe(data if isinstance(data, dict) else {"result": data})
        is_error = False
        error_message = ""
        error_code = ""
        result = CallToolResult(
            content=[
                TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
            ],
            structuredContent=payload,
            isError=False,
        )
    except APIExecutionError as exc:
        is_error = True
        # Stored text matches the stdio path: 5xx detail stays out of the record.
        error_message = exc.public_message
        error_code = first_error_code(exc.data, "")
        if exc.status_code >= 500:
            # The tool and status only: the detail can quote the arguments.
            logger.warning(
                "mcp_generated_tool_server_error", tool=name, status=exc.status_code
            )
        result = _error_result(str(exc), code=f"HTTP_{exc.status_code}", data=exc.data)
    except Exception:
        logger.exception("mcp_generated_tool_failed", tool=name)
        is_error = True
        error_message = "Tool execution failed"
        error_code = ""
        # The text of an unexpected failure can quote queries or records.
        result = _error_result(
            "The tool failed on our side. Retrying once is safe for reads; before "
            "repeating a write, check whether it applied.",
            code="INTERNAL_ERROR",
        )

    latency_ms = int((time.time() - started_at) * 1000)
    # Bookkeeping must never turn a finished tool call into an error, and
    # each piece is guarded separately (as in views/transport.py) so a
    # usage-recording failure does not also drop the session counters.
    try:
        await sync_to_async(record_usage)(
            session=session,
            tool_name=name,
            tool_group=tool.group,
            params=arguments,
            status="error" if is_error else "success",
            error_msg=error_message,
            latency_ms=latency_ms,
            error_code=error_code,
        )
    except Exception:
        logger.exception("usage_recording_failed", tool=name)
    try:
        await sync_to_async(update_session_counters)(session, is_error)
    except Exception:
        logger.exception("mcp_session_counter_update_failed", tool=name)
    return result


async def _authorize_group_session(
    required_group: str,
    *,
    operation_name: str,
    usage_tool_name: str,
    usage_params: dict,
):
    """Validate auth, OAuth scopes, connection config, revoked session, and rate limits."""
    from mcp_server.exceptions import RateLimitExceededError, SessionRevokedError
    from mcp_server.rate_limiter import check_rate_limit, get_rate_limit_tier
    from mcp_server.resources_and_prompts import allowed_groups_for_context
    from mcp_server.usage_helpers import (
        get_or_create_session,
        is_session_revoked,
        record_usage,
    )

    context = _current_context()
    if context is None:
        raise McpError(ErrorData(code=INVALID_REQUEST, message="Not authenticated"))

    if context.oauth_scopes is not None and required_group not in context.oauth_scopes:
        raise McpError(
            ErrorData(
                code=INVALID_REQUEST,
                message=f"{operation_name} is outside the token's granted scopes.",
                data={"code": "FORBIDDEN", "required_scope": required_group},
            )
        )

    connection, allowed_groups = await sync_to_async(allowed_groups_for_context)(
        context
    )
    if required_group not in allowed_groups:
        raise McpError(
            ErrorData(
                code=INVALID_REQUEST,
                message=f"Group '{required_group}' is disabled for this MCP connection.",
                data={"code": "FORBIDDEN", "required_scope": required_group},
            )
        )

    request_session_id = _request_session_id.get()
    if await sync_to_async(is_session_revoked)(
        connection,
        request_session_id,
        transport="streamable_http",
    ):
        raise McpError(
            ErrorData(
                code=INVALID_REQUEST,
                message="Session has been revoked",
                data={"code": "SESSION_REVOKED"},
            )
        )

    try:
        tier = await sync_to_async(get_rate_limit_tier)(context.organization)
        await sync_to_async(check_rate_limit)(str(context.organization.id), tier)
    except RateLimitExceededError as exc:
        try:
            throttled_session = await sync_to_async(get_or_create_session)(
                connection, transport="streamable_http"
            )
            await sync_to_async(record_usage)(
                session=throttled_session,
                tool_name=usage_tool_name,
                tool_group=required_group,
                params=usage_params,
                status="rate_limited",
                error_msg=str(exc),
                latency_ms=0,
            )
        except Exception:
            logger.warning(
                "mcp_rate_limit_usage_record_failed",
                tool=usage_tool_name,
                exc_info=True,
            )
        raise McpError(
            ErrorData(
                code=INTERNAL_ERROR,
                message=str(exc),
                data={"code": "RATE_LIMITED"},
            )
        ) from exc

    try:
        session = await sync_to_async(get_or_create_session)(
            connection,
            session_id=request_session_id,
            transport="streamable_http",
        )
    except SessionRevokedError as exc:
        raise McpError(
            ErrorData(
                code=INVALID_REQUEST,
                message="Session has been revoked",
                data={"code": "SESSION_REVOKED"},
            )
        ) from exc

    return context, session


async def _record_mcp_operation_usage(
    *,
    session,
    tool_name: str,
    tool_group: str,
    params: dict,
    started_at: float,
    error_message: str = "",
) -> None:
    from mcp_server.usage_helpers import record_usage, update_session_counters

    latency_ms = int((time.time() - started_at) * 1000)
    is_error = bool(error_message)
    try:
        await sync_to_async(record_usage)(
            session=session,
            tool_name=tool_name,
            tool_group=tool_group,
            params=params,
            status="error" if is_error else "success",
            error_msg=error_message,
            latency_ms=latency_ms,
        )
        await sync_to_async(update_session_counters)(session, is_error)
    except Exception:
        logger.exception("usage_recording_failed", tool=tool_name)


@mcp.list_resources()
async def list_mcp_resources():
    from mcp_server.resources_and_prompts import build_resource_list

    context = _current_context()
    if context is None:
        return []
    return await sync_to_async(build_resource_list)(context)


@mcp.list_resource_templates()
async def list_mcp_resource_templates():
    from mcp_server.resources_and_prompts import build_resource_templates

    context = _current_context()
    if context is None:
        return []
    return await sync_to_async(build_resource_templates)(context)


@mcp.read_resource()
async def read_mcp_resource(uri):
    from mcp_server.resources_and_prompts import (
        load_resource_contents,
        parse_resource_uri,
    )

    uri_text = str(uri)
    required_group, target = parse_resource_uri(uri_text)
    usage_params = {"uri": uri_text}
    context, session = await _authorize_group_session(
        required_group,
        operation_name=f"Resource '{uri_text}'",
        usage_tool_name="mcp.read_resource",
        usage_params=usage_params,
    )
    started_at = time.time()
    error_message = ""
    try:
        return await sync_to_async(load_resource_contents)(context, target)
    except McpError as exc:
        error_message = exc.error.message
        raise
    except Exception as exc:
        logger.exception("mcp_read_resource_failed", uri=uri_text)
        error_message = str(exc)
        raise McpError(ErrorData(code=INTERNAL_ERROR, message=str(exc))) from exc
    finally:
        await _record_mcp_operation_usage(
            session=session,
            tool_name="mcp.read_resource",
            tool_group=required_group,
            params=usage_params,
            started_at=started_at,
            error_message=error_message,
        )


@mcp.list_prompts()
async def list_mcp_prompts():
    from mcp_server.resources_and_prompts import build_prompt_list

    context = _current_context()
    if context is None:
        return []
    return await sync_to_async(build_prompt_list)(context)


@mcp.get_prompt()
async def get_mcp_prompt(name: str, arguments: dict[str, str] | None = None):
    from mcp_server.resources_and_prompts import render_prompt_result

    usage_params = {
        "name": str(name),
        "argument_keys": sorted(arguments.keys())
        if isinstance(arguments, dict)
        else [],
    }
    context, session = await _authorize_group_session(
        "prompts",
        operation_name=f"Prompt '{name}'",
        usage_tool_name="mcp.get_prompt",
        usage_params=usage_params,
    )
    started_at = time.time()
    error_message = ""
    try:
        return await sync_to_async(render_prompt_result)(context, name, arguments)
    except McpError as exc:
        error_message = exc.error.message
        raise
    except Exception as exc:
        logger.exception("mcp_get_prompt_failed", prompt=name)
        error_message = str(exc)
        raise McpError(ErrorData(code=INTERNAL_ERROR, message=str(exc))) from exc
    finally:
        await _record_mcp_operation_usage(
            session=session,
            tool_name="mcp.get_prompt",
            tool_group="prompts",
            params=usage_params,
            started_at=started_at,
            error_message=error_message,
        )


_streamable_app = None
_session_manager = None
_oauth_app: ASGIApp | None = None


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


def _protected_resource_metadata_url(public_url: str) -> str:
    """Build the protected-resource metadata URL advertised in 401 challenges.

    Mounted under ``public_url`` so path-split reverse proxies (for example
    ``/api/*`` stripped to ``/*``) forward metadata lookups to the backend's
    ``/.well-known/oauth-protected-resource/mcp`` route.
    """
    return f"{public_url.rstrip('/')}/.well-known/oauth-protected-resource/mcp"


def _mounted_well_known_routes(
    base_url: str | None,
    auth_routes: list[Route],
    resource_routes: list[Route],
) -> list[Route]:
    """Expose path-stripped and RFC 8414 well-known aliases for prefixed URLs."""
    base_path = urlsplit(base_url or "").path.rstrip("/")
    if not base_path:
        return []
    existing = {route.path for route in auth_routes + resource_routes}
    extra: list[Route] = []
    stripped_resource_path = "/.well-known/oauth-protected-resource/mcp"
    if resource_routes and stripped_resource_path not in existing:
        extra.append(
            Route(
                stripped_resource_path,
                endpoint=resource_routes[0].endpoint,
                methods=["GET", "OPTIONS"],
            )
        )
    prefixed_auth_path = f"/.well-known/oauth-authorization-server{base_path}"
    if prefixed_auth_path not in existing:
        for route in auth_routes:
            if route.path == "/.well-known/oauth-authorization-server":
                extra.append(
                    Route(
                        prefixed_auth_path,
                        endpoint=route.endpoint,
                        methods=["GET", "OPTIONS"],
                    )
                )
                break
    return extra


def get_mcp_oauth_app():
    """Get cached Starlette app with MCP OAuth routes.

    Creates auth routes (metadata, register, authorize, token, revoke) and
    protected resource metadata routes using the MCP SDK's built-in handlers,
    backed by our FutureAGIOAuthProvider.
    """
    global _oauth_app
    if _oauth_app is None:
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

        base_url = absolute_mcp_public_url()
        issuer_url: AnyHttpUrl | None = None
        if base_url is not None:
            try:
                issuer_url = AnyHttpUrl(base_url)
            except ValueError:
                issuer_url = None
        if issuer_url is None:
            logger.warning(
                "MCP OAuth sign-in is unavailable: the MCP public URL "
                "(MCP_SERVER_BASE_URL, else MCP_SERVER_HOST, else the API's "
                "public URL) is not an absolute http(s) address."
            )
            _oauth_app = JSONResponse(
                {
                    "error": "temporarily_unavailable",
                    "error_description": "MCP OAuth requires an absolute public URL.",
                },
                status_code=503,
            )
            return _oauth_app
        if issuer_url.scheme == "http" and issuer_url.host not in {
            "localhost",
            "127.0.0.1",
        }:
            logger.warning(
                "MCP OAuth sign-in is unavailable: the MCP public URL "
                "(MCP_SERVER_BASE_URL, else MCP_SERVER_HOST, else the API's "
                "public URL) must use HTTPS unless its host is localhost or "
                "127.0.0.1."
            )
            _oauth_app = JSONResponse(
                {
                    "error": "temporarily_unavailable",
                    "error_description": "MCP OAuth requires HTTPS or localhost.",
                },
                status_code=503,
            )
            return _oauth_app

        from mcp_server.oauth_routes import (
            authorization_server_metadata_route,
            registration_route,
            revocation_route,
        )

        provider = FutureAGIOAuthProvider()
        client_registration_options = ClientRegistrationOptions(
            enabled=True,
            valid_scopes=list(TOOL_GROUPS.keys()),
            default_scopes=list(TOOL_GROUPS.keys()),
        )

        auth_routes = create_auth_routes(
            provider=provider,
            issuer_url=issuer_url,
            client_registration_options=client_registration_options,
            revocation_options=RevocationOptions(enabled=True),
        )
        auth_routes = [
            registration_route(provider, client_registration_options)
            if route.path == "/register"
            else revocation_route(provider)
            if route.path == "/revoke"
            else authorization_server_metadata_route(route)
            if route.path == "/.well-known/oauth-authorization-server"
            else route
            for route in auth_routes
        ]

        resource_routes = create_protected_resource_routes(
            resource_url=AnyHttpUrl(f"{base_url}/mcp"),
            authorization_servers=[issuer_url],
            scopes_supported=list(TOOL_GROUPS.keys()),
        )

        from mcp_server.oauth_registration_limit import RegistrationLimit

        extra_routes = _mounted_well_known_routes(
            base_url, auth_routes, resource_routes
        )
        app = Starlette(routes=auth_routes + resource_routes + extra_routes)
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
            security_settings=_transport_security_settings(),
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


# The only request headers authentication reads. No other header is decoded,
# so bytes in an unrelated header cannot fail the request.
_AUTH_HEADER_NAMES = (
    b"authorization",
    b"x-api-key",
    b"x-secret-key",
    b"x-workspace-id",
    b"mcp-session-id",
)


def _read_auth_headers(scope) -> dict[str, str] | None:
    """The headers authentication reads, or None if one is not valid UTF-8.

    A value that does not decode is refused as sent, never re-encoded or read
    another way, so it cannot come to match a different key or token.
    """
    raw: dict[bytes, bytes] = {}
    for name, value in scope.get("headers", []):
        if name in _AUTH_HEADER_NAMES:
            # A repeated header keeps its last value.
            raw[name] = value
    try:
        return {name.decode(): value.decode() for name, value in raw.items()}
    except UnicodeDecodeError:
        return None


async def _mcp_streamable_with_auth(scope, receive, send):
    """ASGI middleware that authenticates every request before delegating to MCP.

    Unlike SSE (which authenticated once on connect), Streamable HTTP is stateless
    so every POST /mcp request must carry credentials.

    Supports: Bearer token (OAuth) or X-Api-Key + X-Secret-Key headers.
    """
    from rest_framework.exceptions import PermissionDenied
    from starlette.responses import Response as StarletteResponse

    from accounts.api_key_policy import APIKeyRetired
    from accounts.key_scopes import REFUSED_CODE

    method = scope.get("method", "GET")

    # Build WWW-Authenticate header for 401 responses (RFC 9728). Without an
    # absolute public URL there is no resource metadata to point clients at.
    www_auth = "Bearer"
    public_url = absolute_mcp_public_url()
    if public_url:
        resource_metadata = _protected_resource_metadata_url(public_url)
        www_auth = f'Bearer resource_metadata="{resource_metadata}"'

    # A malformed auth header gets the wrong-key answer before any lookup, and
    # never falls through to another auth method.
    headers_str = _read_auth_headers(scope)
    if headers_str is None:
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

    # Authenticate every request (GET for session init, POST for tool calls, DELETE for cleanup)
    context = None

    async def refuse_waitlisted():
        response = StarletteResponse(
            content=json.dumps(
                {
                    "error": "access_denied",
                    "error_description": get_error_message("WAITLISTED"),
                    "code": ApiErrorCode.WAITLISTED.value,
                }
            ),
            status_code=403,
            headers={"Content-Type": "application/json"},
        )
        await response(scope, receive, send)

    # Try Bearer token first (OAuth)
    auth_header = headers_str.get("authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
        try:
            context = await sync_to_async(_authenticate_via_oauth)(token)
        except OrganizationWaitlisted:
            await refuse_waitlisted()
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
        except OrganizationWaitlisted:
            await refuse_waitlisted()
            return
        except WorkspaceDenied:
            response = StarletteResponse(
                content='{"error":"access_denied","error_description":"Access denied to this workspace"}',
                status_code=403,
                headers={"Content-Type": "application/json"},
            )
            await response(scope, receive, send)
            return
        except PermissionDenied as exc:
            logger.warning("mcp_auth_scope_refused", api_key_prefix=api_key[:8])
            response = StarletteResponse(
                content=json.dumps(
                    {
                        "error": "access_denied",
                        "error_description": str(exc.detail),
                        "code": str(getattr(exc.detail, "code", None) or REFUSED_CODE),
                    }
                ),
                status_code=403,
                headers={"Content-Type": "application/json"},
            )
            await response(scope, receive, send)
            return
        except APIKeyRetired as exc:
            logger.warning("mcp_auth_key_retired", api_key_prefix=api_key[:8])
            response = StarletteResponse(
                content=json.dumps(
                    {
                        "error": "invalid_token",
                        "error_description": str(exc.detail),
                        "code": exc.default_code,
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

    try:
        surface = surface_from_request(
            scope.get("query_string", b""), scope.get("headers", [])
        )
    except (SurfaceError, ValueError) as exc:
        response = StarletteResponse(
            content=json.dumps(
                {"error": "invalid_request", "error_description": str(exc)}
            ),
            status_code=400,
            headers={"Content-Type": "application/json"},
        )
        await response(scope, receive, send)
        return
    _request_surface.set(surface)
    _request_session_id.set(headers_str.get("mcp-session-id") or None)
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
