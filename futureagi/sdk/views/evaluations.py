import uuid
from typing import Any

import structlog
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import (
    APIKeyAuthentication,
    ServiceEnvelopeEvalAuthentication,
)
from accounts.models import User, Workspace
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_utils.exceptions import CodeEvalInternalServiceError
from analytics.utils import (
    MixpanelEvents,
    MixpanelSources,
    MixpanelTypes,
    get_mixpanel_properties,
    track_mixpanel_event_in_background,
)
from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    input_too_large_refusal,
)
from evaluations.ran_on import ran_on_label
from model_hub.models.error_localizer_model import ErrorLocalizerStatus
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation
from model_hub.models.evaluation import StatusChoices as EvaluationStatus
from sdk.serializers.contracts import (
    ConfigureEvaluationsRequestSerializer,
    SDKAdmissionErrorResponseSerializer,
    SDKConfigureEvaluationsResponseSerializer,
    SDKErrorResponseSerializer,
    SDKEvalTemplateResponseSerializer,
    SDKEvaluationFailedResponseSerializer,
    SDKEvaluationServerErrorResponseSerializer,
    SDKGetEvalsResponseSerializer,
    SDKStandaloneEvalRequestSerializer,
    SDKStandaloneEvalResponseSerializer,
    SDKStandaloneEvalV2QuerySerializer,
    SDKStandaloneEvalV2RequestSerializer,
    SDKStandaloneEvalV2ResponseSerializer,
)
from sdk.serializers.evaluations import (
    ConfigureEvaluationsSerializer,
    StandaloneEvaluationsSerializer,
)
from sdk.utils.api_errors import (
    SDKAdmissionError,
    code_eval_setup_error,
    code_eval_setup_error_response,
    sdk_validation_error_response,
)
from sdk.utils.async_evaluations import _handle_async_eval
from sdk.utils.eval_idempotency import (
    IDEMPOTENCY_HEADER_PARAMETER,
    EvalIdempotencyClaim,
    IdempotencyUnavailable,
    InvalidIdempotencyKey,
    expected_item_count,
    mark_batch_error,
    read_idempotency_key,
    replay_response,
    request_body_hash,
    unavailable_response,
    workspace_scope_id,
)
from sdk.utils.evaluations import (
    SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED,
    SKIPPED_STEP_KEY,
    SKIPPED_STEP_NOT_ATTACHED_TO_SPAN,
    SKIPPED_STEP_NOT_STORED,
    StandaloneEvaluationError,
    _run_batched_standalone_eval,
    _run_protect,
    _run_standalone_eval,
    stored_ran_on_model,
)
from sdk.utils.template_lookup import find_sdk_template, sdk_templates_q
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.error_codes import get_error_message
from tfc.utils.evaluation_denials import EvaluationDenied
from tfc.utils.general_methods import GeneralMethods
from tracer.models.external_eval_config import (
    ExternalEvalConfig,
    StatusChoices,
)

logger = structlog.get_logger(__name__)


# Define a Choices class
class RequiredKeys:
    TEXT = "text"
    RESPONSE = "response"
    QUERY = "query"
    CONTEXT = "context"
    EXPECTED_RESPONSE = "expected_response"
    DOCUMENT = "document"
    INPUT = "input"
    OUTPUT = "output"
    PROMPT = "prompt"
    CRITERIA = "criteria"
    IMAGE_URL = "image_url"
    INPUT_IMAGE_URL = "input_image_url"
    OUTPUT_IMAGE_URL = "output_image_url"
    ACTUAL_JSON = "actual_json"
    EXPECTED_JSON = "expected_json"


