from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from simulate.selectors.runs import user_executions
from simulate.serializers.response.test_execution import ErrorResponseSerializer
from simulate.serializers.run_calibration import (
    RunAgreementResponseSerializer,
    RunRegradeRequestSerializer,
    RunRegradeResponseSerializer,
    RunVerdictOverrideClearResponseSerializer,
    RunVerdictOverrideClearSerializer,
    RunVerdictOverrideListQuerySerializer,
    RunVerdictOverrideListResponseSerializer,
    RunVerdictOverrideSerializer,
    RunVerdictOverrideSetSerializer,
)
from simulate.services import run_calibration as calibration
from simulate.views.scoping import run_test_workspace_filter
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope

_ERRORS = {
    400: ErrorResponseSerializer,
    404: ErrorResponseSerializer,
    409: ErrorResponseSerializer,
}
_GATED_ERRORS = {**_ERRORS, 403: ErrorResponseSerializer}


def _error(message: str, status_code: int, *, code: str | None = None) -> Response:
    return Response(
        build_error_envelope(message, status_code=status_code, code=code),
        status=status_code,
    )


def _scoped_run(request, test_execution_id):
    """The run, within the caller's organization and workspace; None otherwise."""
    organization = getattr(request, "organization", None) or getattr(
        request.user, "organization", None
    )
    if organization is None:
        return None
    try:
        return get_object_or_404(
            user_executions().select_related("run_test"),
            run_test_workspace_filter(request, "run_test"),
            id=test_execution_id,
            run_test__organization=organization,
            run_test__deleted=False,
        )
    except Http404:
        return None


def _agreement_refusal(run) -> Response | None:
    """The plan refusal for agreement metrics, as the judge-agreement report has it."""
    try:
        from ee.usage.services.entitlements import Entitlements
    except ImportError:
        return None
    check = Entitlements.check_feature(
        str(run.run_test.organization_id), "has_agreement_metrics"
    )
    if check.allowed:
        return None
    return _error(
        check.reason or "Agreement metrics are not on this plan.",
        status.HTTP_403_FORBIDDEN,
    )


class _CalibrationView(APIView):
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, calibration.CalibrationRefused):
            return _error(exc.message, exc.status_code, code=exc.code)
        return super().handle_exception(exc)

    def _run_or_404(self, request, test_execution_id):
        run = _scoped_run(request, test_execution_id)
        if run is None:
            raise calibration.CalibrationRefused("Run not found", 404)
        return run


class RunVerdictOverrideView(_CalibrationView):
    """Reviewer verdicts that override a finished run's grader results, per call."""

    @validated_request(
        query_serializer=RunVerdictOverrideListQuerySerializer,
        responses={200: RunVerdictOverrideListResponseSerializer, **_ERRORS},
    )
    def get(self, request, test_execution_id):
        """Every reviewer verdict on this run, optionally for one grader."""
        run = self._run_or_404(request, test_execution_id)
        overrides = calibration.list_overrides(
            run, request.validated_query_data.get("grader_key")
        )
        data = RunVerdictOverrideSerializer(
            overrides, many=True, context={"user": request.user}
        ).data
        return Response({"overrides": data})

    @viewer_denied("review grader verdicts")
    @validated_request(
        request_serializer=RunVerdictOverrideSetSerializer,
        responses={200: RunVerdictOverrideSerializer, **_ERRORS},
        reject_unknown_fields=True,
    )
    def put(self, request, test_execution_id):
        """Set your verdict on one grader for one call; setting it again updates it."""
        run = self._run_or_404(request, test_execution_id)
        data = request.validated_data
        override = calibration.set_override(
            test_execution=run,
            call_execution_id=data["call_execution_id"],
            grader_key=data["grader_key"],
            verdict=data["verdict"],
            note=data.get("note", ""),
            reviewer=request.user,
        )
        override.reviewer = request.user
        return Response(
            RunVerdictOverrideSerializer(override, context={"user": request.user}).data
        )

    @viewer_denied("review grader verdicts")
    @validated_request(
        request_serializer=RunVerdictOverrideClearSerializer,
        responses={200: RunVerdictOverrideClearResponseSerializer, **_ERRORS},
        request_methods=["DELETE"],
        reject_unknown_fields=True,
    )
    def delete(self, request, test_execution_id):
        """Clear your verdict on one grader for one call."""
        run = self._run_or_404(request, test_execution_id)
        data = request.validated_data
        cleared = calibration.clear_override(
            test_execution=run,
            call_execution_id=data["call_execution_id"],
            grader_key=data["grader_key"],
            reviewer=request.user,
        )
        return Response({"cleared": cleared})


class RunGraderAgreementView(_CalibrationView):
    """Agreement between each grader of a run and the reviewers' verdicts."""

    @validated_request(responses={200: RunAgreementResponseSerializer, **_GATED_ERRORS})
    def get(self, request, test_execution_id):
        run = self._run_or_404(request, test_execution_id)
        refusal = _agreement_refusal(run)
        if refusal is not None:
            return refusal
        return Response(
            {
                "test_execution_id": str(run.id),
                "graders": calibration.run_agreement(run),
            }
        )


class RunGraderRegradeView(_CalibrationView):
    """Grade the labelled calls of a finished run again with a revised grader."""

    @viewer_denied("grade labelled calls again")
    @validated_request(
        request_serializer=RunRegradeRequestSerializer,
        responses={200: RunRegradeResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
    )
    def post(self, request, test_execution_id):
        """Only calls with a pass or fail verdict are graded; the agent is not run again."""
        run = self._run_or_404(request, test_execution_id)
        refusal = _agreement_refusal(run)
        if refusal is not None:
            return refusal
        data = dict(request.validated_data)
        grader_key = data.pop("grader_key")
        result = calibration.regrade_labelled_calls(
            test_execution=run,
            grader_key=grader_key,
            revision=data,
            user=request.user,
            organization=run.run_test.organization,
            workspace=getattr(request, "workspace", None),
        )
        return Response(result, status=status.HTTP_200_OK)
