"""Session-authenticated, tenant-scoped console approval bridge."""

from django.db import DatabaseError, transaction
from drf_yasg.utils import swagger_auto_schema
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.permissions import require_gateway_admin
from agentcc.serializers.mcp_approvals import (
    MCPApprovalDecisionSerializer,
    MCPApprovalListResultSerializer,
    MCPApprovalMessageSerializer,
    MCPApprovalNotFoundSerializer,
    MCPApprovalResultSerializer,
    MCPApprovalSerializer,
)
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.mcp_approval_audit import project_approval, reconcile_organization
from agentcc.services.mcp_approval_client import (
    MCPApprovalClient,
    MCPApprovalRefused,
    MCPApprovalsDisabled,
    MCPApprovalsUnavailable,
)
from agentcc.services.mcp_approval_summary import (
    NOT_SHOWN,
    STALE,
    TOO_LARGE,
    approve_refusal,
    summarize,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ManagementAPIErrorResponseSerializer

# Why approvals are unavailable, word for word as the console's Approvals tab
# shows it (ApprovalsTab.jsx keeps the same copy; change both together). Each
# says what any reader can use, then what the person who runs the deployment
# does. AGENTCC_REDIS_DB is left out on purpose: on a Standalone container the
# same variable reaches this server too.
APPROVALS_UNAVAILABLE_MESSAGES = {
    MCPApprovalsDisabled: "Approvals aren't available here: MCP is off on this deployment's gateway, or the gateway is older than approvals. If you run this deployment, turn MCP on in the gateway's configuration file (mcp.enabled: true, with its state keys), update the gateway if it is older, and restart it. Approval state could not be refreshed. Decisions are disabled until Refresh succeeds.",
    MCPApprovalsUnavailable: "Approvals need Redis, and this deployment's gateway has no working Redis connection. If you run this deployment, give the gateway process its Redis connection (AGENTCC_REDIS_ADDRESS, and AGENTCC_REDIS_PASSWORD if your Redis needs one), then restart the gateway. Approval state could not be refreshed. Decisions are disabled until Refresh succeeds.",
}

# The gateway's own refusals of an approve, said as the console says its own.
GATEWAY_APPROVE_REFUSALS = {
    "approval_args_stale": STALE,
    "approval_args_too_large": TOO_LARGE,
    "approval_args_not_shown": NOT_SHOWN,
}


def with_summaries(organization, rows):
    """Add each approval's readable summary; without one the console says the
    arguments are not shown, so a lookup failure never hides the approval."""
    try:
        with transaction.atomic():
            return summarize(organization, rows)
    except (DatabaseError, ValueError, TypeError):
        return list(rows)


class ApprovalView(APIView):
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # The inherited authentication layer can choose an org's first user
        # for a legacy system key. Console approval routes must never inherit
        # that attribution; require the person-authenticated bearer path.
        if getattr(request, "org_api_key", None) is not None:
            raise PermissionDenied("Sign in to the console to manage approvals.")
        organization = getattr(request, "organization", None)
        level = (
            request.user.get_membership_level(organization) if organization else None
        )
        if level is None or level < 1:
            raise PermissionDenied("Organization membership is required.")

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def unavailable(exc):
        # Say why first, so the router's 404 never reads as a missing approval.
        for kind, message in APPROVALS_UNAVAILABLE_MESSAGES.items():
            if isinstance(exc, kind):
                return Response(
                    {
                        "type": "error",
                        "code": "approvals_unavailable",
                        "detail": message,
                        "message": message,
                    },
                    status=exc.status_code,
                )
        if isinstance(exc, MCPApprovalRefused):
            msg = GATEWAY_APPROVE_REFUSALS.get(exc.reason, NOT_SHOWN)
            return Response(
                {
                    "type": "error",
                    "code": "approval_refused",
                    "detail": msg,
                    "message": msg,
                },
                status=409,
            )
        code = exc.status_code if isinstance(exc, GatewayClientError) else None
        if code == 404:
            msg = "Approval not found."
            return Response(
                {"type": "error", "code": "not_found", "detail": msg, "message": msg},
                status=404,
            )
        if code == 409:
            msg = "This approval is no longer pending. Refresh the list."
            return Response(
                {
                    "type": "error",
                    "code": "approval_conflict",
                    "detail": msg,
                    "message": msg,
                },
                status=409,
            )
        msg = (
            "Approval state could not be confirmed. Refresh before retrying a decision."
        )
        return Response(
            {
                "type": "error",
                "code": "approvals_unavailable",
                "detail": msg,
                "message": msg,
            },
            status=503,
        )


class MCPApprovalListView(ApprovalView):
    @swagger_auto_schema(
        operation_id="agentcc_mcp_approvals_list",
        tags=["agentcc"],
        responses={
            200: MCPApprovalListResultSerializer(),
            400: MCPApprovalMessageSerializer,
            404: MCPApprovalMessageSerializer,
            409: MCPApprovalMessageSerializer,
            503: MCPApprovalMessageSerializer,
        },
    )
    def get(self, request):
        status = request.query_params.get("status", "")
        if status not in {"", "pending", "approved", "denied", "used", "expired"}:
            return Response(
                {
                    "type": "error",
                    "code": "invalid_approval_status",
                    "detail": "Invalid approval status.",
                    "message": "Invalid approval status.",
                },
                status=400,
            )
        try:
            rows = reconcile_organization(request.organization, MCPApprovalClient())
        except (GatewayClientError, ValueError, DatabaseError) as exc:
            return self.unavailable(exc)
        rows = [row for row in rows if not status or row["status"] == status]
        rows.sort(
            key=lambda row: (row["requested_at"], row["approval_id"]), reverse=True
        )
        rows = with_summaries(request.organization, rows)
        return Response({"result": MCPApprovalSerializer(rows, many=True).data})


class MCPApprovalDetailView(ApprovalView):
    @swagger_auto_schema(
        operation_id="agentcc_mcp_approvals_read",
        tags=["agentcc"],
        responses={
            200: MCPApprovalResultSerializer(),
            404: MCPApprovalNotFoundSerializer,
            409: MCPApprovalMessageSerializer,
            503: MCPApprovalMessageSerializer,
        },
    )
    def get(self, request, approval_id):
        if len(approval_id) > 4096:
            raise NotFound()
        try:
            row = MCPApprovalClient().get(request.organization, approval_id)
            if not isinstance(row, dict) or row.get("approval_id") != approval_id:
                raise ValueError("Invalid approval response")
            row = project_approval(request.organization, row)
        except (GatewayClientError, ValueError, DatabaseError) as exc:
            return self.unavailable(exc)
        row = with_summaries(request.organization, [row])[0]
        return Response({"result": MCPApprovalSerializer(row).data})


class MCPApprovalDecisionView(ApprovalView):
    @validated_request(
        MCPApprovalDecisionSerializer,
        strict_request_validation=False,
        operation_id="agentcc_mcp_approvals_decision_create",
        tags=["agentcc"],
        responses={
            200: MCPApprovalResultSerializer(),
            400: ManagementAPIErrorResponseSerializer,
            404: MCPApprovalNotFoundSerializer,
            409: MCPApprovalMessageSerializer,
            503: MCPApprovalMessageSerializer,
        },
    )
    def post(self, request, approval_id):
        require_gateway_admin(request)
        if len(approval_id) > 4096:
            raise NotFound()
        serializer = MCPApprovalDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if serializer.validated_data["decision"] == "approve":
            try:
                refusal = approve_refusal(
                    request.organization,
                    approval_id,
                    serializer.validated_data["args_hash"],
                )
            except DatabaseError as exc:
                return self.unavailable(exc)
            if refusal:
                return Response(
                    {
                        "type": "error",
                        "code": "approval_refused",
                        "detail": refusal,
                        "message": refusal,
                    },
                    status=409,
                )
        try:
            row = MCPApprovalClient().decide(
                request.organization,
                approval_id,
                serializer.validated_data["decision"],
                request.user,
                serializer.validated_data["note"],
                args_hash=serializer.validated_data.get("args_hash"),
            )
            if not isinstance(row, dict) or row.get("approval_id") != approval_id:
                raise ValueError("Invalid approval response")
            # Never replace a missing/mismatched server actor with the caller.
            if row.get("decided_by") != str(request.user.pk) or not row.get(
                "decided_at"
            ):
                raise ValueError("Invalid approval decision metadata")
            row = project_approval(request.organization, row)
        except (GatewayClientError, ValueError, DatabaseError) as exc:
            # Redis may have committed despite an audit/transport failure. A
            # second POST is not automatically retried; reconcile on refresh.
            return self.unavailable(exc)
        row = with_summaries(request.organization, [row])[0]
        return Response({"result": MCPApprovalSerializer(row).data})
