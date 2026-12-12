"""The console's MCP approvals: tool calls the gateway holds until a person
approves or denies them.

Both routes read and act on the caller's own organization only: the
organization comes from the session and is sent to the gateway, which keeps
each organization's approvals apart and answers 404 for an approval of
another one. Any member may read the list; only an organization Owner or
Admin may decide.

Each row is the gateway's record plus two fields read from this
organization's own data: ``requested_by`` (the name and owner of the API key
that made the call, and the name of the member it acted for) and
``decided_by_name`` (the name of the member who decided). A person is named
only while they are an active member of the caller's organization. The
gateway keeps no arguments of a held call and no stored call record exists
here, so rows carry no ``call`` and no ``used_call``.
"""

import re
import uuid

import structlog
from drf_yasg import openapi
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.models import User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models.api_key import AgentccAPIKey
from agentcc.permissions import IsOrgGatewayAdmin, IsOrgMember
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.mcp_gateway_admin import (
    AgentccMCPApprovalDecisionRequestSerializer,
    AgentccMCPApprovalListQuerySerializer,
    AgentccMCPApprovalListResponseSerializer,
    AgentccMCPApprovalResponseSerializer,
)
from agentcc.services.gateway_client import (
    GatewayClientError,
    gateway_error_code,
    get_gateway_client,
)
from agentcc.services.settings_errors import log_failure
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_ERRORS = dict.fromkeys((400, 401, 403, 404, 502), AgentccErrorResponseSerializer)
_DECISION_ERRORS = {**_ERRORS, 409: AgentccErrorResponseSerializer}
_APPROVAL_ID = openapi.Parameter(
    "approval_id", openapi.IN_PATH, type=openapi.TYPE_STRING, required=True
)
# The gateway's approval IDs are sealed tokens in unpadded base64url.
_APPROVAL_ID_FORM = re.compile(r"[A-Za-z0-9_-]{1,4096}")

DECISION_NEEDS_SIGN_IN = "Sign in to the console to approve or deny tool calls."
APPROVAL_NOT_FOUND = "Approval not found."
APPROVALS_UNAVAILABLE = (
    "Approval state could not be read from the gateway. Refresh before "
    "retrying a decision."
)
APPROVAL_REQUEST_REFUSED = "The gateway refused the approval request."
# The gateway's 409 codes: the approval stays as it was.
APPROVAL_CONFLICTS = {
    "approval_not_pending": "This approval is no longer pending. Refresh the list.",
    "approval_args_stale": (
        "The arguments shown are not the ones this approval holds. Refresh "
        "the list and review them again."
    ),
    "approval_args_too_large": (
        "The arguments are too large to show in full, so this call cannot "
        "be approved here. It can still be denied."
    ),
    "approval_args_not_shown": (
        "The arguments of this call cannot be shown, so it cannot be "
        "approved here. It can still be denied."
    ),
}


def _user_key(value):
    """``value`` as the canonical form of a user ID, or None when it is not
    one (a gateway ID that is not a user of this deployment)."""
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def _member_names(organization, user_ids):
    """The names of the active members of ``organization`` among
    ``user_ids``, by canonical user ID. Anyone else is left out.

    A member is who ``User.get_membership_level`` admits: an active
    membership, or an account of the organization from before memberships
    that has no membership row there at all."""
    keys = {key for key in map(_user_key, user_ids) if key}
    if not keys:
        return {}
    rows = list(
        OrganizationMembership.no_workspace_objects.filter(
            organization=organization, is_active=True, user_id__in=keys
        ).values_list("user_id", "user__name")
    )
    missing = keys - {str(user_id) for user_id, _ in rows}
    if missing:
        rows += (
            User.objects.filter(pk__in=missing, organization=organization)
            .exclude(organization_memberships__organization=organization)
            .values_list("id", "name")
        )
    return {str(user_id): name.strip() for user_id, name in rows if name.strip()}


def _key_labels(organization, key_ids):
    """``requested_by`` fields for the organization's own gateway keys among
    ``key_ids``: the key's name and, when one is set, its owner."""
    if not key_ids:
        return {}
    rows = AgentccAPIKey.no_workspace_objects.filter(
        organization=organization, gateway_key_id__in=key_ids
    ).values_list("gateway_key_id", "name", "owner")
    labels = {}
    for key_id, name, owner in rows:
        label = {}
        if name.strip() and name.strip() != key_id:
            label["key_name"] = name.strip()
        if owner.strip():
            label["key_owner"] = owner.strip()
        labels[key_id] = label
    return labels


