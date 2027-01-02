import time
import uuid
from typing import Any

import structlog
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from accounts.models import User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.scope_selection import explicit_scope_id
from agentic_eval.core.llm.protect_deadline import (
    ProtectDeadline,
    positive_timeout_seconds,
)
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_utils.exceptions import (
    EVAL_MODEL_NOT_ANSWERING,
    UpstreamUnavailableError,
    UpstreamWithoutModelError,
)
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
from model_hub.utils.eval_template_visibility import visible_eval_template_q
from model_hub.utils.remote_address import (
    config_for_reader,
    reads_full_addresses,
    shortened_config,
)
from sdk.serializers.contracts import (
    ConfigureEvaluationsRequestSerializer,
    SDKConfigureEvaluationsResponseSerializer,
    SDKErrorResponseSerializer,
    SDKEvalTemplateResponseSerializer,
    SDKEvaluationDenialResponseSerializer,
    SDKEvaluationFailedResponseSerializer,
    SDKEvaluationServerErrorResponseSerializer,
    SDKGetEvalsResponseSerializer,
    SDKStandaloneEvalRequestSerializer,
    SDKStandaloneEvalResponseSerializer,
    SDKStandaloneEvalV2QuerySerializer,
    SDKStandaloneEvalV2RequestSerializer,
    SDKStandaloneEvalV2ResponseSerializer,
)
from sdk.serializers.evaluations import ConfigureEvaluationsSerializer
from sdk.utils.api_errors import sdk_validation_error_response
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
    StandaloneEvalRequestError,
    StandaloneEvalTimeoutError,
    StandaloneEvaluationError,
    _run_batched_standalone_eval,
    _run_protect,
    _run_standalone_eval,
    _validate_protect_standalone_template,
    stored_ran_on_model,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.drf_hardening import SafeJSONParser as JSONParser
from tfc.utils.error_codes import get_error_message
from tfc.utils.evaluation_denials import EvaluationDenied
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.safe_traceback import sanitized_exception_traceback
from tracer.models.external_eval_config import (
    ExternalEvalConfig,
    StatusChoices,
)
from tracer.utils.parsers import EvalSafeJSONParser

logger = structlog.get_logger(__name__)

# Upper bound on eval_ids in one POST /sdk/api/v1/eval/ request. Each eval runs
# (and is billed) sequentially inside the request.
MAX_STANDALONE_EVALS_PER_REQUEST = 20


def _eval_request_timeout_seconds() -> float:
    # Keep headroom below the proxy timeout even for an oversized override.
    seconds = positive_timeout_seconds("SDK_EVAL_REQUEST_TIMEOUT_SECONDS", 240.0)
    return min(seconds, 270.0)


# Optional upper bound on synchronous batch size for POST /sdk/api/v1/new-eval/.
# Off by default: released SDKs send a whole batch in one synchronous request and
# do not split it, so a default cap would refuse batches that ran before. Set
# settings.SDK_NEW_EVAL_MAX_SYNC_BATCH_SIZE to a positive int to enable it.
MAX_SYNC_NEW_EVAL_BATCH_SIZE: int | None = None

# Optional wall-clock budget (seconds) for a synchronous batched new-eval call.
# Off by default, for the same reason as the batch cap. When set through
# settings.SDK_NEW_EVAL_SYNC_TIMEOUT_SECONDS, it is checked only between items:
# once it is spent the next item is not started and the response carries the
# completed items. A started item always finishes, so a charged result is never
# turned into a timeout.
DEFAULT_SYNC_NEW_EVAL_TIMEOUT_SECONDS: float | None = None

# Threshold (ms) above which structured timing logs flag slow_tail=True.
DEFAULT_SLOW_SYNC_NEW_EVAL_LOG_MS = 10_000.0


def _sync_new_eval_max_batch_size() -> int | None:
    raw = getattr(
        settings, "SDK_NEW_EVAL_MAX_SYNC_BATCH_SIZE", MAX_SYNC_NEW_EVAL_BATCH_SIZE
    )
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return MAX_SYNC_NEW_EVAL_BATCH_SIZE
    return value if value > 0 else None


