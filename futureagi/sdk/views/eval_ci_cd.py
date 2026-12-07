import structlog
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from sdk.serializers.contracts import (
    SDKCICDEvaluationRunAcceptedResponseSerializer,
    SDKCICDEvaluationRunsResponseSerializer,
    SDKErrorResponseSerializer,
)
from sdk.serializers.eval_ci_cd import (
    CICDEvaluationRunsQuerySerializer,
    CICDJobSerializer,
)
from sdk.utils.api_errors import sdk_validation_error_response
from sdk.utils.cicd_evaluations import (
    are_evaluation_runs_processing,
    baseline_run_exists,
    create_evaluation_run,
    find_evaluation_runs,
    get_evaluation_runs_summaries,
    get_evaluation_status_counts,
)
from sdk.utils.cicd_throttle import CICDEvaluationsReadThrottle
from sdk.utils.cicd_verdict import build_verdict, get_gate
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.models.eval_ci_cd import EvaluationRun

logger = structlog.get_logger(__name__)


class CICDEvaluationsView(APIView):
    _gm = GeneralMethods()
    authentication_classes = [
        APIKeyAuthentication,
    ]
    permission_classes = [IsAuthenticated]
    # Limits GET only: CI jobs poll it until their evaluations finish.
    throttle_classes = [CICDEvaluationsReadThrottle]
    parser_classes = (JSONParser,)
    renderer_classes = (JSONRenderer,)

    @validated_request(
        request_serializer=CICDJobSerializer,
        responses={
            200: SDKCICDEvaluationRunAcceptedResponseSerializer,
            400: SDKErrorResponseSerializer,
            404: SDKErrorResponseSerializer,
            500: SDKErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=sdk_validation_error_response,
        serializer_context=lambda request: {"request": request},
    )
    def post(self, request, *args, **kwargs):
        validated_data = request.validated_data
        baseline_version = validated_data.get("baseline_version")
        if baseline_version is not None and not baseline_run_exists(
            validated_data["project"], baseline_version
        ):
            # A version of another organization's project is not visible, so
            # it answers the same as a version that does not exist.
            return self._gm.not_found(
                f"No evaluation run for baseline version '{baseline_version}' "
                "exists in this project."
            )
        try:
            evaluation_run = create_evaluation_run(validated_data, request.user)

            return self._gm.success_response(
                {
                    "message": "Evaluation run accepted and is being processed.",
                    "project_name": evaluation_run.project.name,
                    "version": evaluation_run.version,
                    "evaluation_run_id": str(evaluation_run.id),
                }
            )
        except Exception as e:
            logger.exception(f"Error in creating evaluation run: {e}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_EVALUATION_RUN")
            )

    @validated_request(
        query_serializer=CICDEvaluationRunsQuerySerializer,
        responses={
            200: SDKCICDEvaluationRunsResponseSerializer,
            400: SDKErrorResponseSerializer,
            404: SDKErrorResponseSerializer,
            429: SDKErrorResponseSerializer,
            500: SDKErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=sdk_validation_error_response,
        serializer_context=lambda request: {"request": request},
    )
    def get(self, request, *args, **kwargs):
        validated_data = request.validated_query_data
        evaluation_runs, missing_versions = find_evaluation_runs(
            validated_data["project_name"],
            validated_data["parsed_versions"],
            request.user.organization,
        )
        if missing_versions:
            # Versions of another organization's project are not visible, so
            # they answer the same as versions that do not exist.
            missing = ", ".join(missing_versions)
            return self._gm.not_found(
                f"Evaluation runs not found for versions: {missing}"
            )
        try:
            gates = {run.id: get_gate(run) for run in evaluation_runs}
            baseline_runs = _get_baseline_runs(evaluation_runs, gates)

            evaluation_runs_processing = are_evaluation_runs_processing(
                evaluation_runs + list(baseline_runs.values())
            )

            if evaluation_runs_processing:
                return self._gm.success_response(
                    {
                        "message": "Evaluations are being processed. Please try again in a few minutes.",
                        "status": "processing",
                    }
                )

            summaries = get_evaluation_runs_summaries(evaluation_runs)
            gated_runs = [run for run in evaluation_runs if gates[run.id]]
            status_counts = get_evaluation_status_counts(gated_runs)
            baseline_summaries = _summaries_by_project_version(
                list(baseline_runs.values())
            )

            results = []
            for evaluation_run in evaluation_runs:
                summary = summaries.get(evaluation_run.version, {})
                result = {
                    "id": str(evaluation_run.id),
                    "project": evaluation_run.project.name,
                    "version": evaluation_run.version,
                    "results_summary": summary,
                }
                gate = gates[evaluation_run.id]
                if gate:
                    # Runs submitted without a gate keep their original shape.
                    baseline_key = (
                        evaluation_run.project_id,
                        gate.get("baseline_version"),
                    )
                    result["verdict"] = build_verdict(
                        gate,
                        summary,
                        status_counts.get(evaluation_run.version, {}),
                        baseline_summaries.get(baseline_key),
                    )
                results.append(result)

            return self._gm.success_response(
                {
                    "message": "Evaluation runs retrieved successfully.",
                    "status": "completed",
                    "evaluation_runs": results,
                }
            )

        except Exception as e:
            logger.exception(f"Error in get method: {e}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVALUATION_RUN_SUMMARY")
            )


def _get_baseline_runs(evaluation_runs, gates):
    """The baseline runs gated runs compare against, by (project id, version)."""
    wanted = {
        (run.project_id, gates[run.id].get("baseline_version"))
        for run in evaluation_runs
        if gates[run.id] and gates[run.id].get("baseline_version")
    }
    if not wanted:
        return {}

    baseline_runs = EvaluationRun.objects.filter(
        project_id__in={project_id for project_id, _ in wanted},
        version__in={version for _, version in wanted},
    ).select_related("project")
    return {
        (run.project_id, run.version): run
        for run in baseline_runs
        if (run.project_id, run.version) in wanted
    }


def _summaries_by_project_version(evaluation_runs):
    """results_summary keyed by (project id, version).

    get_evaluation_runs_summaries keys on version alone, so it runs once per
    project.
    """
    by_project: dict = {}
    for run in evaluation_runs:
        by_project.setdefault(run.project_id, []).append(run)

    summaries: dict = {}
    for project_id, runs in by_project.items():
        project_summaries = get_evaluation_runs_summaries(runs)
        for run in runs:
            summaries[(project_id, run.version)] = project_summaries.get(
                run.version, {}
            )
    return summaries
