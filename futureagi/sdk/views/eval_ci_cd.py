import structlog
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication, workspace_read_only
from sdk.serializers.contracts import (
    SDKCICDEvaluationRunAcceptedResponseSerializer,
    SDKCICDEvaluationRunsResponseSerializer,
    SDKCICDVerdictRequestSerializer,
    SDKCICDVerdictResponseSerializer,
    SDKErrorResponseSerializer,
)
from sdk.serializers.eval_ci_cd import (
    CICDEvaluationRunsQuerySerializer,
    CICDJobSerializer,
)
from sdk.utils.api_errors import sdk_validation_error_response
from sdk.utils.cicd_evaluations import (
    are_evaluation_runs_processing,
    create_evaluation_run,
    get_evaluation_runs_summaries,
)
from sdk.utils.cicd_verdict import (
    NUMERIC_OUTPUT_TYPES,
    compute_gates,
    overall_verdict,
    project_template_output_types,
    resolve_project,
    resolve_run,
    run_sample_counts,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class CICDEvaluationsView(APIView):
    _gm = GeneralMethods()
    authentication_classes = [
        APIKeyAuthentication,
    ]
    permission_classes = [IsAuthenticated]
    parser_classes = (JSONParser,)
    renderer_classes = (JSONRenderer,)

    @validated_request(
        request_serializer=CICDJobSerializer,
        responses={
            200: SDKCICDEvaluationRunAcceptedResponseSerializer,
            400: SDKErrorResponseSerializer,
            500: SDKErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=sdk_validation_error_response,
        serializer_context=lambda request: {"request": request},
    )
    def post(self, request, *args, **kwargs):
        try:
            evaluation_run = create_evaluation_run(request.validated_data, request.user)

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
            500: SDKErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=sdk_validation_error_response,
        serializer_context=lambda request: {"request": request},
    )
    def get(self, request, *args, **kwargs):
        try:
            validated_data = request.validated_query_data
            evaluation_runs = validated_data["evaluation_runs"]

            evaluation_runs_processing = are_evaluation_runs_processing(evaluation_runs)

            if evaluation_runs_processing:
                return self._gm.success_response(
                    {
                        "message": "Evaluations are being processed. Please try again in a few minutes.",
                        "status": "processing",
                    }
                )

            summaries = get_evaluation_runs_summaries(evaluation_runs)

            results = []
            for evaluation_run in evaluation_runs:
                results.append(
                    {
                        "id": str(evaluation_run.id),
                        "project": evaluation_run.project.name,
                        "version": evaluation_run.version,
                        "results_summary": summaries.get(evaluation_run.version, {}),
                    }
                )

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


VERDICT_NOT_FOUND_MESSAGE = "Project or version not found."


@workspace_read_only
class CICDEvaluationVerdictView(APIView):
    """Gate verdict for evaluate-pipeline runs. Read-only.

    ``POST /sdk/api/v1/evaluate-pipeline/verdict/`` compares a candidate
    version's results with optional thresholds and an optional baseline
    version. It only reads: polling it never creates, updates or starts any
    evaluation, so a CI job may call it until the runs finish.

    The request body rejects unknown fields, also inside a gate. It carries
    ``project_name``, ``candidate_version``, optional ``baseline_version`` and
    ``gates`` (1-50 of ``{eval_template, min?, max_drop?}``). ``min`` and
    ``max_drop`` are JSON numbers in [0, 100] on the summaries' scale (a score
    template's average x 100, a Pass/Fail template's pass rate x 100); a gate
    needs at least one of them. ``max_drop`` is how far, in points, the
    candidate may fall below the baseline.

    Tenancy. The project and both versions resolve only inside the API key's
    organization and workspace. An unknown project, an unknown version and
    another tenant's project all return the same 404 body.

    Rules. Per gate,
    - it passes when candidate >= ``min`` (if set) and
      candidate >= baseline - ``max_drop`` (if set);
    - it is inconclusive (``passed: null``) when the candidate has no
      completed result for the template, or zero samples; when ``max_drop``
      is set and the baseline has no completed result or zero samples; and
      when ``max_drop`` is set without a ``baseline_version``. Missing data
      never passes a gate.
    - a candidate below ``min`` fails the gate even if its ``max_drop`` side
      is inconclusive.
    Overall, ``fail`` if any gate fails, otherwise ``inconclusive`` if any
    gate is inconclusive, otherwise ``pass``.

    Responses.
    - 200 ``{status: true, result: {status: "processing", message}}`` while
      any evaluation of the candidate or baseline run is still pending.
    - 200 ``{status: true, result: {status: "completed", message, verdict,
      candidate: {version, id}, baseline: {version, id} | null, gates: [
      {eval_template, candidate, baseline, delta, min, max_drop, passed,
      reason}]}}``. ``reason`` is one of ``met``, ``below_min``,
      ``drop_exceeds_max``, ``below_min_and_drop_exceeds_max``,
      ``candidate_missing_result``, ``candidate_zero_samples``,
      ``baseline_required``, ``baseline_missing_result``,
      ``baseline_zero_samples``.

    Error codes, in the ``code`` field of the SDK error envelope.
    - 400 ``invalid``: the body failed validation. ``errors`` maps each field
      path (``gates.non_field_errors``, ``gates.0.min``, ``gates.0.non_field_errors``, ...) to
      its messages: a missing or unknown field, a ``min``/``max_drop`` that is
      not a number in [0, 100] (booleans and strings are refused), a gate
      with neither, or no gates or more than 50.
    - 400 ``parse_error``: the body is not strict JSON, for example a
      literal ``NaN``; it comes from the JSON parser, before validation.
    - 400 ``eval_template_no_results``: a gate's ``eval_template`` has no
      results recorded in the project. ``errors`` is keyed ``gates.<i>.eval_template``.
    - 400 ``eval_template_not_numeric``: a gate's ``eval_template`` is a
      choices template, whose summary has no single score to gate on.
    - 401 / 403: missing or invalid API key, or no access to the workspace.
    - 404 ``not_found``: unknown project or version, or another tenant's.
    - 429: the organization's API rate limit (``RateLimitMiddleware``), the
      same one every SDK route carries. Its body is ``{status: false,
      result: {code: "RATE_LIMITED", message, retry_after}}`` with a
      ``Retry-After`` header.
    - 500 ``server_error``: unexpected failure.
    """

    _gm = GeneralMethods()
    authentication_classes = [
        APIKeyAuthentication,
    ]
    permission_classes = [IsAuthenticated]
    parser_classes = (JSONParser,)
    renderer_classes = (JSONRenderer,)

    @validated_request(
        request_serializer=SDKCICDVerdictRequestSerializer,
        responses={
            200: SDKCICDVerdictResponseSerializer,
            400: SDKErrorResponseSerializer,
            404: SDKErrorResponseSerializer,
            500: SDKErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=sdk_validation_error_response,
        serializer_context=lambda request: {"request": request},
    )
    def post(self, request, *args, **kwargs):
        try:
            data = request.validated_data
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )
            workspace = getattr(request, "workspace", None)

            project = resolve_project(data["project_name"], organization, workspace)
            candidate_run = project and resolve_run(project, data["candidate_version"])
            baseline_version = data.get("baseline_version")
            baseline_run = (
                resolve_run(project, baseline_version)
                if candidate_run and baseline_version
                else None
            )
            if candidate_run is None or (baseline_version and baseline_run is None):
                return self._gm.not_found(VERDICT_NOT_FOUND_MESSAGE)

            gates = data["gates"]
            template_names = [gate["eval_template"] for gate in gates]
            output_types = project_template_output_types(project, template_names)
            no_results, not_numeric = {}, {}
            for index, name in enumerate(template_names):
                field = f"gates.{index}.eval_template"
                if name not in output_types:
                    no_results[field] = [
                        f"No results for eval template '{name}' in this project."
                    ]
                elif output_types[name] not in NUMERIC_OUTPUT_TYPES:
                    not_numeric[field] = [
                        f"Eval template '{name}' has no numeric score to gate on."
                    ]
            if no_results:
                return sdk_validation_error_response(
                    no_results, code="eval_template_no_results"
                )
            if not_numeric:
                return sdk_validation_error_response(
                    not_numeric, code="eval_template_not_numeric"
                )

            runs = [run for run in (candidate_run, baseline_run) if run is not None]
            if are_evaluation_runs_processing(runs):
                return self._gm.success_response(
                    {
                        "message": "Evaluations are being processed. Please try again in a few minutes.",
                        "status": "processing",
                    }
                )

            summaries = get_evaluation_runs_summaries(runs)
            counts = run_sample_counts(runs, template_names)
            gate_results = compute_gates(
                gates, candidate_run, baseline_run, summaries, counts
            )

            return self._gm.success_response(
                {
                    "message": "Verdict computed.",
                    "status": "completed",
                    "verdict": overall_verdict(gate_results),
                    "candidate": {
                        "version": candidate_run.version,
                        "id": str(candidate_run.id),
                    },
                    "baseline": (
                        {"version": baseline_run.version, "id": str(baseline_run.id)}
                        if baseline_run
                        else None
                    ),
                    "gates": gate_results,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            logger.exception("evaluation_verdict_failed", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVALUATION_RUN_SUMMARY")
            )
