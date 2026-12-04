"""Contract-wired DRF views for Simulation Live View endpoints behind `simulate.liveView`."""

from __future__ import annotations

from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from simulate.selectors.held_back import coding_agent_key
from simulate.serializers.harness_job import HARNESS_OPERATION_KEY
from simulate.serializers.live_view import (
    LiveRunEventsQuerySerializer,
    LiveRunEventsResponseSerializer,
    LiveRunSnapshotSerializer,
    LiveTrialEvidenceResponseSerializer,
    NullableLiveViewRefInspector,
    RunCostResponseSerializer,
    RunResumePlanResponseSerializer,
    RunShareCreateRequestSerializer,
    RunShareResponseSerializer,
    SharedRunReportResponseSerializer,
    SimulationRunGroupCreateRequestSerializer,
    SimulationRunGroupCreateResponseSerializer,
    SimulationRunGroupDetailResponseSerializer,
)
from simulate.services.harness_provider import request_workspace
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.live_view_flag import live_view_enabled
from simulate.services.run_groups import create_run_group, get_run_group_detail
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiErrorResponseSerializer

_LIVE_VIEW_ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    501: ApiErrorResponseSerializer,
}


def _request_organization(request):
    return getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )


def _live_view_disabled_response() -> Response:
    return Response(
        build_error_envelope(
            "Simulation live view is not enabled for this organization.",
            status_code=status.HTTP_404_NOT_FOUND,
            code="live_view_disabled",
        ),
        status=status.HTTP_404_NOT_FOUND,
    )


def _not_implemented_response() -> Response:
    return Response(
        build_error_envelope(
            "Simulation live view runtime handler is pending implementation.",
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            code="not_implemented",
        ),
        status=status.HTTP_501_NOT_IMPLEMENTED,
    )


def _check_live_view_gate(request, *, check_org: bool = True) -> Response | None:
    organization = _request_organization(request) if check_org else None
    if not live_view_enabled(org=organization):
        return _live_view_disabled_response()
    return None


class RunLiveSnapshotView(APIView):
    """GET: derived live run snapshot, counters, banners, and per-trial states."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: LiveRunSnapshotSerializer, **_LIVE_VIEW_ERROR_RESPONSES},
        operation_id="simulate_v3_test_execution_live",
        field_inspectors=[NullableLiveViewRefInspector],
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        return _not_implemented_response()


class RunLiveEventsView(APIView):
    """GET: cursor-paginated live view events after a monotonic cursor (excludes log)."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=LiveRunEventsQuerySerializer,
        responses={200: LiveRunEventsResponseSerializer, **_LIVE_VIEW_ERROR_RESPONSES},
        operation_id="simulate_v3_test_execution_live_events",
        reject_unknown_fields=True,
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        return _not_implemented_response()


class RunLiveTrialView(APIView):
    """GET: per-trial live turns, subgoals, evals, recording, and member-only listen handle."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={
            200: LiveTrialEvidenceResponseSerializer,
            **_LIVE_VIEW_ERROR_RESPONSES,
        },
        operation_id="simulate_v3_test_execution_live_trial",
        field_inspectors=[NullableLiveViewRefInspector],
    )
    def get(self, request, test_execution_id, call_execution_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        return _not_implemented_response()


class RunResumePlanView(APIView):
    """GET: unfinished trials, finished count, and external-action tools for Retry interrupted."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={
            200: RunResumePlanResponseSerializer,
            409: ApiErrorResponseSerializer,
            **_LIVE_VIEW_ERROR_RESPONSES,
        },
        operation_id="simulate_v3_test_execution_resume_plan",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        return _not_implemented_response()


