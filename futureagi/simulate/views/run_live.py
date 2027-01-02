"""Contract-wired DRF views for Simulation Live View endpoints behind `simulate.liveView`."""

from __future__ import annotations

from typing import cast

from django.conf import settings
from rest_framework import status
from rest_framework.authentication import BaseAuthentication
from rest_framework.permissions import SAFE_METHODS, AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from accounts.permissions import RefusesSupportSession
from simulate.models import TestExecution
from simulate.selectors.held_back import coding_agent_key
from simulate.selectors.live_events import (
    InvalidLiveEventsCursorError,
    list_live_run_events,
    parse_live_events_cursor,
    scoped_live_events_execution,
)
from simulate.selectors.live_run import get_live_run_snapshot, scoped_live_execution
from simulate.selectors.live_trial_evidence import (
    consistent_live_trial_read,
    get_live_trial_evidence,
    scoped_live_trial_call,
)
from simulate.selectors.run_cost import (
    get_run_cost,
    get_scoped_execution_for_cost,
)
from simulate.selectors.run_resume import ResumeRefused, resume_plan
from simulate.selectors.run_share import (
    build_shared_run_report,
    cache_shared_run_report,
    get_active_run_share_link,
    get_cached_shared_run_report,
    resolve_public_run_share_link,
    scoped_test_execution_for_share,
)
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
from simulate.services.harness_provider import request_workspace
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.live_view_flag import live_view_enabled
from simulate.services.run_groups import create_run_group, get_run_group_detail
from simulate.services.run_share import (
    RunShareNotFinishedError,
    create_or_refresh_run_share_link,
    revoke_run_share_link,
    serialize_run_share_link,
)
from simulate.views.scoping import run_test_workspace_filter
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.client_ip import get_client_ip, trusted_proxies_configured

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


def _execution_not_found_response() -> Response:
    return Response(
        build_error_envelope(
            "Test execution not found.",
            status_code=status.HTTP_404_NOT_FOUND,
            code="not_found",
        ),
        status=status.HTTP_404_NOT_FOUND,
    )


def _trial_not_found_response() -> Response:
    return Response(
        build_error_envelope(
            "Trial not found.",
            status_code=status.HTTP_404_NOT_FOUND,
            code="not_found",
        ),
        status=status.HTTP_404_NOT_FOUND,
    )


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
        execution = scoped_live_execution(
            test_execution_id=test_execution_id,
            organization=_request_organization(request),
            workspace=request_workspace(request),
            preload_relations=False,
        )
        if execution is None:
            return _execution_not_found_response()
        return Response(get_live_run_snapshot(execution), status=status.HTTP_200_OK)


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

        raw_after = request.query_params.get("after")
        try:
            parse_live_events_cursor(raw_after)
        except InvalidLiveEventsCursorError as exc:
            return Response(
                build_error_envelope(
                    str(exc),
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="invalid_cursor",
                    details={"after": [str(exc)]},
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_scenario_key = request.query_params.get("scenario_key")
        if raw_scenario_key is not None and not raw_scenario_key.strip():
            return Response(
                build_error_envelope(
                    "scenario_key may not be blank.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="invalid",
                    details={"scenario_key": ["This field may not be blank."]},
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        workspace = request_workspace(request)
        execution = scoped_live_events_execution(
            test_execution_id=test_execution_id,
            organization=_request_organization(request),
            workspace=workspace,
        )
        if execution is None:
            return _execution_not_found_response()

        query = request.validated_query_data
        page = list_live_run_events(
            execution,
            after=raw_after,
            limit=query["limit"],
            scenario_key=query.get("scenario_key"),
        )
        return Response(page, status=status.HTTP_200_OK)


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
        with consistent_live_trial_read():
            execution = scoped_live_execution(
                test_execution_id=test_execution_id,
                organization=_request_organization(request),
                workspace=request_workspace(request),
            )
            if execution is None:
                return _execution_not_found_response()
            call_execution = scoped_live_trial_call(
                execution=execution,
                call_execution_id=call_execution_id,
            )
            if call_execution is None:
                return _trial_not_found_response()
            evidence = get_live_trial_evidence(
                execution,
                call_execution,
                user_id=getattr(request.user, "id", None),
            )
        response = Response(evidence, status=status.HTTP_200_OK)
        response["Cache-Control"] = "no-store"
        return response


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
        execution = get_scoped_execution_for_cost(request, test_execution_id)
        serializer = RunCostResponseSerializer(get_run_cost(execution))
        return Response(serializer.data, status=status.HTTP_200_OK)


class RunShareView(APIView):
    """GET/POST/DELETE: read, create, or revoke a read-only share link for a finished run."""

    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        # The link makes the report public, so a session started by support can
        # read it but never create, replace or revoke it.
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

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


class SharedRunReportThrottle(AnonRateThrottle):
    scope = "shared_run_report"
    rate = "60/min"

    def get_ident(self, request):
        if trusted_proxies_configured():
            return get_client_ip(request)[0]
        return request.META.get("REMOTE_ADDR")


class SharedRunReportView(APIView):
    """GET: public read-only report for a shared finished run (no listen URLs or actions)."""

    authentication_classes: list[type[BaseAuthentication]] = []
    permission_classes = [AllowAny]
    throttle_classes = [SharedRunReportThrottle]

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
        cached_data = get_cached_shared_run_report(token)
        if cached_data is not None:
            response = Response(cached_data, status=status.HTTP_200_OK)
            response["Cache-Control"] = "no-store"
            return response
        link = resolve_public_run_share_link(token)
        if link is None or not live_view_enabled(
            org=link.test_execution.run_test.organization
        ):
            return _not_found_response("Shared run not found.")
        report = build_shared_run_report(link)
        if report is None:
            return _not_found_response("Shared run not found.")
        serialized_data = SharedRunReportResponseSerializer(report).data
        cache_shared_run_report(
            token,
            data=serialized_data,
            organization_id=link.test_execution.run_test.organization_id,
            test_execution_id=link.test_execution_id,
            expires_at=link.expires_at,
        )
        response = Response(serialized_data, status=status.HTTP_200_OK)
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
