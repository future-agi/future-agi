"""Org-admin controls for a gateway run's stop and envelope guard."""

import json
import re
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import timedelta
from uuid import UUID, uuid5

import structlog
from django.db import DatabaseError, transaction
from django.db.models import Case, CharField, Q, Value, When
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
from agentcc.permissions import IsOrgGatewayAdmin, RefusesSupportWritesMixin
from agentcc.serializers.contracts import (
    AgentccEmptyRequestSerializer,
    AgentccErrorResponseSerializer,
)
from agentcc.services.agent_runs import DEFAULT_PERIOD
from agentcc.services.config_push import resolve_org_log_storage_mode
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.services.read_time_limit import READ_TIMEOUT_CODE, limit_read_time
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

# A stop asks the gateway once for each budget scope, about several at a time and for so
# many seconds. A gateway that does not answer is not asked hundreds of times.
_STOPS_AT_ONCE = 16
_STOP_SECONDS = 15
_MAX_FAILED_STOPS = 3

# A stop that was confirmed so lately stands: a further stop of a run with very many
# scopes begins with the others.
_CONFIRMED_LATELY = timedelta(minutes=10)

# What did not happen when the look-up of a run was cut off.
_NOT_DONE = {
    "get_run_guard": "The state of the run is not known",
    "stop_run": "The run was not stopped",
    "resume_run": "The run was not resumed",
}
_NOT_FOUND = (
    "No call of this run is stored: no tool call, and no model call of the last "
    "seven days that has ended."
)
_NOT_FOUND_WITHOUT_LOGS = (
    "No tool call of this run is stored. This organization does not store its "
    "request logs, so a run of model calls cannot be found here."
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


class MCPRunStopResultSerializer(MCPRunGuardStateSerializer):
    """The state after a stop, and which budget scopes of the run it reached."""

    stopped_scopes = serializers.ListField(child=serializers.CharField())
    # Those that go on: the gateway did not confirm their stop.
    scopes_left = serializers.ListField(child=serializers.CharField())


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
    # One query for both columns: the request logs have an index for each.
    scope = Case(
        When(agent_run_id=run_id, then="budget_scope"),
        default=Value(run_id),
        output_field=CharField(),
    )
    found = calls.filter(Q(agent_run_id=run_id) | Q(budget_scope=run_id)).order_by()
    return {scope or run_id for scope in found.values_list(scope, flat=True).distinct()}


def _tool_call_scopes(org_id, run_id):
    return _scopes_in(AgentccToolCall.objects.filter(organization_id=org_id), run_id)


def _request_scopes(org_id, run_id):
    """The scopes of a run's model calls.

    Only the period that the Runs page lists is read. A run without a call for so
    long has nothing to stop, and a stop ends by itself after 24 hours unless the
    organization keeps its budget scopes longer.
    """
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


def _stopped_lately(org_id, scopes):
    """Those of ``scopes`` whose stop the gateway confirmed lately, by the audit log."""
    targets = {_run_target(org_id, scope): scope for scope in scopes}
    last = (
        AuditLog.no_workspace_objects.filter(
            organization_id=org_id,
            action__in=("mcp_run_stop", "mcp_run_resume"),
            target_id__in=targets,
            created_at__gte=timezone.now() - _CONFIRMED_LATELY,
        )
        .order_by("target_id", "-created_at")
        .distinct("target_id")
        .values_list("target_id", "action", "metadata")
    )
    return {
        targets[target]
        for target, action, metadata in last
        if action == "mcp_run_stop" and "outcome" not in metadata
    }


def _ask_for_each(
    scopes: list[str], ask: Callable[[str], dict]
) -> tuple[dict[str, dict], dict[str, Exception]]:
    """What ``ask`` answers for each scope, in their order, and its failures.

    The scopes that it is not asked about any more are in neither: too many failed, or
    the time is over.
    """
    waiting = scopes[::-1]
    states: dict[str, dict] = {}
    failures: dict[str, Exception] = {}
    running: dict[Future[dict], str] = {}
    until = time.monotonic() + _STOP_SECONDS
    with ThreadPoolExecutor(min(_STOPS_AT_ONCE, len(scopes))) as pool:
        while True:
            while (
                waiting
                and len(running) < _STOPS_AT_ONCE
                and len(failures) < _MAX_FAILED_STOPS
                and time.monotonic() < until
            ):
                scope = waiting.pop()
                running[pool.submit(ask, scope)] = scope
            if not running:
                return states, failures
            for answer in wait(running, return_when=FIRST_COMPLETED).done:
                scope = running.pop(answer)
                try:
                    states[scope] = answer.result()
                except Exception as exc:  # noqa: BLE001 - boundary exception handling
                    failures[scope] = exc


class _RunGuardView(APIView):
    permission_classes = [IsAuthenticated, IsOrgGatewayAdmin]
    _gm = GeneralMethods()

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    @limit_read_time(answer=lambda *_refusal: None)
    def _scopes_of(self, request, read, run_id):
        """What ``read`` finds, or None when it took too long."""
        return read(request.organization.pk, run_id)

    def _find_scopes(self, request, run_id):
        """The keys that the gateway's guard has for a run, or None after too long.

        The gateway keys a run by its budget scope, else its run ID, and its
        paused and stopped refusals name that scope in the resume path. The tool
        calls and the model calls of one run can have different ones. When only
        the model calls take too long to read, a run with a tool call is still
        found by that.
        """
        scopes = self._scopes_of(request, _tool_call_scopes, run_id)
        if scopes is None:
            return None
        of_requests = self._scopes_of(request, _request_scopes, run_id)
        if of_requests is None:
            return scopes or None
        return scopes | of_requests

    def _handle(self, request, run_id, command, *, audit_action=None):
        organization = getattr(request, "organization", None)
        if organization is None:
            return self._gm.custom_error_response(
                403, "Organization context is required."
            )
        org_id = organization.pk
        # No ID has a "~". Before one, it asks for that very budget scope, whatever
        # else the calls of a run with this ID have. Browsers normalize whole dot
        # segments even when percent-encoded: "~." and "~.." are those two runs.
        one_scope = run_id.startswith("~") and run_id not in ("~.", "~..")
        run_id = run_id.removeprefix("~")
        scopes = (
            set()
            if len(run_id) > 128 or "\x00" in run_id
            else self._find_scopes(request, run_id)
        )
        if scopes is None:
            return self._gm.custom_error_response(
                400,
                f"{_NOT_DONE[command]}: the look-up took too long. Try again.",
                code=READ_TIMEOUT_CODE,
            )
        if one_scope:
            scopes &= {run_id}
        if not scopes:
            stored = resolve_org_log_storage_mode(org_id) != "off"
            return self._gm.not_found(_NOT_FOUND if stored else _NOT_FOUND_WITHOUT_LOGS)
        if len(scopes) > 1 and command != "stop_run":
            response = self._gm.custom_error_response(
                409,
                "The calls of this run have more than one budget scope. Each has its "
                "own state and is resumed by itself: put ~ before its name in the "
                f"address, for example /agentcc/mcp/runs/~{min(scopes)}/resume/. "
                f"The scopes are {', '.join(sorted(scopes))}.",
                code="run_scope_ambiguous",
            )
            response.data["details"] = {"budget_scopes": sorted(scopes)}
            return response
        # A stop is for the whole run: it reaches every scope that the gateway can name.
        targets = sorted(scope for scope in scopes if _RUN_ID_RE.fullmatch(scope))
        if _RUN_ID_RE.fullmatch(run_id) is None or not targets:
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

        confirmed: set[str] = set()
        if command == "stop_run" and len(targets) > _STOPS_AT_ONCE:
            confirmed = _stopped_lately(org_id, targets)
            targets.sort(key=confirmed.__contains__)
        client = get_gateway_client()
        with client.shared_connections():
            states, failures = _ask_for_each(
                targets,
                lambda scope: _guard_state(
                    getattr(client, command)(str(org_id), scope, **kwargs),
                    str(org_id),
                    scope,
                ),
            )
        for failure in failures.values():
            # The gateway's response body or transport error can carry private
            # diagnostics. Keep the same typed refusal as other MCP reads.
            logger.warning(
                "mcp_run_guard_gateway_error",
                command=command,
                exception_type=type(failure).__name__,
            )
        # Those that got no answer: they may be stopped, or resumed, all the same.
        unknown = [
            scope
            for scope, failure in failures.items()
            if audit_action is not None
            and getattr(failure, "may_have_acted", isinstance(failure, ValueError))
        ]
        if unknown and not states:
            self._audit(request, audit_action, run_id, {}, unknown)
            done = "stopped" if command == "stop_run" else "resumed"
            return self._gm.custom_error_response(
                502,
                f"The gateway did not answer in time. The run may be {done} all the "
                "same: read its state before trying again.",
                code=GATEWAY_UNREACHABLE,
            )
        if not states:
            last = [*failures.values()][-1]
            if (
                isinstance(last, GatewayClientError)
                and last.error_code == RUN_GUARD_UNAVAILABLE
            ):
                return self._gm.custom_error_response(
                    503, RUN_GUARD_UNAVAILABLE_MESSAGE, code=RUN_GUARD_UNAVAILABLE
                )
            return self._gm.custom_error_response(
                502, GATEWAY_UNREACHABLE_MESSAGE, code=GATEWAY_UNREACHABLE
            )

        if audit_action is not None and not self._audit(
            request, audit_action, run_id, states, unknown
        ):
            # A confirmed gateway effect cannot be rolled back locally.
            return self._gm.custom_error_response(
                503,
                "The gateway accepted the run change, but its audit record could "
                "not be saved. Refresh the run state before trying again.",
                code="audit_unavailable",
            )
        # Answer with the ID the caller used so the Console keeps its row.
        state = {**next(iter(states.values())), "run_id": run_id}
        if command == "stop_run":
            stopped = states.keys() | (confirmed - failures.keys())
            left = sorted(scopes - stopped)
            state.update(
                stopped=not left,
                calls=sum(of_scope["calls"] for of_scope in states.values()),
                stopped_scopes=sorted(stopped),
                scopes_left=left,
            )
        return Response(state)

    def _audit(self, request, action, run_id, confirmed, unknown):
        """Record who changed the scopes, or may have. False when that fails."""
        org_id = request.organization.pk
        try:
            with transaction.atomic():
                AuditLog.no_workspace_objects.bulk_create(
                    [
                        AuditLog(
                            organization_id=org_id,
                            actor=request.user,
                            action=action,
                            scope=AuditScope.ORGANIZATION,
                            target_id=_run_target(org_id, run_scope),
                            metadata={"run_id": run_id, "run_scope": run_scope}
                            | (
                                {} if run_scope in confirmed else {"outcome": "unknown"}
                            ),
                        )
                        for run_scope in sorted([*confirmed, *unknown])
                    ],
                    batch_size=1000,
                )
        except DatabaseError:
            logger.warning("mcp_run_guard_audit_failed", action=action)
            return False
        return True


class MCPRunGuardView(_RunGuardView):
    @validated_request(responses=_RESPONSES)
    def get(self, request, run_id):
        return self._handle(request, run_id, "get_run_guard")


class MCPRunStopView(_RunGuardView):
    parser_classes = [_StopBodyParser]

    @swagger_auto_schema(
        request_body=MCPRunStopRequestSerializer,
        responses={
            **_RESPONSES,
            200: MCPRunStopResultSerializer,
            503: AgentccErrorResponseSerializer,
        },
        runtime_request_validation=True,
        runtime_response_validation=True,
    )
    def post(self, request, run_id):
        return self._handle(request, run_id, "stop_run", audit_action="mcp_run_stop")


class MCPRunResumeView(RefusesSupportWritesMixin, _RunGuardView):
    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        reject_unknown_fields=True,
        responses={**_RESPONSES, 503: AgentccErrorResponseSerializer},
    )
    def post(self, request, run_id):
        return self._handle(
            request, run_id, "resume_run", audit_action="mcp_run_resume"
        )