class ModelConfigDescription:
    TEXT = "text"
    RESPONSE = "response"
    QUERY = "query"
    CONTEXT = "context"
    MODEL = "model"
    EVAL_PROMPT = "eval_prompt"
    SYSTEM_PROMPT = "system_prompt"
    EXPECTED_RESPONSE = "expected_response"
    DOCUMENT = "document"
    GRADING_CRITERIA = "grading_criteria"
    SCHEMA = "schema"
    PATTERN = "pattern"
    SUBSTRING = "substring"
    CASE_SENSITIVE = "case_sensitive"
    KEYWORDS = "keywords"
    MAX_LENGTH = "max_length"
    MIN_LENGTH = "min_length"
    URL = "url"
    PAYLOAD = "payload"
    HEADERS = "headers"
    CODE = "code"
    CHOICES = "choices"
    RULE_PROMPT = "rule_prompt"
    INPUT = "input"
    MULTI_CHOICE = "multi_choice"
    VALIDATIONS = "validations"
    COMPARATOR = "comparator"
    FAILURE_THRESHOLD = "failure_threshold"
    OWNER = "owner"  # Added owner key
    ORGANIZATION = "organization"


class GetEvalStructureEvalIdView(APIView):
    _gm = GeneralMethods()
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = (JSONParser,)
    renderer_classes = (JSONRenderer,)

    def get_renderer_context(self):
        context = super().get_renderer_context()
        context["json_underscoreize"] = False
        return context

    @swagger_auto_schema(
        responses={
            200: SDKEvalTemplateResponseSerializer,
            400: SDKErrorResponseSerializer,
            500: SDKErrorResponseSerializer,
        }
    )
    def get(self, request, eval_id, *args, **kwargs):
        try:
            # Resolve the caller's organization/workspace from the
            # authenticated request (not the thread-local workspace context or
            # the user's saved preference) and only look up templates there.
            organization = getattr(request, "organization", None)
            workspace = getattr(request, "workspace", None)
            user = User.objects.filter(pk=request.user.pk, is_active=True).first()
            workspace_pk: Any = getattr(workspace, "pk", None)
            organization_pk: Any = getattr(organization, "pk", None)
            workspace = Workspace.no_workspace_objects.filter(
                pk=workspace_pk,
                organization_id=organization_pk,
                is_active=True,
            ).first()
            if (
                user is None
                or workspace is None
                or not user.can_access_workspace(workspace)
            ):
                raise EvalTemplate.DoesNotExist

            in_workspace = Q(
                organization_id=workspace.organization_id, workspace=workspace
            )
            if workspace.is_default:
                # Older org-level rows (no workspace) belong to the default one.
                in_workspace |= Q(
                    organization_id=workspace.organization_id,
                    workspace__isnull=True,
                )
            # Built-in system templates have neither organization nor workspace.
            builtin = Q(
                owner="system", organization__isnull=True, workspace__isnull=True
            )
            template = EvalTemplate.no_workspace_objects.filter(
                in_workspace | builtin
            ).get(eval_id=eval_id)
            return self._gm.success_response(
                {
                    "id": template.id,
                    "name": template.name,
                    "description": template.description,
                    "organization": template.organization_id,
                    "owner": template.owner,
                    "eval_tags": template.eval_tags,
                    "config": template.config,
                    "eval_id": template.eval_id,
                    "criteria": template.criteria,
                    "choices": template.choices,
                    "multi_choice": template.multi_choice,
                }
            )
        except (
            EvalTemplate.DoesNotExist,
            EvalTemplate.MultipleObjectsReturned,
            ValueError,
            ValidationError,
        ):
            return self._gm.bad_request(get_error_message("MISSING_EVAL_TEMPLATE"))


def _protect_check_hint(request):
    hint = request.headers.get("X-Guardrail-Check-Id")
    if hint is None:
        return None
    if len(hint) > 36:
        logger.info("protect_usage_hint_ignored", reason="hint_too_long")
        return None
    if len(hint) == 36:
        try:
            if str(uuid.UUID(hint)) == hint:
                return hint
        except ValueError:
            pass
    logger.info("protect_usage_hint_ignored", reason="hint_malformed")
    return None


def _protect_usage_principal(request):
    provenance = getattr(request, "credential_provenance", None)
    api_key = getattr(request, "org_api_key", None)
    identity = ""
    workspace_claim = ""
    if provenance == "service_envelope":
        claims = request.service_envelope
        identity = claims["via"]
        workspace_claim = claims["workspace"]
    elif api_key is not None:
        provenance = "api_key"
        identity = str(api_key.pk)
        # A pinned key already names its scope. For unpinned keys, use the
        # authorized workspace only when the request explicitly selected it;
        # the saved default can change between attempts of the same check.
        if api_key.workspace_id is None and (
            request.headers.get("X-Workspace-Id") or request.GET.get("workspace_id")
        ):
            workspace_claim = str(request.workspace.pk)
    elif provenance == "interactive_session":
        workspace_claim = str(request.workspace.pk)
    return (
        provenance or "authenticated",
        str(request.user.organization.id),
        str(request.user.id),
        identity,
        workspace_claim,
    )


