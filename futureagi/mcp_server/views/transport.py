"""Internal API endpoints for MCP tool calls (used by stdio proxy and direct API)."""

import json
import time

import structlog
from django.db import transaction
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.exceptions import RateLimitExceededError
from mcp_server.generated_registry import registry
from mcp_server.rate_limiter import check_rate_limit, get_rate_limit_tier
from mcp_server.serializers.contracts import (
    MCPErrorResponseSerializer,
    MCPToolCallRequestSerializer,
    MCPToolCallResponseSerializer,
    MCPToolListResponseSerializer,
)
from mcp_server.usage_helpers import (
    get_enabled_tools,
    get_or_create_connection,
    get_or_create_session,
    record_usage,
    update_session_counters,
)
from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope

logger = structlog.get_logger(__name__)

_OPEN_TEMPLATE_TOOL = "get_prompt_template"


def _opens_a_prompt_template(request) -> bool:
    """Whether this tool call opens a prompt template.

    Authentication then skips its blanket write check, so a Viewer can open a
    saved template; tenant checks still run, and the view refuses the first
    draft to a role that cannot write. Any other tool, or a body that cannot
    be read, keeps the write check.
    """
    try:
        data = request.data
    except Exception:  # noqa: BLE001 - an unreadable body keeps the write check
        return False
    return isinstance(data, dict) and data.get("tool_name") == _OPEN_TEMPLATE_TOOL


class MCPToolCallView(APIView):
    """Execute a tool call via internal API (used by stdio proxy)."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=MCPToolCallRequestSerializer,
        responses={
            200: MCPToolCallResponseSerializer,
            400: MCPErrorResponseSerializer,
            403: MCPErrorResponseSerializer,
            404: MCPErrorResponseSerializer,
            429: MCPErrorResponseSerializer,
            500: MCPErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        tool_name = request.validated_data["tool_name"]
        params = request.validated_data.get("params", {})
        session_id = request.validated_data.get("session_id")

        user = request.user
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)

        if not organization:
            return Response(
                build_error_envelope("No organization context", status_code=403),
                status=403,
            )
        if workspace is None or workspace.organization_id != organization.id:
            return Response(
                build_error_envelope("No workspace context", status_code=403),
                status=403,
            )

        # This tool skipped authentication's write check, which with no
        # workspace admits only an organization Admin or Owner; keep that rule.
        if workspace is None and tool_name == _OPEN_TEMPLATE_TOOL:
            org_level = user.get_membership_level(organization)
            if org_level is None or org_level < Level.ADMIN:
                return Response(
                    build_error_envelope(
                        "Ask an admin to add you to a workspace first.",
                        status_code=403,
                    ),
                    status=403,
                )

        # Get tool from registry
        tool = registry.get(tool_name)
        if not tool:
            return Response(
                build_error_envelope(f"Tool not found: {tool_name}", status_code=404),
                status=404,
            )

        connection = get_or_create_connection(user, organization, workspace)
        if tool_name not in get_enabled_tools(connection):
            return Response(
                build_error_envelope(
                    f"Tool is disabled: {tool_name}",
                    status_code=403,
                ),
                status=403,
            )

        from mcp_server.exceptions import SessionRevokedError
        from mcp_server.usage_helpers import is_session_revoked

        if session_id and is_session_revoked(connection, session_id):
            return Response(
                build_error_envelope(
                    "Session has been revoked",
                    status_code=403,
                    code="session_revoked",
                ),
                status=403,
            )

        # Rate limit check
        tier = get_rate_limit_tier(organization)
        try:
            check_rate_limit(str(organization.id), tier)
        except RateLimitExceededError as e:
            return Response(
                build_error_envelope(
                    str(e),
                    status_code=429,
                    extra={"retry_after": e.retry_after},
                ),
                status=429,
                headers={"Retry-After": str(e.retry_after)},
            )

        if tool.requires_api_key and getattr(request, "org_api_key", None) is None:
            return Response(
                build_error_envelope(
                    f"Tool requires API key authentication: {tool_name}",
                    status_code=403,
                ),
                status=403,
            )

        try:
            session = get_or_create_session(connection, session_id)
        except SessionRevokedError:
            return Response(
                build_error_envelope(
                    "Session has been revoked",
                    status_code=403,
                    code="session_revoked",
                ),
                status=403,
            )

        # Build context and execute through the existing Django API boundary.
        context = MCPRequestContext(
            user=user,
            organization=organization,
            workspace=workspace,
            api_key=getattr(request, "org_api_key", None),
        )

        start_time = time.monotonic()
        try:
            data = executor.execute_sync(tool, params, context)
        except APIExecutionError as exc:
            error_msg = exc.public_message
            response = Response(
                build_error_envelope(
                    error_msg,
                    status_code=exc.status_code,
                    extra={"details": exc.data} if exc.status_code < 500 else None,
                ),
                status=exc.status_code,
            )
        except Exception:
            logger.exception("mcp_tool_call_error", tool=tool_name)
            error_msg = "Tool execution failed"
            response = Response(
                build_error_envelope(error_msg, status_code=500), status=500
            )
        else:
            error_msg = ""
            response = Response(
                {
                    "status": True,
                    "result": {
                        "content": json.dumps(data, default=str),
                        "data": data,
                        "is_error": False,
                        "error_code": None,
                    },
                    "session_id": str(session.id),
                }
            )

        latency_ms = int((time.monotonic() - start_time) * 1000)
        is_error = response.status_code >= 400
        try:
            with transaction.atomic():
                update_session_counters(session, is_error=is_error)
        except Exception:
            logger.exception("mcp_session_counter_update_failed", tool=tool_name)
        try:
            with transaction.atomic():
                record_usage(
                    session=session,
                    tool_name=tool_name,
                    tool_group=tool.group,
                    params=params,
                    status="error" if is_error else "success",
                    error_msg=error_msg,
                    latency_ms=latency_ms,
                )
        except Exception:
            logger.exception("usage_recording_failed", tool=tool_name)
        return response

    # Only opening a prompt template skips the write check; see the helper.
    post._workspace_write_exempt_when = _opens_a_prompt_template


class MCPToolListView(APIView):
    """List available tools for the authenticated user."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: MCPToolListResponseSerializer,
            403: MCPErrorResponseSerializer,
        },
    )
    def get(self, request):
        user = request.user
        organization = getattr(request, "organization", None) or getattr(
            user, "organization", None
        )
        workspace = getattr(request, "workspace", None)

        if not organization:
            return Response(
                build_error_envelope("No organization context", status_code=403),
                status=403,
            )

        connection = get_or_create_connection(user, organization, workspace)
        enabled_tools = get_enabled_tools(connection)

        tools = []
        for tool in registry.list_all():
            if tool.name in enabled_tools:
                tools.append(tool.to_discovery_dict())

        return Response(
            {
                "status": True,
                "result": {
                    "tools": tools,
                    "total": len(tools),
                    "session_id": None,
                },
            }
        )
