"""Contract-wired DRF views for Simulation Live View endpoints behind `simulate.liveView`."""

from __future__ import annotations

from typing import cast

from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from simulate.models import TestExecution
from simulate.selectors.run_resume import ResumeRefused, resume_plan
from simulate.selectors.runs import user_runs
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
from simulate.services.live_view_flag import live_view_enabled
from simulate.views.scoping import run_test_workspace_filter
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

    @staticmethod
    def _scoped_execution(request, test_execution_id) -> TestExecution | None:
        organization = _request_organization(request)
        if organization is None:
            return None
        return cast(
            TestExecution | None,
            TestExecution.no_workspace_objects.filter(
                user_runs("hosted_harness_job__"),
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=organization,
                run_test__deleted=False,
            )
            .select_related("run_test")
            .first(),
        )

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
        test_execution = self._scoped_execution(request, test_execution_id)
        if test_execution is None:
            return Response(
                build_error_envelope(
                    "Test execution not found.",
                    status_code=status.HTTP_404_NOT_FOUND,
                    code="not_found",
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        plan = resume_plan(test_execution)
        if isinstance(plan, ResumeRefused):
            return Response(
                build_error_envelope(
                    plan.message,
                    status_code=status.HTTP_409_CONFLICT,
                    code=plan.code,
                ),
                status=status.HTTP_409_CONFLICT,
            )
        return Response(
            RunResumePlanResponseSerializer(plan).data,
            status=status.HTTP_200_OK,
        )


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
        return _not_implemented_response()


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
        return _not_implemented_response()
