"""OAuth 2.0 approval endpoints for the MCP SDK OAuth flow.

These DRF views are used by the frontend consent page when a user needs
to approve an MCP OAuth authorization request (production mode).
"""

import secrets
import time
from typing import Any

import structlog
from django.conf import settings
from django.core.cache import cache
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RequiresIndependentAuth, RequiresUserSignIn
from accounts.waitlist.gate import Waitlisted, org_is_gated
from mcp_server.constants import TOOL_GROUPS
from mcp_server.models.connection import MCPConnection
from mcp_server.oauth_provider import (
    APPROVE_PREFIX,
    CODE_PREFIX,
    CODE_TTL,
    FutureAGIAuthorizationCode,
)
from mcp_server.oauth_revocation import (
    connection_api_key_is_usable,
    ensure_connection_generation,
    resolve_accessible_workspace,
)
from mcp_server.oauth_utils import is_allowed_redirect_uri
from mcp_server.serializers.contracts import (
    MCPErrorResponseSerializer,
    MCPOAuthApproveInfoResponseSerializer,
    MCPOAuthApproveRequestSerializer,
    MCPOAuthRedirectResponseSerializer,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope

logger = structlog.get_logger(__name__)


def _invalid_redirect_uri_response(data):
    logger.warning(
        "mcp_oauth_redirect_uri_not_allowed", client_id=data.get("client_id")
    )
    return Response(
        build_error_envelope("Invalid redirect_uri", status_code=400),
        status=400,
    )


def _consume_approval_request(
    request_id: str,
    *,
    user_id: str,
) -> dict[str, Any] | None:
    """Consume a pending approval request atomically via ``cache.delete``.

    ``cache.delete`` performs an atomic delete in both Redis and LocMemCache
    and returns a truthy result only to the single caller that removed the key,
    so at most one overlapping approval or denial can act on a request.
    """
    approve_key = f"{APPROVE_PREFIX}{request_id}"
    data = cache.get(approve_key)
    if not isinstance(data, dict):
        return None
    if not cache.delete(approve_key):
        logger.warning(
            "oauth_approval_already_consumed",
            user_id=user_id,
            client_id=data.get("client_id"),
        )
        return None
    return data


class MCPOAuthApproveInfoView(APIView):
    """GET /mcp/oauth/approve-info/ - Get approval request details.

    Called by the frontend consent page to display what the client is requesting.
    Public endpoint - no auth required (just shows what's being requested).
    """

    permission_classes = [AllowAny]

    @swagger_auto_schema(
        responses={
            200: MCPOAuthApproveInfoResponseSerializer,
            400: MCPErrorResponseSerializer,
            404: MCPErrorResponseSerializer,
        },
    )
    def get(self, request):
        request_id = request.query_params.get("request_id")
        if not request_id:
            return Response(
                build_error_envelope("Missing request_id", status_code=400),
                status=400,
            )

        data = cache.get(f"{APPROVE_PREFIX}{request_id}")
        if data is None:
            return Response(
                build_error_envelope(
                    "Approval request not found or expired",
                    status_code=404,
                ),
                status=404,
            )

        # Requests stored before redirect URIs were checked at registration
        # and authorization are refused here.
        if not is_allowed_redirect_uri(data.get("redirect_uri")):
            return _invalid_redirect_uri_response(data)

        # Build available tool groups with checked status
        requested_scopes = data.get("scopes", [])
        available_groups = []
        for slug, meta in TOOL_GROUPS.items():
            available_groups.append(
                {
                    "slug": slug,
                    "name": meta["name"],
                    "description": meta["description"],
                    "checked": slug in requested_scopes if requested_scopes else True,
                }
            )

        return Response(
            {
                "status": True,
                "result": {
                    "client_name": data.get(
                        "client_name", data.get("client_id", "Unknown")
                    ),
                    "client_id": data.get("client_id"),
                    "scopes": requested_scopes,
                    "redirect_uri": data.get("redirect_uri"),
                    "available_groups": available_groups,
                },
            }
        )


class MCPOAuthApproveView(APIView):
    """POST /mcp/oauth/approve/ - Process user approval decision.

    Called by the frontend consent page when the user approves or denies.
    Requires JWT auth (authenticated user).
    """

    permission_classes = [
        IsAuthenticated,
        RequiresIndependentAuth,
        RequiresUserSignIn,
    ]

    @validated_request(
        request_serializer=MCPOAuthApproveRequestSerializer,
        responses={
            200: MCPOAuthRedirectResponseSerializer,
            400: MCPErrorResponseSerializer,
            403: MCPErrorResponseSerializer,
            404: MCPErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        user = request.user
        organization = getattr(request, "organization", None) or getattr(
            settings, "ORGANIZATION", None
        )
        workspace = getattr(request, "workspace", None) or getattr(
            settings, "CURRENT_WORKSPACE", None
        )

        request_id = request.validated_data["request_id"]
        approved = request.validated_data.get("approved", False)
        selected_groups = request.validated_data.get("selected_groups", [])

        if not organization:
            return Response(
                build_error_envelope("No organization context", status_code=403),
                status=403,
            )
        # Defence in depth (auth already refuses); before the approval is consumed.
        if org_is_gated(organization):
            return Response(
                build_error_envelope(
                    Waitlisted.default_detail,
                    status_code=403,
                    code=Waitlisted.default_code,
                ),
                status=403,
            )

        data = _consume_approval_request(request_id, user_id=str(user.id))
        if data is None:
            return Response(
                build_error_envelope(
                    "Approval request not found or expired",
                    status_code=404,
                ),
                status=404,
            )

        redirect_uri = data.get("redirect_uri", "")
        state = data.get("state")

        # Checked again here, whatever was stored, so the consent page is
        # never handed a redirect it must not follow.
        if not is_allowed_redirect_uri(redirect_uri):
            return _invalid_redirect_uri_response(data)

        if not approved:
            # Denied
            from mcp.server.auth.provider import construct_redirect_uri

            redirect_url = construct_redirect_uri(
                redirect_uri,
                error="access_denied",
                error_description="User denied the authorization request",
                state=state,
            )
            return Response(
                {
                    "status": True,
                    "result": {"redirect_url": redirect_url},
                }
            )

        # Approved - resolve accessible workspace and generate authorization code
        resolved_workspace, workspace_ok = resolve_accessible_workspace(
            user,
            organization,
            workspace.id if workspace else None,
        )
        if not workspace_ok or resolved_workspace is None:
            return Response(
                build_error_envelope(
                    "Access denied to this workspace",
                    status_code=403,
                ),
                status=403,
            )

        existing_connection = MCPConnection.no_workspace_objects.filter(
            user=user,
            workspace=resolved_workspace,
            deleted=False,
        ).first()
        if existing_connection is not None and (
            existing_connection.organization_id != organization.id
            or not existing_connection.is_active
            or not connection_api_key_is_usable(existing_connection)
        ):
            return Response(
                build_error_envelope(
                    "MCP connection is disabled or unavailable",
                    status_code=403,
                ),
                status=403,
            )

        code_value = secrets.token_urlsafe(32)
        scopes = selected_groups if selected_groups else data.get("scopes", [])

        from pydantic import AnyUrl

        connection_id = (
            str(existing_connection.id) if existing_connection is not None else None
        )
        connection_generation = (
            ensure_connection_generation(
                existing_connection.id, connection=existing_connection
            )
            if existing_connection is not None
            else None
        )
        api_key_id = (
            str(existing_connection.api_key_id)
            if existing_connection is not None
            and existing_connection.api_key_id is not None
            else None
        )

        auth_code = FutureAGIAuthorizationCode(
            code=code_value,
            scopes=scopes,
            expires_at=time.time() + CODE_TTL,
            client_id=data.get("client_id", ""),
            code_challenge=data.get("code_challenge", ""),
            redirect_uri=AnyUrl(redirect_uri),
            redirect_uri_provided_explicitly=data.get(
                "redirect_uri_provided_explicitly", True
            ),
            resource=data.get("resource"),
            user_id=str(user.id),
            organization_id=str(organization.id),
            workspace_id=str(resolved_workspace.id),
            session_hash=user.get_session_auth_hash(),
            connection_id=connection_id,
            connection_generation=connection_generation,
            api_key_id=api_key_id,
            issued_at=time.time(),
        )

        cache.set(
            f"{CODE_PREFIX}{code_value}",
            auth_code.model_dump(mode="json"),
            CODE_TTL,
        )

        from mcp.server.auth.provider import construct_redirect_uri

        redirect_url = construct_redirect_uri(
            redirect_uri,
            code=code_value,
            state=state,
        )

        logger.info(
            "oauth_user_approved",
            user_id=str(user.id),
            client_id=data.get("client_id"),
            scopes=scopes,
        )

        return Response(
            {
                "status": True,
                "result": {"redirect_url": redirect_url},
            }
        )