class StandaloneEvalView(APIView):
    _gm = GeneralMethods()
    authentication_classes = [ServiceEnvelopeEvalAuthentication, APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = (JSONParser,)

    @validated_request(
        request_serializer=SDKStandaloneEvalRequestSerializer,
        responses={
            200: SDKStandaloneEvalResponseSerializer,
            400: SDKErrorResponseSerializer,
            402: openapi.Response(
                "Billing or usage limit. For a partial batch, resume at failed_index; "
                "completed_results have already executed and may be charged.",
                SDKAdmissionErrorResponseSerializer,
            ),
            429: openapi.Response(
                "Evaluation rate limit. No Retry-After is returned without a known "
                "reset time. For partial batches, retry only from failed_index.",
                SDKAdmissionErrorResponseSerializer,
            ),
            500: SDKErrorResponseSerializer,
            503: SDKAdmissionErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=sdk_validation_error_response,
    )
    def post(self, request, *args, **kwargs):
        try:
            sdk_uuid = str(uuid.uuid4())
            unprocessed_inputs = request.validated_data.get("inputs", [])
            if not unprocessed_inputs:
                return self._gm.bad_request("inputs is required and cannot be empty.")

            first_input = unprocessed_inputs[0]
            input_text = first_input.get("input", "")

            inputs = {"input": input_text}
            # Forward max_tokens from guardrail config if present
            if "max_tokens" in first_input:
                inputs["max_tokens"] = first_input["max_tokens"]
            config = request.validated_data.get("config", {})
            protect_flash = request.validated_data.get("protect_flash", False)

            if not config:
                return self._gm.bad_request("config is required.")

            eval_id = None
            new_config = None
            for key, value in config.items():
                try:
                    eval_id = int(key)
                except ValueError:
                    return self._gm.bad_request(
                        f"Invalid eval_id: {key}. Must be a numeric value."
                    )
                new_config = value

            workspace = request.workspace
            check_hint = _protect_check_hint(request)
            usage_principal = _protect_usage_principal(request) if check_hint else None

            output_entries = [{"evaluations": []}]
            properties = get_mixpanel_properties(
                user=request.user,
                count=1,
                eval_id=eval_id,
                source=MixpanelSources.SDK.value,
            )
            track_mixpanel_event_in_background(
                MixpanelEvents.EVAL_RUN_STARTED.value, properties
            )
            response = _run_protect(
                inputs,
                new_config,
                protect_flash,
                eval_id,
                request.user,
                sdk_uuid,
                workspace=workspace,
                usage_principal=usage_principal,
                check_hint=check_hint,
            )
            output_entries[0]["evaluations"].append(response)
            properties = get_mixpanel_properties(
                user=request.user,
                count=len(output_entries[0].get("evaluations", [])),
                eval_id=eval_id,
                source=MixpanelSources.SDK.value,
            )
            track_mixpanel_event_in_background(
                MixpanelEvents.EVAL_RUN_COMPLETED.value, properties
            )

            logger.info("Successfully completed all evaluations")
            return self._gm.success_response(output_entries)

        except EvaluationDenied as denial:
            # A usage refusal (sdk.utils.evaluations.SDKUsageDenied answers with
            # the typed admission envelope), with completed_results and
            # failed_index when a batch was refused part way.
            logger.warning("sdk_evaluation_denied", code=denial.code)
            return denial.response(self._gm)

        except SDKAdmissionError as exc:
            return exc.to_response()

        except StandaloneEvaluationError as e:
            setup_error = code_eval_setup_error(e)
            if setup_error is not None:
                return code_eval_setup_error_response(setup_error)
            cause = e.args[0] if e.args else None
            if isinstance(cause, CodeEvalInternalServiceError):
                # Code that calls an internal service is the caller's to change.
                return self._gm.bad_request(str(cause))
            logger.exception(f"Error in running standalone eval: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RUN_STANDALONE_EVAL")
            )
        except Exception as e:
            logger.exception(f"Error in running standalone eval: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RUN_STANDALONE_EVAL")
            )


