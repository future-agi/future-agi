"""Org-admin controls for a gateway run's stop and envelope guard."""

import json
import re
from uuid import UUID, uuid5

import structlog
from django.db import DatabaseError, transaction
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers
from rest_framework.exceptions import ParseError, UnsupportedMediaType
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.audit_log import AuditLog, AuditScope
from agentcc.models import AgentccRequestLog, AgentccToolCall
from agentcc.permissions import IsOrgGatewayAdmin
from agentcc.serializers.contracts import (
    AgentccEmptyRequestSerializer,
    AgentccErrorResponseSerializer,
)
from agentcc.services.agent_runs import DEFAULT_PERIOD
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

GATEWAY_UNREACHABLE = "gateway_unreachable"
GATEWAY_UNREACHABLE_MESSAGE = "The gateway could not be reached for MCP data."
# The gateway keeps the stops in Redis: without one, or while it is away, it has
# no run guard.
RUN_GUARD_UNAVAILABLE = "run_guard_unavailable"
RUN_GUARD_UNAVAILABLE_MESSAGE = (
    "This gateway cannot stop or resume a run right now: the Redis that it keeps "
    "the stops in is not available."
)

# Same character sets as ValidAgentID and the gateway stop endpoint.
_RUN_ID_RE = re.compile(r"[A-Za-z0-9._:@/-]{1,128}")
_REASON_PATTERN = r"[A-Za-z0-9_.:-]{1,64}"
_STOP_BODY_MAX_BYTES = 4096
_INVALID_STOP = (
    "Send no body or a JSON object with an optional reason of 1 to 64 "
    "characters: letters, digits, underscore, period, colon or hyphen."
)


class MCPRunGuardStateSerializer(serializers.Serializer):
    org_id = serializers.CharField()
    run_id = serializers.CharField()
    stopped = serializers.BooleanField()
    stop_reason = serializers.CharField(allow_blank=True)
    calls = serializers.IntegerField()
    max_calls = serializers.IntegerField(allow_null=True)
    on_breach = serializers.CharField(allow_blank=True)
    paused = serializers.BooleanField()


class MCPRunStopRequestSerializer(serializers.Serializer):
    reason = serializers.RegexField(
        rf"^{_REASON_PATTERN}\Z", required=False, trim_whitespace=False
    )

    def to_internal_value(self, data):
        if (
            not isinstance(data, dict)
            or data.keys() - {"reason"}
            or ("reason" in data and not isinstance(data["reason"], str))
        ):
            raise serializers.ValidationError({"non_field_errors": [_INVALID_STOP]})
        return super().to_internal_value(data)


_RESPONSES = {
    200: MCPRunGuardStateSerializer,
    400: AgentccErrorResponseSerializer,
    403: AgentccErrorResponseSerializer,
    404: AgentccErrorResponseSerializer,
    502: AgentccErrorResponseSerializer,
}
_STATE_TYPES = {
    "org_id": (str,),
    "run_id": (str,),
    "stopped": (bool,),
    "stop_reason": (str,),
    "calls": (int,),
    "max_calls": (int, type(None)),
    "on_breach": (str,),
    "paused": (bool,),
}


