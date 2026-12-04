"""Contract-wired DRF views for Simulation Live View endpoints behind `simulate.liveView`."""

from __future__ import annotations

from django.conf import settings
from rest_framework import status
from rest_framework.authentication import BaseAuthentication
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from simulate.selectors.run_share import (
    build_shared_run_report,
    get_active_run_share_link,
    resolve_public_run_share_link,
    scoped_test_execution_for_share,
)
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
from simulate.services.run_share import (
    RunShareNotFinishedError,
    create_or_refresh_run_share_link,
    revoke_run_share_link,
    serialize_run_share_link,
)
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


def _not_found_response(detail: str) -> Response:
    return Response(
        build_error_envelope(
            detail,
            status_code=status.HTTP_404_NOT_FOUND,
            code="not_found",
        ),
        status=status.HTTP_404_NOT_FOUND,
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
        execution = scoped_test_execution_for_share(request, test_execution_id)
        if execution is None:
            return _not_found_response("Test execution not found.")
        link = get_active_run_share_link(execution)
        if link is None:
            return _not_found_response("Share link not found.")
        payload = serialize_run_share_link(link, request=request)
        return Response(
            RunShareResponseSerializer(payload).data,
            status=status.HTTP_200_OK,
        )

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
        execution = scoped_test_execution_for_share(request, test_execution_id)
        if execution is None:
            return _not_found_response("Test execution not found.")
        try:
            link = create_or_refresh_run_share_link(
                test_execution=execution,
                user=request.user,
                expires_in_days=request.validated_data.get("expires_in_days"),
            )
        except RunShareNotFinishedError as exc:
            return Response(
                build_error_envelope(
                    str(exc),
                    status_code=status.HTTP_409_CONFLICT,
                    code="run_not_finished",
                ),
                status=status.HTTP_409_CONFLICT,
            )
        payload = serialize_run_share_link(link, request=request)
        return Response(
            RunShareResponseSerializer(payload).data,
            status=status.HTTP_201_CREATED,
        )

    @viewer_denied("revoke a simulation run share link")
    @validated_request(
        responses={204: "Revoked", **_LIVE_VIEW_ERROR_RESPONSES},
        operation_id="simulate_v3_test_execution_share_revoke",
    )
    def delete(self, request, test_execution_id, *args, **kwargs):
        gate = _check_live_view_gate(request)
        if gate is not None:
            return gate
        execution = scoped_test_execution_for_share(request, test_execution_id)
        if execution is None:
            return _not_found_response("Test execution not found.")
        revoke_run_share_link(test_execution=execution, user=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class SharedRunReportView(APIView):
    """GET: public read-only report for a shared finished run (no listen URLs or actions)."""

    authentication_classes: list[type[BaseAuthentication]] = []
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
        if not getattr(settings, "SIMULATE_LIVE_VIEW_ENABLED", False) and not getattr(
            settings, "SIMULATE_LIVE_VIEW_ORG_IDS", frozenset()
        ):
            return _live_view_disabled_response()
        link = resolve_public_run_share_link(token)
        if link is None or not live_view_enabled(
            org=link.test_execution.run_test.organization
        ):
            return _not_found_response("Shared run not found.")
        report = build_shared_run_report(link)
        if report is None:
            return _not_found_response("Shared run not found.")
        response = Response(
            SharedRunReportResponseSerializer(report).data,
            status=status.HTTP_200_OK,
        )
        response["Cache-Control"] = "no-store"
        return response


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