def _standalone_error_response(gm, error):
    """The 400 for an evaluation that could not be graded.

    A failed Jev run keeps its typed code and fixed text; the agent evaluator's
    refusal of an input too large to grade carries its own code; anything else
    is a plain 400 with the error's text. A batch stops at such an item (a
    refused one is its own entry instead), and the body also gains the earlier
    items' entries and the failed item's index.
    """
    from model_hub.utils.jev_templates import jev_error_response

    refusal = input_too_large_refusal(error)
    if refusal is not None:
        response = Response(
            build_error_envelope(str(refusal), code=INPUT_TOO_LARGE_NOT_SENT),
            status=400,
        )
    else:
        # A failed Jev run carries its typed code (JEV_MODEL_UNKNOWN,
        # JEV_KEY_INVALID, ...) and fixed text, not the generic "invalid".
        response = jev_error_response(error) or gm.bad_request(str(error))
    if error.completed_results is not None:
        response.data.update(
            completed_results=error.completed_results,
            failed_index=error.failed_index,
        )
        mark_batch_error(response)
    return response


# What a settled poll reads; any other column would cost a query per poll.
_POLL_RESULT_FIELDS = (
    "id",
    "status",
    "input_data",
    "reason",
    "runtime",
    "model_name",
    "output_type",
    "value",
    "error_message",
    "metadata",
    "error_localizer_enabled",
    "eval_template",
    "eval_template__name",
    "error_localizer",
    "error_localizer__status",
    "error_localizer__error_analysis",
    "error_localizer__selected_input_key",
    "error_localizer__error_message",
)


def _failure_code(metadata):
    """The typed code of a failed run: its own, or its denial's; else None."""
    if not isinstance(metadata, dict):
        return None
    if metadata.get("error_code"):
        return metadata["error_code"]
    denial = metadata.get("denial")
    return denial.get("code") if isinstance(denial, dict) else None