def _sync_new_eval_timeout_seconds() -> float | None:
    raw = getattr(
        settings,
        "SDK_NEW_EVAL_SYNC_TIMEOUT_SECONDS",
        DEFAULT_SYNC_NEW_EVAL_TIMEOUT_SECONDS,
    )
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_SYNC_NEW_EVAL_TIMEOUT_SECONDS
    return value if value > 0 else None


def _slow_sync_new_eval_log_ms() -> float:
    raw = getattr(
        settings, "SDK_NEW_EVAL_SLOW_LOG_MS", DEFAULT_SLOW_SYNC_NEW_EVAL_LOG_MS
    )
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_SLOW_SYNC_NEW_EVAL_LOG_MS
    return value if value >= 0 else DEFAULT_SLOW_SYNC_NEW_EVAL_LOG_MS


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
            raw_workspace = getattr(request, "workspace", None)
            user = User.objects.filter(pk=request.user.pk, is_active=True).first()
            organization_pk: Any = getattr(organization, "pk", None)
            if (
                user is None
                or organization_pk is None
                or not OrganizationMembership.no_workspace_objects.filter(
                    user=user,
                    organization_id=organization_pk,
                    is_active=True,
                ).exists()
            ):
                raise EvalTemplate.DoesNotExist

            resolved_workspace: Workspace | None = None
            if raw_workspace is not None:
                workspace_pk: Any = getattr(raw_workspace, "pk", None)
                candidate = Workspace.no_workspace_objects.filter(
                    pk=workspace_pk,
                    organization_id=organization_pk,
                    is_active=True,
                ).first()
                if candidate is None or not user.can_access_workspace(candidate):
                    raise EvalTemplate.DoesNotExist
                resolved_workspace = candidate

            template = EvalTemplate.no_workspace_objects.filter(
                visible_eval_template_q(organization_pk, resolved_workspace),
                deleted=False,
            ).get(eval_id=eval_id)
            return self._gm.success_response(
                {
                    "id": template.id,
                    "name": template.name,
                    "description": template.description,
                    "organization": template.organization_id,
                    "owner": template.owner,
                    "eval_tags": template.eval_tags,
                    "config": config_for_reader(template.config, request),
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


class StandaloneEvalView(APIView):
    _gm = GeneralMethods()
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = (EvalSafeJSONParser,)

    @validated_request(
        request_serializer=SDKStandaloneEvalRequestSerializer,
        responses={
            200: SDKStandaloneEvalResponseSerializer,
            400: SDKErrorResponseSerializer,
            402: openapi.Response(
                "Billing or usage limit. For a partial batch, resume at failed_index; "
                "completed_results have already executed and may be charged.",
                SDKEvaluationDenialResponseSerializer,
            ),
            429: openapi.Response(
                "Evaluation rate limit. The response includes the blocking window, "
                "limit and reset_at when known. Retry-After is sent only for a "
                "verified wait of at most 60 seconds on a minute or hour limit, "
                "without completed batch items. "
                "For partial batches, retry only from failed_index.",
                SDKEvaluationDenialResponseSerializer,
            ),
            500: SDKErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        validation_error_response=sdk_validation_error_response,
    )
    def post(self, request, *args, **kwargs):
        try:
            request_deadline = time.monotonic() + _eval_request_timeout_seconds()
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

            # Every key in config is an eval_id; the gateway guardrail sends all
            # of its configured eval_ids in one request and blocks if any of the
            # returned evaluations failed, so each one must run.
            if len(config) > MAX_STANDALONE_EVALS_PER_REQUEST:
                return self._gm.bad_request(
                    f"Too many eval_ids in config: {len(config)}. "
                    f"At most {MAX_STANDALONE_EVALS_PER_REQUEST} are allowed."
                )
            requested_evals: list[tuple[int, Any]] = []
            for key, value in config.items():
                try:
                    eval_id = int(key)
                except (TypeError, ValueError):
                    return self._gm.bad_request(
                        f"Invalid eval_id: {key}. Must be a numeric value."
                    )
                if any(eval_id == seen for seen, _ in requested_evals):
                    return self._gm.bad_request(f"Duplicate eval_id: {key}.")
                requested_evals.append((eval_id, value))

            # Resolve every template before running any eval, so an unknown or
            # ambiguous eval_id fails the request before earlier evals have run
            # and been billed. Only built-in templates and those of the request's
            # workspace count: a template saved elsewhere is unknown here, and one
            # that shares an eval_id with a visible template does not make it
            # ambiguous.
            requested_ids = [eval_id for eval_id, _ in requested_evals]
            organization = getattr(request, "organization", None)
            visible_q = visible_eval_template_q(
                getattr(organization, "id", None),
                getattr(request, "workspace", None),
            )
            template_counts = dict(
                EvalTemplate.no_workspace_objects.filter(
                    visible_q, eval_id__in=requested_ids
                )
                .values("eval_id")
                .annotate(n=Count("id"))
                .values_list("eval_id", "n")
            )
            unresolved = [i for i in requested_ids if template_counts.get(i) != 1]
            if unresolved:
                return self._gm.bad_request(
                    "Unknown or ambiguous eval_id: "
                    + ", ".join(str(i) for i in unresolved)
                    + "."
                )

            from tfc.ee_gates import turing_oss_gate_response

            protect_kind = "protect_flash" if protect_flash else "protect"
            gate_response = turing_oss_gate_response(protect_kind)
            if gate_response is not None:
                return gate_response

            # The rows checked here are the rows that run.
            templates = {
                requested_id: EvalTemplate.no_workspace_objects.get(
                    visible_q, eval_id=requested_id
                )
                for requested_id in requested_ids
            }

            # Refuse a rule Protect has no model for before any other rule of the
            # request has run and been billed. A single rule is refused by its
            # own run.
            if len(requested_evals) > 1:
                for template in templates.values():
                    _validate_protect_standalone_template(
                        template,
                        protect_kind,
                        inputs={"call_type": protect_kind},
                        organization=organization,
                    )

            output_entries = [{"evaluations": []}]
            # A guardrail needs every verdict. Never return an incomplete list.
            for eval_id, eval_config in requested_evals:
                if time.monotonic() >= request_deadline:
                    raise UpstreamUnavailableError("Evaluation request timed out")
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
                    eval_config,
                    protect_flash,
                    eval_id,
                    request.user,
                    sdk_uuid,
                    workspace=request.workspace,
                    eval_template=templates[eval_id],
                    deadline=ProtectDeadline.for_check(request_deadline),
                    # The same on every attempt of one gateway check.
                    guardrail_check_id=(getattr(request, "headers", None) or {}).get(
                        "X-Guardrail-Check-Id"
                    ),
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

            # A local check may finish late without raising a gateway timeout.
            if time.monotonic() >= request_deadline:
                raise UpstreamUnavailableError("Evaluation request timed out")
            logger.info("Successfully completed all evaluations")
            return self._gm.success_response(output_entries)

        except EvaluationDenied as denial:
            logger.warning("sdk_evaluation_denied", code=denial.code)
            return denial.response(self._gm)
        except UpstreamUnavailableError as e:
            # An exhausted request budget and a gateway outage are both retryable; a
            # model that the gateway does not have is not.
            logger.warning(
                "sdk_protect_upstream_unavailable",
                eval_id=eval_id,
                model_set_up=not isinstance(e, UpstreamWithoutModelError),
            )
            # The sentence of this route, unless the check knows more.
            told = e.told
            if told == EVAL_MODEL_NOT_ANSWERING:
                told = get_error_message("PROTECT_UPSTREAM_UNAVAILABLE")
            return self._gm.custom_error_response(
                503,
                told,
                code="service_unavailable",
            )
        except StandaloneEvaluationError as e:
            unsupported = _unsupported_protect_rule(e)
            if unsupported is not None:
                # A rule Protect has no model for is the caller's error, not an
                # outage: reject it with no verdict rather than return a 500.
                logger.warning("sdk_protect_rule_unsupported")
                return self._gm.bad_request(str(unsupported))
            logger.error(
                "sdk_standalone_eval_failed",
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RUN_STANDALONE_EVAL")
            )
        except Exception as e:  # noqa: BLE001 - request boundary; fixed 500, class only
            # The judge's text can quote a provider's reply: log the class only.
            logger.error(
                "sdk_standalone_eval_failed",
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RUN_STANDALONE_EVAL")
            )


def _standalone_error_response(gm, error):
    """The 400 for an evaluation that could not be graded.

    A failed Jev run keeps its typed code and fixed text; the agent evaluator's
    refusal of an input too large to grade carries its own code; anything else
    is a plain 400 with the fixed reason for the failed run, never the judge's
    own text (an input the caller can fix keeps its text). A batch stops at such
    an item (a refused one is its own entry instead), and the body also gains
    the earlier items' entries and the failed item's index.
    """
    from model_hub.utils.jev_templates import jev_error_response
    from model_hub.views.utils.evals import failed_evaluation_reason

    refusal = input_too_large_refusal(error)
    unsupported = _unsupported_protect_rule(error)
    if unsupported is not None:
        response = gm.bad_request(str(unsupported))
    elif refusal is not None:
        response = Response(
            build_error_envelope(str(refusal), code=INPUT_TOO_LARGE_NOT_SENT),
            status=400,
        )
    else:
        # A failed Jev run carries its typed code (JEV_MODEL_UNKNOWN,
        # JEV_KEY_INVALID, ...) and fixed text, not the generic "invalid".
        # The run's error is the first argument; an input check's message is
        # the backend's own text and is passed as a string.
        failure = error.args[0] if error.args else None
        response = jev_error_response(error) or gm.bad_request(
            failed_evaluation_reason(failure)
            if isinstance(failure, BaseException)
            else str(error)
        )
    if error.completed_results is not None:
        response.data.update(
            completed_results=error.completed_results,
            failed_index=error.failed_index,
        )
        mark_batch_error(response)
    return response


# Only composite polls need a separate read for the raw result data.
_POLL_RESULT_FIELDS = (
    "id",
    "status",
    "input_data",
    "reason",
    "runtime",
    "model",
    "model_name",
    "output_type",
    "value",
    "error_message",
    "metadata",
    "error_localizer_enabled",
    "eval_template",
    "eval_template__name",
    "eval_template__template_type",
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


def _is_unpinned_api_key_workspace(request) -> bool:
    """Whether ``request`` authenticated with a workspace-less API key and no
    explicit workspace selector, so ``request.workspace`` came from the user's
    mutable workspace preference."""
    key = getattr(request, "org_api_key", None)
    if key is None or getattr(key, "workspace_id", None) is not None:
        return False
    selected = explicit_scope_id(
        request, "workspace", bound_id=None, bound_route_only=True
    )
    return selected is None


def _unsupported_protect_rule(error):
    """Return the UnsupportedProtectRule a Protect run was rejected with, if any.

    _run_protect wraps the engine's exception as the first argument of
    StandaloneEvaluationError; only that direct cause counts.
    """
    try:
        from ee.protect.helper import UnsupportedProtectRule
    except ImportError:
        return None
    cause = error.args[0] if error.args else None
    return cause if isinstance(cause, UnsupportedProtectRule) else None


class StandaloneEvalView_v2(APIView):
    _gm = GeneralMethods()
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = (EvalSafeJSONParser,)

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

    @staticmethod
    def _resolve_poll_scope(request) -> tuple[Any, Workspace] | None:
        """Resolve an authenticated, active, caller-accessible workspace for polling.

        Reads the scope bound by authentication rather than the thread-local
        workspace context or the legacy ``User.organization`` fallback.
        """
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        organization_pk: Any = getattr(organization, "pk", None)
        workspace_pk: Any = getattr(workspace, "pk", None)
        user_pk: Any = getattr(getattr(request, "user", None), "pk", None)
        if organization_pk is None or workspace_pk is None or user_pk is None:
            return None
        user = User.objects.filter(pk=user_pk, is_active=True).first()
        resolved_workspace = (
            Workspace.no_workspace_objects.select_related("organization")
            .filter(
                pk=workspace_pk,
                organization_id=organization_pk,
                is_active=True,
            )
            .first()
        )
        if (
            user is None
            or resolved_workspace is None
            or not user.can_access_workspace(resolved_workspace)
        ):
            return None
        return organization_pk, resolved_workspace

    def _poll(self, request):
        try:
            scope = self._resolve_poll_scope(request)
            if scope is None:
                return self._gm.forbidden_response(
                    "Workspace access is required to read evaluation results."
                )
            organization_pk, workspace = scope
            workspace_scope = Q(workspace=workspace)
            if workspace.is_default:
                # Default workspaces also see other default-workspace rows and
                # legacy org-level rows without a workspace.
                workspace_scope |= Q(
                    workspace__is_default=True,
                    workspace__organization_id=organization_pk,
                ) | Q(
                    workspace__isnull=True,
                    organization_id=organization_pk,
                )
            rows = Evaluation.no_workspace_objects.filter(
                workspace_scope,
                id=request.validated_query_data["eval_id"],
                organization_id=organization_pk,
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
                    # Older failed/denied rows have no runtime. The shipped
                    # Python SDK accepts zero, but cannot parse explicit null.
                    "runtime": (
                        evaluation.runtime if evaluation.runtime is not None else 0
                    ),
                    "model": evaluation.model_name,
                    "output_type": evaluation.output_type,
                    "value": evaluation.value,
                    "error_localizer_enabled": evaluation.error_localizer_enabled,
                },
            }
            if evaluation.eval_template.template_type == "composite":
                data = rows.values_list("data", flat=True).get()
                if isinstance(data, dict) and "children" in data:
                    response_data["result"]["data"] = data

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
                SDKEvaluationDenialResponseSerializer,
            ),
            429: openapi.Response(
                "Evaluation rate limit. The response includes the blocking window, "
                "limit and reset_at when known. Retry-After is sent only for a "
                "verified wait of at most 60 seconds on a minute or hour limit, "
                "without completed batch items. "
                "For partial batches, retry only from failed_index.",
                SDKEvaluationDenialResponseSerializer,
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
                "idempotency_unavailable: the Idempotency-Key could not be "
                "checked, so nothing ran. Retry later with the same key; if "
                "that reports in progress or stale, a new key will work.",
                SDKErrorResponseSerializer,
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
        organization = (
            getattr(request, "organization", None) or request.user.organization
        )
        if idempotency_key is None:
            return self._run_new_eval(request, organization)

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
            response = self._run_new_eval(request, organization, claim)
        finally:
            claim.finish(response)
        return response

    def _run_new_eval(self, request, organization, claim=None):
        # The hooks are only passed when an Idempotency-Key is present, so the
        # no-key path makes the same calls as before.
        started_at = time.monotonic()
        timing_eval_name: Any = None
        timing_template_id: str | None = None
        timing_model: Any = None
        timing_is_batched = False
        timing_is_async = False
        timing_batch_size = 1
        timing_outcome = "error"
        async_hook: dict[str, Any] = {}
        sync_hook: dict[str, Any] = {}
        if claim is not None:
            async_hook = {"on_evaluation_created": claim.record_created}
            sync_hook = {**async_hook, "on_charged": claim.record_charged}
        try:
            eval_name = request.validated_data["eval_name"]
            inputs = request.validated_data.get("inputs", {})
            model = request.validated_data.get("model", None)
            span_id = request.validated_data.get("span_id", None)
            custom_eval_name = request.validated_data.get("custom_eval_name", None)
            trace_eval = request.validated_data.get("trace_eval", False)
            is_async = request.validated_data.get("is_async", False)
            error_localizer_enabled = request.validated_data.get(
                "error_localizer", False
            )
            timing_eval_name = eval_name
            timing_model = model
            timing_is_async = bool(is_async)
            if trace_eval and _is_unpinned_api_key_workspace(request):
                async_hook["workspace_unpinned"] = True
                sync_hook["workspace_unpinned"] = True

            eval_config = {
                "eval_templates": eval_name,
                "inputs": inputs,
                "model_name": model,
                "config": request.validated_data.get("config", {}),
            }

            # Resolve the template here, before the serializer, so an unknown
            # or ambiguous name maps to a typed 400. The serializer receives
            # the resolved row in its context and does not look it up again.
            try:
                eval_template = EvalTemplate.no_workspace_objects.get(
                    visible_eval_template_q(
                        getattr(organization, "id", None),
                        getattr(request, "workspace", None),
                    ),
                    name=eval_name,
                    deleted=False,
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.custom_error_response(
                    400, "Evaluation template not found.", code="eval_not_found"
                )
            except EvalTemplate.MultipleObjectsReturned:
                logger.warning("sdk_eval_template_ambiguous", eval_name=eval_name)
                return self._gm.custom_error_response(
                    400,
                    "More than one evaluation template matches this name.",
                    code="eval_ambiguous",
                )

            timing_template_id = str(eval_template.id)

            serializer = ConfigureEvaluationsSerializer(
                data=eval_config,
                context={"request": request, "eval_template": eval_template},
            )
            if not serializer.is_valid():
                return sdk_validation_error_response(serializer.errors)

            from tfc.ee_gates import turing_oss_gate_for_template

            gate_response = turing_oss_gate_for_template(
                model,
                template_id=eval_template.id,
                eval_type=getattr(eval_template, "eval_type", None),
            )
            if gate_response is not None:
                return gate_response

            _validate_protect_standalone_template(
                eval_template,
                model,
                serializer.validated_data.get("config", {}),
                organization=organization,
            )

            if claim is not None:
                claim.eval_template_id = str(eval_template.id)

            is_batched = False
            if inputs and isinstance(list(inputs.values())[0], list):
                is_batched = True
                timing_is_batched = True
                list_lengths = {
                    len(val) for val in inputs.values() if isinstance(val, list)
                }
                if len(list_lengths) > 1:
                    return self._gm.custom_error_response(
                        400,
                        "All batched input lists must have the same length.",
                        code="invalid_batch_inputs",
                    )
                batch_size = next(iter(list_lengths), 0)
                timing_batch_size = batch_size
                if batch_size == 0:
                    return self._gm.custom_error_response(
                        400,
                        "Batched input lists must contain at least one item.",
                        code="invalid_batch_inputs",
                    )
                if not is_async:
                    max_sync_batch = _sync_new_eval_max_batch_size()
                    if max_sync_batch is not None and batch_size > max_sync_batch:
                        return self._gm.custom_error_response(
                            400,
                            f"Synchronous batch size {batch_size} exceeds maximum "
                            f"allowed ({max_sync_batch}). Reduce the batch size or "
                            "set is_async=true.",
                            code="sync_batch_size_exceeded",
                        )
                properties = get_mixpanel_properties(
                    user=request.user,
                    type=MixpanelTypes.OBSERVE.value,
                    model=model,
                    span_id=span_id,
                    eval=eval_template,
                    count=batch_size,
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
                timing_outcome = "ok"
                return self._gm.success_response(result)

            if is_batched:
                batch_kwargs: dict[str, Any] = dict(sync_hook)
                sync_timeout = _sync_new_eval_timeout_seconds()
                if sync_timeout is not None:
                    batch_kwargs["timeout_seconds"] = sync_timeout
                results = _run_batched_standalone_eval(
                    eval_template=eval_template,
                    inputs=inputs,
                    model=model,
                    user=request.user,
                    organization=organization,
                    workspace=request.workspace,
                    eval_config=serializer.validated_data.get("config", {}),
                    error_localizer_enabled=error_localizer_enabled,
                    trace_eval=trace_eval,
                    custom_eval_name=custom_eval_name,
                    span_id=span_id,
                    **batch_kwargs,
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
                    organization=organization,
                    workspace=request.workspace,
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

            timing_outcome = "ok"
            return self._gm.success_response(output_entries)

        except StandaloneEvaluationError as e:
            return _standalone_error_response(self._gm, e)

        except StandaloneEvalRequestError as e:
            # Typed refusal or configuration error from outside the engine
            # run: fixed code and generic message only. A batch stopped here
            # keeps the earlier items' entries and the failed item's index.
            if isinstance(e, StandaloneEvalTimeoutError):
                timing_outcome = "timeout"
            logger.warning("sdk_standalone_eval_request_error", code=e.code)
            response = self._gm.custom_error_response(
                e.status_code, e.message, code=e.code
            )
            completed_results = getattr(e, "completed_results", None)
            if completed_results is not None:
                response.data.update(
                    completed_results=completed_results,
                    failed_index=getattr(e, "failed_index", None),
                )
                mark_batch_error(response)
            return response

        except EvaluationDenied as denial:
            timing_outcome = "denied"
            logger.warning("sdk_evaluation_denied", code=denial.code)
            return denial.response(self._gm)
        except Exception as e:  # noqa: BLE001 - request boundary; fixed 500, class only
            logger.error(
                "sdk_standalone_eval_failed",
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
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
        finally:
            duration_ms = round((time.monotonic() - started_at) * 1000.0, 2)
            slow_tail = (
                not timing_is_async and duration_ms >= _slow_sync_new_eval_log_ms()
            )
            log_fn = logger.warning if slow_tail else logger.info
            log_fn(
                "sdk_new_eval_timing",
                eval_template_id=timing_template_id,
                eval_name=timing_eval_name,
                model=timing_model,
                is_batched=timing_is_batched,
                is_async=timing_is_async,
                batch_size=timing_batch_size,
                duration_ms=duration_ms,
                outcome=timing_outcome,
                slow_tail=slow_tail,
            )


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
            # Show built-in system templates plus templates visible in the
            # request's active organization and workspace scope.
            organization = getattr(request, "organization", None)
            evals = EvalTemplate.no_workspace_objects.filter(
                visible_eval_template_q(
                    getattr(organization, "id", None),
                    getattr(request, "workspace", None),
                ),
                deleted=False,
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

            full = reads_full_addresses(request)
            eval_list = [
                {
                    "id": str(eval["id"]),
                    "name": eval["name"],
                    "description": eval["description"],
                    "eval_id": eval["eval_id"],
                    "eval_tags": eval["eval_tags"],
                    "config": (
                        eval["config"] if full else shortened_config(eval["config"])
                    ),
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

            raw_credentials = request.data.copy()
            raw_credentials.pop("eval_config", None)
            raw_credentials.pop("platform", None)
            raw_credentials.pop("custom_eval_name", None)
            credentials = ExternalEvalConfig.filter_allowed_credentials(
                platform, raw_credentials
            )

            serializer = ConfigureEvaluationsSerializer(
                data=eval_config, context={"request": request}
            )
            if not serializer.is_valid():
                return sdk_validation_error_response(serializer.errors)

            # The row the serializer validated, not a second lookup by name.
            eval_template = serializer.eval_template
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

            ExternalEvalConfig.objects.create(
                organization=user_organization,
                workspace=getattr(request, "workspace", None),
                eval_template=eval_template,
                name=custom_eval_name or eval_template.name,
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
