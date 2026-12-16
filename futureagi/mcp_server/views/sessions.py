"""Dashboard API endpoints for MCP sessions."""

from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession, RefusesWorkspaceBoundKey
from mcp_server.models.session import MCPSession
from mcp_server.serializers.contracts import (
    MCPErrorResponseSerializer,
    MCPSessionListResponseSerializer,
    MCPSessionRevokeResponseSerializer,
)
from mcp_server.serializers.session import MCPSessionSerializer
from mcp_server.session_manager import active_session_filter
from tfc.permissions.rbac import IsOrganizationAdmin
from tfc.utils.api_errors import build_error_envelope


class MCPSessionListView(APIView):
    """List active and recent MCP sessions."""

    # Sessions are listed across the whole organization, so only organization
    # Owners and Admins may read them, matching the dashboard page.
    permission_classes = [
        IsAuthenticated,
        IsOrganizationAdmin,
        RefusesWorkspaceBoundKey,
        RefusesSupportSession,
    ]

    @swagger_auto_schema(
        responses={
            200: MCPSessionListResponseSerializer,
            403: MCPErrorResponseSerializer,
        },
    )
    def get(self, request):
        user = request.user
        organization = getattr(request, "organization", None) or getattr(
            user, "organization", None
        )

        if not organization:
            return Response(
                build_error_envelope("No organization context", status_code=403),
                status=403,
            )

        status_filter = request.query_params.get("status")
        qs = MCPSession.objects.filter(
            organization=organization,
        )

        if status_filter == "active":
            qs = qs.filter(active_session_filter(timezone.now()))
        elif status_filter:
            qs = qs.filter(status=status_filter)

        qs = qs.order_by("-started_at")[:50]

        serializer = MCPSessionSerializer(qs, many=True)
        return Response({"status": True, "result": serializer.data})


class MCPSessionDetailView(APIView):
    """Revoke a specific MCP session."""

    # Any session in the organization can be revoked here, so only organization
    # Owners and Admins may call it.
    permission_classes = [
        IsAuthenticated,
        IsOrganizationAdmin,
        RefusesWorkspaceBoundKey,
        RefusesSupportSession,
    ]

    @swagger_auto_schema(
        responses={
            200: MCPSessionRevokeResponseSerializer,
            403: MCPErrorResponseSerializer,
            404: MCPErrorResponseSerializer,
            500: MCPErrorResponseSerializer,
        }
    )
    def delete(self, request, session_id):
        organization = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )

        if not organization:
            return Response(
                build_error_envelope("No organization context", status_code=403),
                status=403,
            )

        try:
            session = MCPSession.objects.get(
                id=session_id,
                organization=organization,
            )
        except MCPSession.DoesNotExist:
            return Response(
                build_error_envelope("Session not found", status_code=404),
                status=404,
            )

        # Revoking a session invalidates this session ID (and stops reuse of a
        # revoked Streamable HTTP session inside its reuse window), not the
        # underlying MCP connection or credentials. A stdio caller that omits
        # session_id can still start a new session under normal authorization.
        session.status = "revoked"
        session.ended_at = timezone.now()
        session.save(update_fields=["status", "ended_at"])

        return Response({"status": True, "result": {"message": "Session revoked"}})