class StandaloneEvalView_v2(APIView):
    _gm = GeneralMethods()
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = (JSONParser,)

    @validated_request(
        query_serializer=SDKStandaloneEvalV2QuerySerializer,
        responses={
            200: SDKStandaloneEvalV2ResponseSerializer,
            400: SDKErrorResponseSerializer,
            500: SDKErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=sdk_validation_error_response,
    )
    def get(self, request, *args, **kwargs):
        response = self._poll(request)
        # Each poll must reach the server: a cached "processing" never ends.
        response["Cache-Control"] = "private, no-store"
        return response

    def _poll(self, request):
        try:
            rows = Evaluation.objects.filter(
                id=request.validated_query_data["eval_id"],
                organization=getattr(request, "organization", None)
                or request.user.organization,
            )
            # Most polls find the run unfinished: read its status alone, then
            # load the result (no inputs or template config) only once settled.
            status = rows.values_list("status", flat=True).get()
            if status not in (EvaluationStatus.COMPLETED, EvaluationStatus.FAILED):
                return self._gm.success_response(
                    {
                        "eval_status": status,
                        "result": "Evaluation is being processed.",
                    }
                )
            evaluation = (
                rows.select_related("eval_template", "error_localizer")
                .only(*_POLL_RESULT_FIELDS)
                .get()
            )

            response_data: dict[str, Any] = {
                "eval_status": evaluation.status,
                "result": {
                    "eval_id": evaluation.id,
                    "name": evaluation.eval_template.name,
                    "input_data": evaluation.input_data,
                    "reason": evaluation.reason,
                    # A run that failed before the engine returned, or an older
                    # failed/denied row, stored no runtime. Send 0: the shipped
                    # Python SDK reads runtime as an integer and cannot parse null.
                    "runtime": (
                        evaluation.runtime if evaluation.runtime is not None else 0
                    ),
                    "model": evaluation.model_name,
                    "output_type": evaluation.output_type,
                    "value": evaluation.value,
                    "error_localizer_enabled": evaluation.error_localizer_enabled,
                },
            }

            if evaluation.error_localizer_enabled and evaluation.error_localizer:
                response_data["result"]["error_localizer"] = {
                    "error_analysis": evaluation.error_localizer.error_analysis,
                    "selected_input_key": evaluation.error_localizer.selected_input_key,
                }

                if evaluation.error_localizer.status == ErrorLocalizerStatus.FAILED:
                    response_data["result"]["error_localizer"]["error_message"] = (
                        evaluation.error_localizer.error_message
                    )

            if evaluation.status == EvaluationStatus.FAILED:
                response_data["result"]["error_message"] = evaluation.error_message
                if isinstance(evaluation.metadata, dict) and evaluation.metadata.get(
                    "denial"
                ):
                    response_data["result"]["denial"] = evaluation.metadata["denial"]
                error_code = _failure_code(evaluation.metadata)
                if error_code:
                    response_data["result"]["error_code"] = error_code

            if getattr(settings, "EVAL_RAN_ON_LABEL_ENABLED", True) is True:
                ran_on_model = stored_ran_on_model(evaluation.metadata)
                chosen_model = evaluation.model_name
                if ran_on_model is not None:
                    # Only an agent evaluation records a ran-on model, and its
                    # model is the one the agent evaluator was given. The sync
                    # path never records model_name.
                    chosen_model = chosen_model or evaluation.model
                response_data["result"]["model"] = chosen_model
                # The label compares with the model the agent evaluator was
                # given: a run_config model in the request can replace the
                # requested one, which the result still names.
                response_data["result"]["ran_on_label"] = ran_on_label(
                    ran_on_model, evaluation.model or chosen_model
                )

            return self._gm.success_response(response_data)

        except Evaluation.DoesNotExist:
            return self._gm.bad_request(get_error_message("EVALUATION_NOT_FOUND"))

        except Exception as e:
            logger.exception(f"Error in getting eval results: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVAL_RESULTS")
            )

    @validated_request(
        request_serializer=SDKStandaloneEvalV2RequestSerializer,
        responses={
            200: openapi.Response(
                "One entry per input, in order. A batch item refused as too "
                "large to grade is its own entry with status not_graded "
                "(a graded entry has no status) and error_code "
                "input_too_large_not_sent: output and eval_id null, runtime 0, "
                "and reason saying why. It was not sent to the model or "
                "charged, and the batch went on. When a step after grading "
                "and charging fails, the graded answer is still returned with "
                f"{SKIPPED_STEP_KEY} set to {SKIPPED_STEP_NOT_STORED} "
                "(eval_id null), "
                f"{SKIPPED_STEP_ERROR_LOCALIZATION_NOT_STARTED}, or "
                f"{SKIPPED_STEP_NOT_ATTACHED_TO_SPAN}. Read each entry's "
                "status and skipped_step.",
                SDKStandaloneEvalResponseSerializer,
            ),
            400: openapi.Response(
                "The evaluation could not be graded; code and message say why. "
                "A single input too large to grade has code "
                "input_too_large_not_sent and was not sent or charged. In a batch, "
                "items are graded in order and the batch stops at the first that "
                "fails for another reason: completed_results holds the earlier "
                "items' entries (graded ones were charged) and failed_index the "
                "item that failed, which was not charged. Later items were not "
                "run.",
                SDKEvaluationFailedResponseSerializer,
            ),
            402: openapi.Response(
                "Billing or usage limit. For a partial batch, resume at failed_index; "
                "completed_results have already executed and may be charged.",
                SDKAdmissionErrorResponseSerializer,
            ),
            429: openapi.Response(
                "Evaluation rate limit. No Retry-After is returned without a known "
                "reset time. For partial batches, retry only from failed_index.",
                SDKAdmissionErrorResponseSerializer,
            ),
            409: openapi.Response(
                "Idempotency-Key conflict: idempotency_in_progress (the first "
                "request is still running; retry later with the same key), "
                "idempotency_stale (the first request never finished; use a "
                "new key), idempotency_original_failed (the first request "
                "failed with a server error and will not run again under "
                "this key; use a new key), idempotency_key_reused (the key "
                "was used with a different body) or "
                "idempotency_replay_unavailable.",
                SDKErrorResponseSerializer,
            ),
            500: openapi.Response(
                "Unexpected server error. In a batch stopped before grading or "
                "charging an item, completed_results holds the earlier items' "
                "entries (graded ones were charged) and failed_index the item "
                "that failed; a first-item failure carries an empty list. "
                "Later items were not run.",
                SDKEvaluationServerErrorResponseSerializer,
            ),
            503: openapi.Response(
                "idempotency_unavailable or admission unavailable: nothing ran. "
                "Retry later with the same key; if that reports in progress or "
                "stale, a new key will work.",
                SDKAdmissionErrorResponseSerializer,
            ),
        },
        reject_unknown_fields=True,
        validation_error_response=sdk_validation_error_response,
        manual_parameters=[IDEMPOTENCY_HEADER_PARAMETER],
    )
    def post(self, request, *args, **kwargs):
        try:
            idempotency_key = read_idempotency_key(request)
        except InvalidIdempotencyKey as exc:
            return self._gm.custom_error_response(
                exc.status, exc.message, code=exc.code
            )
        if idempotency_key is None:
            return self._run_new_eval(request)

        organization = (
            getattr(request, "organization", None) or request.user.organization
        )
        organization_id = getattr(organization, "id", None)
        if organization_id is None:
            return unavailable_response(self._gm)

        # The key is scoped to the workspace too: a caller in another workspace
        # of the same org gets its own claim, never this workspace's results.
        workspace = getattr(request, "workspace", None)
        workspace_id = workspace_scope_id(workspace)
        validated = request.validated_data
        claim = EvalIdempotencyClaim(
            organization_id=str(organization_id),
            workspace_id=workspace_id,
            key=idempotency_key,
            body_hash=request_body_hash(validated, workspace_id),
            is_async=bool(validated.get("is_async", False)),
            expected_items=expected_item_count(validated.get("inputs") or {}),
        )
        # Claimed before any metering row or eval run.
        try:
            stored = claim.acquire()
        except IdempotencyUnavailable as exc:
            logger.warning("sdk_eval_idempotency_unavailable", reason=str(exc))
            return unavailable_response(self._gm)
        if stored is not None:
            # A replay never runs, meters or emits usage.
            try:
                return replay_response(self._gm, claim, stored, organization, workspace)
            except Exception as e:  # noqa: BLE001 - request boundary
                logger.error(
                    "sdk_eval_idempotency_replay_failed", error_type=type(e).__name__
                )
                return self._gm.internal_server_error_response(
                    get_error_message("FAILED_TO_RUN_STANDALONE_EVAL")
                )

        response = None
        try:
            response = self._run_new_eval(request, claim)
        finally:
            claim.finish(response)
        return response

    def _run_new_eval(self, request, claim=None):
        # The hooks are only passed when an Idempotency-Key is present, so the
        # no-key path makes the same calls as before.
        async_hook: dict[str, Any] = {}
        sync_hook: dict[str, Any] = {}
        if claim is not None:
            async_hook = {"on_evaluation_created": claim.record_created}
            sync_hook = {**async_hook, "on_charged": claim.record_charged}
        try:
            eval_name = request.validated_data["eval_name"]
            inputs = request.validated_data.get("inputs", {})
            span_id = request.validated_data.get("span_id", None)
            custom_eval_name = request.validated_data.get("custom_eval_name", None)
            trace_eval = request.validated_data.get("trace_eval", False)
            is_async = request.validated_data.get("is_async", False)
            error_localizer_enabled = request.validated_data.get(
                "error_localizer", False
            )
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            eval_config = {
                "eval_templates": eval_name,
                "inputs": inputs,
                "model_name": request.validated_data.get("model", None),
                "config": request.validated_data.get("config", {}),
            }

            serializer = StandaloneEvaluationsSerializer(
                data=eval_config, context={"request": request}
            )
            if not serializer.is_valid():
                return sdk_validation_error_response(serializer.errors)
            # The model the request names, or the one the serializer resolved
            # for an LLM judge sent without one.
            model = serializer.validated_data.get("model_name")

            eval_template = find_sdk_template(
                eval_name, organization, request.workspace
            )
            if claim is not None:
                claim.eval_template_id = str(eval_template.id)

            is_batched = serializer.validated_data["is_batched"]
            if is_batched:
                properties = get_mixpanel_properties(
                    user=request.user,
                    type=MixpanelTypes.OBSERVE.value,
                    model=model,
                    span_id=span_id,
                    eval=eval_template,
                    count=len(list(inputs.values())[0]),
                )
                track_mixpanel_event_in_background(
                    MixpanelEvents.EVAL_RUN_STARTED.value, properties
                )

            if is_async:
                result = _handle_async_eval(
                    eval_template=eval_template,
                    inputs=inputs,
                    model=model,
                    user=request.user,
                    workspace=request.workspace,
                    span_id=span_id,
                    custom_eval_name=custom_eval_name,
                    trace_eval=trace_eval,
                    is_batched=is_batched,
                    eval_config=serializer.validated_data.get("config", {}),
                    error_localizer_enabled=error_localizer_enabled,
                    **async_hook,
                )
                return self._gm.success_response(result)

            if is_batched:
                results = _run_batched_standalone_eval(
                    eval_template=eval_template,
                    inputs=inputs,
                    model=model,
                    user=request.user,
                    workspace=request.workspace,
                    organization=organization,
                    eval_config=serializer.validated_data.get("config", {}),
                    error_localizer_enabled=error_localizer_enabled,
                    trace_eval=trace_eval,
                    custom_eval_name=custom_eval_name,
                    span_id=span_id,
                    **sync_hook,
                )
                output_entries = [{"evaluations": results}]

            else:
                properties = get_mixpanel_properties(
                    user=request.user,
                    type=MixpanelTypes.OBSERVE.value,
                    model=model,
                    span_id=span_id,
                    eval=eval_template,
                    count=1,
                )
                track_mixpanel_event_in_background(
                    MixpanelEvents.EVAL_RUN_STARTED.value, properties
                )
                result = _run_standalone_eval(
                    eval_template=eval_template,
                    inputs=inputs,
                    model=model,
                    user=request.user,
                    workspace=request.workspace,
                    organization=organization,
                    eval_config=serializer.validated_data.get("config", {}),
                    error_localizer_enabled=error_localizer_enabled,
                    trace_eval=trace_eval,
                    custom_eval_name=custom_eval_name,
                    span_id=span_id,
                    **sync_hook,
                )
                output_entries = [{"evaluations": [result]}]

            properties = get_mixpanel_properties(
                user=request.user,
                type=MixpanelTypes.OBSERVE.value,
                model=model,
                span_id=span_id,
                eval=eval_template,
                count=len(output_entries[0].get("evaluations", [])),
            )
            track_mixpanel_event_in_background(
                MixpanelEvents.EVAL_RUN_COMPLETED.value, properties
            )

            return self._gm.success_response(output_entries)

        except StandaloneEvaluationError as e:
            from model_hub.utils.jev_templates import jev_error_response

            # A failed Jev run carries its typed code (JEV_MODEL_UNKNOWN,
            # JEV_KEY_INVALID, ...) and fixed text, not the generic "invalid".
            jev_error = jev_error_response(e)
            if jev_error is not None:
                return jev_error
            setup_error = code_eval_setup_error(e)
            if setup_error is not None:
                return code_eval_setup_error_response(setup_error)
            return self._gm.bad_request(str(e))

        except EvaluationDenied as denial:
            # A usage refusal (sdk.utils.evaluations.SDKUsageDenied answers with
            # the typed admission envelope), with completed_results and
            # failed_index when a batch was refused part way.
            logger.warning("sdk_evaluation_denied", code=denial.code)
            return denial.response(self._gm)

        except SDKAdmissionError as exc:
            return exc.to_response()

        except Exception as e:
            logger.exception(f"Error in running standalone eval: {str(e)}")
            response = self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RUN_STANDALONE_EVAL")
            )
            completed_results = getattr(e, "completed_results", None)
            if completed_results is not None:
                response.data.update(
                    completed_results=completed_results,
                    failed_index=getattr(e, "failed_index", None),
                )
                mark_batch_error(response)
            return response