class RunCostView(APIView):
    """GET: actual run cost breakdown, provisional/final state, excluded items, and history."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: RunCostResponseSerializer, **_LIVE_VIEW_ERROR_RESPONSES},
        operation_id="simulate_v3_test_execution_cost",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        return _not_implemented_response()


class RunShareView(APIView):
    """GET/POST/DELETE: read, create, or revoke a read-only share link for a finished run."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: RunShareResponseSerializer, **_LIVE_VIEW_ERROR_RESPONSES},
        operation_id="simulate_v3_test_execution_share_retrieve",
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        return _not_implemented_response()

    @viewer_denied("share a simulation run")
    @validated_request(
        request_serializer=RunShareCreateRequestSerializer,
        responses={
            201: RunShareResponseSerializer,
            409: ApiErrorResponseSerializer,
            **_LIVE_VIEW_ERROR_RESPONSES,
        },
        operation_id="simulate_v3_test_execution_share_create",
        reject_unknown_fields=True,
    )
    def post(self, request, test_execution_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        return _not_implemented_response()

    @viewer_denied("revoke a simulation run share link")
    @validated_request(
        responses={204: "Revoked", **_LIVE_VIEW_ERROR_RESPONSES},
        operation_id="simulate_v3_test_execution_share_revoke",
    )
    def delete(self, request, test_execution_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        return _not_implemented_response()


class SharedRunReportView(APIView):
    """GET: public read-only report for a shared finished run (no listen URLs or actions)."""

    permission_classes = [AllowAny]

    @validated_request(
        responses={
            200: SharedRunReportResponseSerializer,
            404: ApiErrorResponseSerializer,
            501: ApiErrorResponseSerializer,
        },
        operation_id="simulate_v3_shared_run_retrieve",
        field_inspectors=[NullableLiveViewRefInspector],
    )
    def get(self, request, token, *args, **kwargs):
        # Runtime implementation resolves organization from the share token's TestExecution
        # before evaluating live_view_enabled(org=execution.organization) so org-allowlist
        # rollout works on unauthenticated share links.
        gate = _check_live_view_gate(request, check_org=False)
        if gate is not None:
            return gate
        return _not_implemented_response()


class SimulationRunGroupListCreateView(APIView):
    """POST: launch an idempotent group of runs across multiple environments."""

    permission_classes = [IsAuthenticated]

    @viewer_denied("start a run group")
    @validated_request(
        request_serializer=SimulationRunGroupCreateRequestSerializer,
        manual_parameters=[HARNESS_OPERATION_KEY],
        responses={
            202: SimulationRunGroupCreateResponseSerializer,
            **_LIVE_VIEW_ERROR_RESPONSES,
        },
        operation_id="simulate_api_run_groups_create",
        reject_unknown_fields=True,
        field_inspectors=[NullableLiveViewRefInspector],
    )
    def post(self, request, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        organization = _request_organization(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "Organization context is required.",
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="organization_required",
                ),
                status=status.HTTP_403_FORBIDDEN,
            )
        workspace = request_workspace(request)
        validated = request.validated_data
        try:
            result = create_run_group(
                organization=organization,
                workspace=workspace,
                user=request.user,
                idempotency_key=request.headers.get("Idempotency-Key", ""),
                environment_ids=list(validated["environment_ids"]),
                trials=validated["trials"],
                scenario_ids=validated.get("scenario_ids"),
                split=validated.get("split"),
                seed=validated.get("seed"),
                agent_version_id=validated.get("agent_version_id"),
                environment_version_id=validated.get("environment_version_id"),
                suite_version_id=validated.get("suite_version_id"),
                coding_agent_key=coding_agent_key(request),
            )
        except HostedHarnessError as exc:
            return Response(
                build_error_envelope(
                    exc.message,
                    status_code=exc.status_code,
                    code=exc.code,
                ),
                status=exc.status_code,
            )
        return Response(
            SimulationRunGroupCreateResponseSerializer(result).data,
            status=status.HTTP_202_ACCEPTED,
        )


class SimulationRunGroupDetailView(APIView):
    """GET: read a run group and its member runs with live summary counts."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={
            200: SimulationRunGroupDetailResponseSerializer,
            **_LIVE_VIEW_ERROR_RESPONSES,
        },
        operation_id="simulate_api_run_groups_retrieve",
        field_inspectors=[NullableLiveViewRefInspector],
    )
    def get(self, request, group_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        organization = _request_organization(request)
        if organization is None:
            return Response(
                build_error_envelope(
                    "Run group not found.",
                    status_code=status.HTTP_404_NOT_FOUND,
                    code="run_group_not_found",
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        workspace = request_workspace(request)
        detail = get_run_group_detail(
            group_id=group_id,
            organization=organization,
            workspace=workspace,
        )
        if detail is None:
            return Response(
                build_error_envelope(
                    "Run group not found.",
                    status_code=status.HTTP_404_NOT_FOUND,
                    code="run_group_not_found",
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            SimulationRunGroupDetailResponseSerializer(detail).data,
            status=status.HTTP_200_OK,
        )