class _StopBodyParser(JSONParser):
    """Reject duplicate JSON keys rather than silently selecting a reason."""

    def parse(self, stream, media_type=None, parser_context=None):
        def unique_keys(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise ValueError("Duplicate JSON keys")
            return result

        raw = stream.read(_STOP_BODY_MAX_BYTES + 1)
        if len(raw) > _STOP_BODY_MAX_BYTES:
            raise ParseError(_INVALID_STOP)
        if not raw:
            return {}
        try:
            return json.loads(raw, object_pairs_hook=unique_keys)
        except (ValueError, RecursionError):
            raise ParseError(_INVALID_STOP) from None


def _run_target(org_id, run_id):
    """Use the run UUID when one exists; otherwise key the audit by org/run."""
    try:
        run_uuid = UUID(run_id)
    except ValueError:
        pass
    else:
        if str(run_uuid) == run_id:
            return run_uuid
    return uuid5(org_id, f"agentcc:mcp-run:{run_id}")


def _scopes_in(calls, run_id):
    scopes = {
        scope or run_id
        for scope in calls.filter(agent_run_id=run_id)
        .order_by()
        .values_list("budget_scope", flat=True)
        .distinct()
    }
    if calls.filter(budget_scope=run_id).exists():
        scopes.add(run_id)
    return scopes


def _run_scopes(org_id, run_id):
    """Resolve a run ID or budget scope to the key the gateway guard reads.

    The gateway keys a run by its budget scope, else its run ID, and its
    paused and stopped refusals name that scope in the resume path.

    A run that has called no tool stands only in the request logs. They have no
    index on the run, so only the period that the Runs page lists is read. A run
    without a call for so long has nothing to stop, and a refused call of a
    stopped run is logged too, so it can be resumed.
    """
    scopes = _scopes_in(AgentccToolCall.objects.filter(organization_id=org_id), run_id)
    if scopes:
        return scopes
    return _scopes_in(
        AgentccRequestLog.no_workspace_objects.filter(
            organization_id=org_id,
            deleted=False,
            started_at__gte=timezone.now() - DEFAULT_PERIOD,
        ),
        run_id,
    )


def _guard_state(payload, org_id, run_id):
    if (
        not isinstance(payload, dict)
        or payload.get("org_id") != org_id
        or payload.get("run_id") != run_id
        or any(
            name not in payload or type(payload[name]) not in types
            for name, types in _STATE_TYPES.items()
        )
    ):
        raise ValueError("Invalid gateway run guard response")
    return {name: payload[name] for name in _STATE_TYPES}


class _RunGuardView(APIView):
    permission_classes = [IsAuthenticated, IsOrgGatewayAdmin]
    _gm = GeneralMethods()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def _handle(self, request, run_id, command, *, audit_action=None):
        organization = getattr(request, "organization", None)
        if organization is None:
            return self._gm.custom_error_response(
                403, "Organization context is required."
            )
        org_id = organization.pk
        # Browsers normalize whole dot segments even when percent-encoded.
        # These two aliases cannot collide with ValidAgentID values.
        if run_id in ("~.", "~.."):
            run_id = run_id[1:]
        scopes = (
            set()
            if len(run_id) > 128 or "\x00" in run_id
            else _run_scopes(org_id, run_id)
        )
        if not scopes:
            return self._gm.not_found("Run not found in this organization.")
        if len(scopes) > 1:
            return self._gm.custom_error_response(
                409,
                "This run ID belongs to more than one budget scope. Use the "
                "budget scope shown on the tool call to stop or resume the run.",
                code="run_scope_ambiguous",
            )
        [run_scope] = scopes
        if (
            _RUN_ID_RE.fullmatch(run_id) is None
            or _RUN_ID_RE.fullmatch(run_scope) is None
        ):
            return self._gm.custom_error_response(
                400, "The run ID is invalid.", code="invalid_run_id"
            )

        kwargs = {}
        if command == "stop_run":
            try:
                body = MCPRunStopRequestSerializer(data=request.data)
                body.is_valid(raise_exception=True)
                kwargs = body.validated_data
            except (ParseError, UnsupportedMediaType, serializers.ValidationError):
                return self._gm.custom_error_response(
                    400, _INVALID_STOP, code="invalid_stop_reason"
                )

        try:
            call = getattr(get_gateway_client(), command)
            state = _guard_state(
                call(str(org_id), run_scope, **kwargs), str(org_id), run_scope
            )
        except Exception as exc:  # noqa: BLE001 - boundary exception handling
            # The gateway's response body or transport error can carry private
            # diagnostics. Keep the same typed refusal as other MCP reads.
            logger.warning(
                "mcp_run_guard_gateway_error",
                command=command,
                exception_type=type(exc).__name__,
            )
            if (
                isinstance(exc, GatewayClientError)
                and exc.error_code == RUN_GUARD_UNAVAILABLE
            ):
                return self._gm.custom_error_response(
                    503, RUN_GUARD_UNAVAILABLE_MESSAGE, code=RUN_GUARD_UNAVAILABLE
                )
            return self._gm.custom_error_response(
                502, GATEWAY_UNREACHABLE_MESSAGE, code=GATEWAY_UNREACHABLE
            )

        if audit_action is not None:
            try:
                with transaction.atomic():
                    AuditLog.no_workspace_objects.create(
                        organization_id=org_id,
                        actor=request.user,
                        action=audit_action,
                        scope=AuditScope.ORGANIZATION,
                        target_id=_run_target(org_id, run_scope),
                        metadata={"run_id": run_id, "run_scope": run_scope},
                    )
            except DatabaseError:
                logger.warning("mcp_run_guard_audit_failed", action=audit_action)
                # A confirmed gateway effect cannot be rolled back locally.
                return self._gm.custom_error_response(
                    503,
                    "The gateway accepted the run change, but its audit record could "
                    "not be saved. Refresh the run state before trying again.",
                    code="audit_unavailable",
                )
        # Answer with the ID the caller used so the Console keeps its row.
        return Response({**state, "run_id": run_id})


class MCPRunGuardView(_RunGuardView):
    @validated_request(responses=_RESPONSES)
    def get(self, request, run_id):
        return self._handle(request, run_id, "get_run_guard")


class MCPRunStopView(_RunGuardView):
    parser_classes = [_StopBodyParser]

    @swagger_auto_schema(
        request_body=MCPRunStopRequestSerializer,
        responses={**_RESPONSES, 503: AgentccErrorResponseSerializer},
        runtime_request_validation=True,
        runtime_response_validation=True,
    )
    def post(self, request, run_id):
        return self._handle(request, run_id, "stop_run", audit_action="mcp_run_stop")


class MCPRunResumeView(_RunGuardView):
    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        reject_unknown_fields=True,
        responses={**_RESPONSES, 503: AgentccErrorResponseSerializer},
    )
    def post(self, request, run_id):
        return self._handle(
            request, run_id, "resume_run", audit_action="mcp_run_resume"
        )