def _with_names(organization, rows):
    """``rows`` with ``requested_by`` and ``decided_by_name`` added, from two
    lookups for the whole page."""
    principals = [
        row.get("principal") if isinstance(row.get("principal"), dict) else {}
        for row in rows
    ]
    key_ids = {
        p.get("key_id") for p in principals if isinstance(p.get("key_id"), str)
    } - {""}
    keys = _key_labels(organization, key_ids)
    names = _member_names(
        organization,
        [p.get("user_id") for p in principals] + [r.get("decided_by") for r in rows],
    )
    named = []
    for row, principal in zip(rows, principals, strict=True):
        key_id = principal.get("key_id")
        requested_by = dict(keys.get(key_id, {})) if isinstance(key_id, str) else {}
        user_name = names.get(_user_key(principal.get("user_id")))
        if user_name:
            requested_by["user_name"] = user_name
        named.append(
            {
                **row,
                "requested_by": requested_by,
                "decided_by_name": names.get(_user_key(row.get("decided_by"))),
            }
        )
    return named


class _ApprovalView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def _unavailable(self, status=None, code=""):
        logger.warning(
            "mcp_approvals_gateway_refused", gateway_status=status, gateway_code=code
        )
        return self._gm.custom_error_response(
            502, APPROVALS_UNAVAILABLE, code="approval_unavailable"
        )


class MCPApprovalListView(_ApprovalView):
    permission_classes = [IsAuthenticated, IsOrgMember]

    @validated_request(
        query_serializer=AgentccMCPApprovalListQuerySerializer,
        responses={200: AgentccMCPApprovalListResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
    )
    def get(self, request):
        query = request.validated_query_data
        try:
            status, body = get_gateway_client().mcp_approvals(
                str(request.organization.id),
                status=query.get("status", ""),
                cursor=query.get("cursor", ""),
                limit=query.get("limit"),
            )
        except GatewayClientError as e:
            log_failure(logger, "mcp_approvals_gateway_error", e)
            return self._unavailable()
        code = gateway_error_code(body)
        if status == 200 and isinstance(body, dict):
            rows = body.get("approvals") or []
            if isinstance(rows, list) and all(isinstance(r, dict) for r in rows):
                response = self._gm.success_response(
                    _with_names(request.organization, rows)
                )
                # Empty when there is no next page.
                next_cursor = body.get("next_cursor")
                response.data["next_cursor"] = (
                    next_cursor if isinstance(next_cursor, str) else None
                )
                return response
        if status == 400 and code == "invalid_approval_request":
            return self._gm.custom_error_response(
                400, APPROVAL_REQUEST_REFUSED, code=code
            )
        return self._unavailable(status, code)


class MCPApprovalDecisionView(_ApprovalView):
    permission_classes = [IsAuthenticated, IsOrgGatewayAdmin]

    def check_permissions(self, request):
        super().check_permissions(request)
        # An organization API key acts as a user linked to it, not as the
        # person reviewing the call, so a decision needs a signed-in person.
        if getattr(request, "org_api_key", None) is not None:
            raise PermissionDenied(DECISION_NEEDS_SIGN_IN)

    @validated_request(
        request_serializer=AgentccMCPApprovalDecisionRequestSerializer,
        responses={200: AgentccMCPApprovalResponseSerializer, **_DECISION_ERRORS},
        manual_parameters=[_APPROVAL_ID],
        reject_unknown_fields=True,
    )
    def post(self, request, approval_id):
        if not _APPROVAL_ID_FORM.fullmatch(approval_id):
            return self._gm.not_found(APPROVAL_NOT_FOUND)
        data = request.validated_data
        # The arguments of a held call are not recorded on this deployment, so
        # no reviewer has seen them: approving is refused here and only a
        # denial reaches the gateway.
        if data["decision"] == "approve":
            return self._gm.custom_error_response(
                409,
                APPROVAL_CONFLICTS["approval_args_not_shown"],
                code="approval_args_not_shown",
            )
        try:
            status, body = get_gateway_client().mcp_approval_decision(
                str(request.organization.id),
                approval_id,
                data["decision"],
                actor=str(request.user.pk),
                args_hash=data.get("args_hash", ""),
            )
        except GatewayClientError as e:
            # The gateway may have recorded the decision; a refresh shows it.
            log_failure(logger, "mcp_approval_decision_gateway_error", e)
            return self._unavailable()
        code = gateway_error_code(body)
        if (
            status == 200
            and isinstance(body, dict)
            and body.get("approval_id") == approval_id
        ):
            return self._gm.success_response(
                _with_names(request.organization, [body])[0]
            )
        if status == 404 and code == "approval_not_found":
            return self._gm.not_found(APPROVAL_NOT_FOUND)
        if status == 409 and code in APPROVAL_CONFLICTS:
            return self._gm.custom_error_response(
                409, APPROVAL_CONFLICTS[code], code=code
            )
        if status == 400 and code == "invalid_approval_request":
            return self._gm.custom_error_response(
                400, APPROVAL_REQUEST_REFUSED, code=code
            )
        return self._unavailable(status, code)