class GetEvalsView(APIView):
    _gm = GeneralMethods()
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = (JSONParser,)

    @swagger_auto_schema(
        responses={
            200: SDKGetEvalsResponseSerializer,
            500: SDKErrorResponseSerializer,
        }
    )
    def get(self, request, *args, **kwargs):
        try:
            # Filter to show only system evals and user's organization evals
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )
            evals = EvalTemplate.no_workspace_objects.filter(
                sdk_templates_q(organization, request.workspace)
            ).values(
                "id",
                "name",
                "description",
                "eval_id",
                "eval_tags",
                "config",
                "criteria",
                "choices",
                "multi_choice",
                "owner",
            )

            eval_list = [
                {
                    "id": str(eval["id"]),
                    "name": eval["name"],
                    "description": eval["description"],
                    "eval_id": eval["eval_id"],
                    "eval_tags": eval["eval_tags"],
                    "config": eval["config"],
                    "criteria": eval["criteria"],
                    "choices": eval["choices"],
                    "multi_choice": eval["multi_choice"],
                    "owner": eval["owner"],
                }
                for eval in evals
            ]

            return self._gm.success_response(eval_list)
        except Exception as e:
            logger.exception(f"Error in getting evals: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVALS")
            )


class ConfigureEvaluationsView(APIView):
    _gm = GeneralMethods()
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = (JSONParser,)

    @validated_request(
        request_serializer=ConfigureEvaluationsRequestSerializer,
        responses={
            200: SDKConfigureEvaluationsResponseSerializer,
            400: SDKErrorResponseSerializer,
            500: SDKErrorResponseSerializer,
            503: SDKAdmissionErrorResponseSerializer,
        },
        validation_error_response=sdk_validation_error_response,
        serializer_context=lambda request: {"request": request},
    )
    def post(self, request, *args, **kwargs):
        try:
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )
            eval_config = request.validated_data.get("eval_config")
            platform = request.validated_data.get("platform")
            custom_eval_name = request.validated_data.get("custom_eval_name")

            credentials = request.data.copy()
            credentials.pop("eval_config", None)
            credentials.pop("platform", None)
            credentials.pop("custom_eval_name", None)

            serializer = ConfigureEvaluationsSerializer(
                data=eval_config, context={"request": request}
            )
            if not serializer.is_valid():
                return sdk_validation_error_response(serializer.errors)

            # The template the request check accepted, by the same lookup.
            eval_templates = serializer.validated_data.get("eval_templates")
            try:
                eval_template = find_sdk_template(
                    eval_templates, user_organization, request.workspace
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.bad_request(
                    f"Evaluation template with name :{eval_templates} not found."
                )
            from model_hub.utils.jev_templates import validate_jev_binding

            # Rejected here, as the dataset run path does, rather than
            # accepted and then failed by the background run.
            jev_error = validate_jev_binding(
                eval_template,
                model=serializer.validated_data.get("model_name"),
                runtime_config=serializer.validated_data.get("config", {}),
            )
            if jev_error is not None:
                return jev_error

            # An evaluation this deployment will not run is refused here, with its
            # sentence, rather than accepted and then failed by the background run.
            from agentic_eval.core_evals.fi_utils.custom_code_pause import (
                refuse_paused_custom_code_template,
            )
            from agentic_eval.core_evals.fi_utils.exceptions import (
                CodeEvalSetupError,
            )

            try:
                refuse_paused_custom_code_template(eval_template)
            except CodeEvalSetupError as refused:
                return code_eval_setup_error_response(refused)

            ExternalEvalConfig.objects.create(
                organization=user_organization,
                eval_template=eval_template,
                name=custom_eval_name,
                config=serializer.validated_data.get("config", {}),
                mapping=serializer.validated_data.get("inputs", {}),
                model=serializer.validated_data.get("model_name"),
                platform=platform,
                credentials=credentials,
                status=StatusChoices.PENDING,
            )

            return self._gm.success_response({"message": "Configuration is valid."})

        except ValidationError as e:
            return self._gm.bad_request(e.message_dict)

        except Exception as e:
            logger.exception(f"Error in configuring evaluations: {str(e)}")
            return self._gm.internal_server_error_response(
                "Failed to configure evaluations."
            )
