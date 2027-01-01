"""Session-authenticated, tenant-scoped console approval bridge."""

from django.db import DatabaseError, transaction
from drf_yasg.utils import swagger_auto_schema
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.permissions import (
    GATEWAY_ADMIN_MESSAGE,
    RefusesSupportWritesMixin,
    is_gateway_admin,
)
from agentcc.serializers.mcp_approvals import (
    MCPApprovalDecisionSerializer,
    MCPApprovalListResultSerializer,
    MCPApprovalMessageSerializer,
    MCPApprovalNotFoundSerializer,
    MCPApprovalResultSerializer,
    MCPApprovalSerializer,
)
from agentcc.services.approval_store import approval_store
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

# The same answer of a gateway that was started without any Redis: it needs one
# of its own, and that one then holds more than approvals.
NO_STORE_UNAVAILABLE_MESSAGE = "Approvals need Redis, and this deployment's gateway has none. If you run this deployment, give the gateway a Redis of its own that saves to disk (AGENTCC_REDIS_ADDRESS and AGENTCC_REDIS_PASSWORD). The gateway then keeps uploaded files in it too. Files from before are not copied, so download the ones you still need first."

# The gateway's own refusals of an approve, said as the console says its own.
GATEWAY_APPROVE_REFUSALS = {
    "approval_args_stale": STALE,
    "approval_args_too_large": TOO_LARGE,
    "approval_args_not_shown": NOT_SHOWN,
}


def with_summaries(request, rows):
    """Add each approval's readable summary; without one the console says the
    arguments are not shown, so a lookup failure never hides the approval.

    A summary holds the call's arguments and result, so only an Owner or Admin
    gets them for other people's calls, as in the tool-call log
    (views/mcp_tool_calls.py). The same holds for args_hash: a plain SHA-256
    of the arguments confirms a guess of them. The gateway checks a decision
    against its own copy.
    """
    rows = list(rows)
    try:
        with transaction.atomic():
            rows = summarize(request.organization, rows)
    except (DatabaseError, ValueError, TypeError):
        pass  # The rows stay without summaries.
    if is_gateway_admin(request):
        return rows
    own = str(request.user.pk)
    for row in rows:
        if (row.get("principal") or {}).get("user_id") != own:
            row.pop("call", None)
            row.pop("used_call", None)
            row.pop("args_hash", None)
    return rows


class ApprovalView(RefusesSupportWritesMixin, APIView):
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
                if kind is MCPApprovalsUnavailable and approval_store() is False:
                    message = NO_STORE_UNAVAILABLE_MESSAGE
                return Response({"message": message}, status=exc.status_code)
        if isinstance(exc, MCPApprovalRefused):
            refusal_message = GATEWAY_APPROVE_REFUSALS.get(exc.reason, NOT_SHOWN)
            return Response(
                {
                    "type": "conflict",
                    "code": exc.reason,
                    "detail": refusal_message,
                    "message": refusal_message,
                },
                status=409,
            )
        code = exc.status_code if isinstance(exc, GatewayClientError) else None
        if code == 404:
            return Response({"message": "Approval not found."}, status=404)
        if code == 409:
            return Response(
                {"message": "This approval is no longer pending. Refresh the list."},
                status=409,
            )
        return Response(
            {
                "message": "Approval state could not be confirmed. Refresh before retrying a decision."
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
            return Response({"message": "Invalid approval status."}, status=400)
        try:
            rows = reconcile_organization(request.organization, MCPApprovalClient())
        except (GatewayClientError, ValueError, DatabaseError) as exc:
            return self.unavailable(exc)
        rows = [row for row in rows if not status or row["status"] == status]
        rows.sort(
            key=lambda row: (row["requested_at"], row["approval_id"]), reverse=True
        )
        rows = with_summaries(request, rows)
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
        row = with_summaries(request, [row])[0]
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
        if not is_gateway_admin(request):
            raise PermissionDenied(GATEWAY_ADMIN_MESSAGE)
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
                        "type": "conflict",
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
        row = with_summaries(request, [row])[0]
        return Response({"result": MCPApprovalSerializer(row).data})
