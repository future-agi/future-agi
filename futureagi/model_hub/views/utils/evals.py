import copy
import json
import re
import time
import uuid
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import structlog
from django.db import OperationalError, close_old_connections

from accounts.models.organization import Organization
from agentic_eval.core.embeddings.serving_client import ServingUnavailableError
from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalSetupError,
    CodeEvalUserScriptError,
    MediaNotAccessibleError,
)
from agentic_eval.core_evals.fi_utils.token_count_helper import (
    cost_is_unknown,
)
from agentic_eval.core_evals.run_prompt.litellm_models import (
    MissingProviderKeyError,
    UnavailableModelError,
)
from evaluations.api_call_log import (
    record_eval_call_error,
    without_a_knowledge_base,
)
from evaluations.constants import FUTUREAGI_EVAL_TYPES
from evaluations.engine.billing import (
    OWN_KEY_EVENT_PROPERTIES,
    eval_llm_cost,
    paid_with_own_key,
)
from evaluations.engine.formatting import MissingEvalResult, extract_raw_result
from evaluations.usage_step import (
    UsageStep,
    activity_workflow_run,
    error_localizer_step,
    step_event_id,
    usage_event_id_kwargs,
)
from model_hub.models.choices import ModelChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.services.ground_truth_service import GroundTruthService
from model_hub.services.provider_key_auth import ProviderKeyRejectedError
from model_hub.utils.eval_call_context_cleaning import without_call_context_urls
from model_hub.utils.eval_input_validation import (
    EvalConfigError,
    validate_eval_configuration,
)
from model_hub.utils.eval_metadata import (
    EvaluationMetadataUnavailable,
    read_evaluation_column_types,
    read_evaluation_workspace,
)
from model_hub.utils.eval_usage_log_config import merge_under_server_fields
from model_hub.utils.function_eval_params import inputs_kept_over_params
from model_hub.views.eval_runner import (
    EvaluationRunner,
    _extract_column_id_and_path,
    process_mapping,
)
from sdk.utils.helpers import (
    _emit_jev_usage_billed,
    _get_api_call_type,
    _get_billing_event_type,
    _reconcile_turing_api_call_type,
    template_runs_code,
)
from tfc.constants.api_calls import APICallStatusChoices
from tfc.middleware.workspace_context import get_current_organization
from tfc.temporal import temporal_activity
from tfc.utils.evaluation_denials import (
    EvaluationDenied,
    raise_if_rate_limited,
    record_usage_limit_denial,
)
from tfc.utils.safe_traceback import sanitized_exception_traceback

logger = structlog.get_logger(__name__)

# The key of an eval playground log's config naming the simulation call the
# run was checked against (``run_eval_func``'s ``playground_call_id``).
PLAYGROUND_CALL_ID_LOG_KEY = "playground_call_id"

# The reason a failed run records when it failed for any reason other than a
# setup error below. The judge runner's exception text can quote a provider's
# reply, so it is never recorded or logged; the log names the error class.
EVALUATION_FAILED_REASON = "Evaluation could not be completed. Please retry."

try:
    from ee.evals.llm.agent_evaluator.evaluator import ManagedGatewayRequiredError
except ImportError:
    ManagedGatewayRequiredError = None  # type: ignore[assignment,misc]

# Setup errors whose text is always the backend's own and says what to change
# (the views show it as it is), so a failed run records that text.
_SETUP_ERRORS: tuple[type[BaseException], ...] = (
    EvalConfigError,
    CodeEvalSetupError,
    UnavailableModelError,
    MissingProviderKeyError,
    ProviderKeyRejectedError,
    ServingUnavailableError,
    MediaNotAccessibleError,
    *(
        (ManagedGatewayRequiredError,)
        if ManagedGatewayRequiredError is not None
        else ()
    ),
)

# The agent evaluator refuses a mapping that lacks a required input with a
# ValueError in exactly this shape. It names only the template's and the
# mapping's keys, never their values, and says what to change, so a failed run
# records it. Only a whole message of this shape counts, and every key in it
# must be a plain identifier.
_INPUT_KEY = r"[A-Za-z_][A-Za-z0-9_]*"
_INPUT_KEY_LIST = rf"\[(?:'{_INPUT_KEY}'(?:, '{_INPUT_KEY}')*)?\]"
MISSING_INPUT_MESSAGE = re.compile(
    rf"Missing required input\(s\) for eval: {_INPUT_KEY}(?:, {_INPUT_KEY})*\. "
    rf"Required keys: {_INPUT_KEY_LIST}\. Optional keys: {_INPUT_KEY_LIST}\. "
    rf"Mapped inputs: {_INPUT_KEY_LIST}\. Map each missing key to a field "
    r"in this evaluator's variable mapping\."
)
MISSING_KWARG_KEY_MESSAGE = re.compile(
    rf"Missing required key in kwargs:\s*({_INPUT_KEY})"
)

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None


def _judge_gave_no_answer(error: BaseException) -> bool:
    """Whether a run failed because nobody answered for its model, whatever the
    evaluator made of the lost connection or the timeout."""
    from agentic_eval.core.llm.completion_result import is_model_unreachable

    code = getattr(error, "code", None)
    if code == "upstream_unavailable":
        return True
    # Any other code of the agent evaluator says that its judge did answer.
    answered = isinstance(error, ValueError) and code not in (None, "upstream_error")
    return not answered and is_model_unreachable(error)


def failed_evaluation_reason(error: BaseException) -> str:
    """The reason recorded for a run that failed with ``error``.

    A failed Jev run gets its fixed text, and a setup error, a missing input or
    a model that did not answer its own text; any other failure gets
    ``EVALUATION_FAILED_REASON``, never its own text.
    """
    from agentic_eval.core_evals.fi_utils.exceptions import (
        EVAL_MODEL_AT_ITS_LIMIT,
        EVAL_MODEL_NOT_ANSWERING,
        UpstreamUnavailableError,
    )
    from tfc.ee_gates import jev_error_message

    jev_message = jev_error_message(error)
    if jev_message is not None:
        return jev_message
    if isinstance(error, CodeEvalUserScriptError):
        return error.public_message
    if isinstance(error, _SETUP_ERRORS):
        return str(error)
    if isinstance(error, ProviderRequestRefusalError):
        return str(error)
    if isinstance(error, UpstreamUnavailableError):
        return error.told
    if _judge_gave_no_answer(error):
        return EVAL_MODEL_NOT_ANSWERING
    if isinstance(error, ValueError):
        # The agent evaluator's code for a 429 that outlasted its retries.
        if getattr(error, "code", None) == "rate_limited":
            return EVAL_MODEL_AT_ITS_LIMIT
        msg = str(error)
        if MISSING_INPUT_MESSAGE.fullmatch(msg):
            return msg
        kwarg_match = MISSING_KWARG_KEY_MESSAGE.fullmatch(msg.strip())
        if kwarg_match:
            return f"Mapping is missing '{kwarg_match.group(1)}'"
    return EVALUATION_FAILED_REASON


def _did_not_answer(error: BaseException) -> bool:
    """Whether the run failed because a file, model serving or the judge's model
    did not answer. That is no fault of the server; a model that somebody has to
    set up is."""
    from agentic_eval.core_evals.fi_utils.exceptions import (
        UpstreamUnavailableError,
        UpstreamWithoutModelError,
    )

    if isinstance(error, UpstreamWithoutModelError):
        return False
    return isinstance(
        error,
        (MediaNotAccessibleError, ServingUnavailableError, UpstreamUnavailableError),
    ) or _judge_gave_no_answer(error)


def _resolve_preview_examples_for_run(
    *,
    eval_template: Any,
    eval_inputs: dict[str, Any],
    organization: Any = None,
    organization_id: Any = None,
    workspace_id: Any = None,
    playground_call_id: Any = None,
) -> list[dict[str, Any]] | None:
    """Resolve ground-truth preview examples under recording-visibility rules."""
    from contextlib import nullcontext

    from model_hub.utils.eval_playground_span_context import span_recordings_withheld

    ctx = (
        span_recordings_withheld(organization)
        if organization is not None
        else nullcontext()
    )
    with ctx:
        examples: list[dict[str, Any]] | None = (
            GroundTruthService.resolve_preview_examples(
                eval_template=eval_template,
                eval_inputs=eval_inputs,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
        )
    if not examples or not playground_call_id:
        return examples

    from simulate.utils.recording_visibility import (
        linked_call_recordings_kept,
        without_urls,
    )

    try:
        keeps_recordings = linked_call_recordings_kept(playground_call_id, organization)
    except Exception:  # noqa: BLE001 - fail closed when visibility cannot be read
        keeps_recordings = False
    if keeps_recordings:
        return examples
    sanitized: list[dict[str, Any]] = without_urls(examples)
    return sanitized


def _resolve_test_output_type(config: Any, template: Any) -> str:
    """Resolve the configured output format for ``test=True`` evaluation runs."""
    if isinstance(config, dict):
        top_output = config.get("output")
        if isinstance(top_output, str) and top_output:
            return top_output
        nested_config = config.get("config")
        if isinstance(nested_config, dict):
            nested_output = nested_config.get("output")
            if isinstance(nested_output, str) and nested_output:
                return nested_output
    template_config = getattr(template, "config", None)
    if isinstance(template_config, dict):
        template_output = template_config.get("output")
        if isinstance(template_output, str) and template_output:
            return template_output
    return "choices"


def _canonical_playground_output(
    value, response, template, api_call_log_row, *, ran_working_copy=False
):
    from model_hub.types import PlaygroundEvalResponse

    payload = PlaygroundEvalResponse(
        output=value,
        reason=response.get("reason"),
        model=response.get("model"),
        metadata=response.get("metadata"),
        output_type=template.config.get("output"),
        log_id=(str(api_call_log_row.log_id) if api_call_log_row is not None else None),
        ground_truth_examples=response.get("ground_truth_examples"),
        warnings=response.get("warnings") or None,
        ran_working_copy=bool(ran_working_copy),
    ).model_dump()
    if payload.get("warnings") is None:
        payload.pop("warnings", None)
    if payload.get("ground_truth_examples") is None:
        payload.pop("ground_truth_examples", None)
    return payload


def _prepare_eval_template_for_call(
    template,
    org,
    *,
    use_working_copy: bool = False,
    resolved_version=None,
    resolve_when_off: bool = False,
    tracking_path: str = "views.utils.evals.run_eval_func",
):
    """The template an evaluator builds from, the version it tracks, and whether
    building from saved versions is on. With the switch on, the template is read as
    of its version: a version passed in (checked to be this template's), else the
    one resolved here. ``resolve_when_off`` resolves the version for tracking even
    with the switch off, as grading does."""
    if use_working_copy and resolved_version is not None:
        raise ValueError("Cannot specify resolved_version when use_working_copy=True.")

    from evaluations.engine import instance as eval_instance_module
    from evaluations.engine.version_switch import (
        build_from_version_enabled,
        resolve_version_for_tracking,
    )
    from model_hub.services.eval_template_as_of import (
        is_template_version_copy,
        template_as_of_version,
        validate_pinned_version_template,
    )

    build_from_version = build_from_version_enabled()
    tracked_version = None
    if not use_working_copy and (build_from_version or resolve_when_off):
        if resolved_version is not None and (
            not build_from_version or not getattr(resolved_version, "deleted", False)
        ):
            if build_from_version:
                validate_pinned_version_template(
                    resolved_version, getattr(template, "pk", None)
                )
            tracked_version = resolved_version
        else:
            if resolved_version is not None and build_from_version:
                validate_pinned_version_template(
                    resolved_version, getattr(template, "pk", None)
                )
            if not is_template_version_copy(template):
                tracked_version = resolve_version_for_tracking(
                    lambda: eval_instance_module.resolve_version(
                        template, organization=org
                    ),
                    path=tracking_path,
                    template_id=str(getattr(template, "id", "")),
                )
        if build_from_version and not is_template_version_copy(template):
            template = template_as_of_version(template, tracked_version)

    return template, tracked_version, build_from_version


def _build_eval_setup(
    config,
    template,
    org,
    model=ModelChoices.TURING_LARGE.value,
    *,
    eval_id=None,
    workspace=None,
    kb_id=None,
    source="eval_playground",
    with_examples=True,
    use_working_copy=False,
    resolved_version=None,
    actor_user_id=None,
):
    call_type = config.get("call_type", None)
    safe_config = (
        without_call_context_urls(config) if isinstance(config, dict) else config
    )
    protect = False
    is_only_eval = True
    if call_type:
        if call_type == "protect":
            protect = True
            is_only_eval = False

    # The evaluator set-up writes its settings into the dict it is given.
    data_config = (
        copy.deepcopy(safe_config.get("config"))
        if isinstance(safe_config, dict)
        else {}
    )
    if not isinstance(data_config, dict):
        data_config = {}
    eval_id = eval_id or template.config.get("eval_type_id")

    # Code evals: if the template is explicitly a code eval AND has code,
    # ensure eval_id is set to CustomCodeEval (guards against frontend saving
    # the wrong eval_type_id). Don't override for other eval types even if
    # they happen to have a stale "code" key in their config.
    if (
        template.config.get("code")
        and template.config.get("eval_type_id") == "CustomCodeEval"
        and eval_id != "CustomCodeEval"
    ):
        eval_id = "CustomCodeEval"

    # get eval class from eval_id (use provided eval_id if available, otherwise from template)
    from evaluations.engine.registry import get_eval_class

    eval_class = globals().get(eval_id)
    if not eval_class:
        try:
            eval_class = get_eval_class(eval_id)
        except (ImportError, KeyError, LookupError, ValueError):
            logger.debug("eval_class registry lookup skipped for %s", eval_id)
    futureagi_eval = True if eval_id in FUTUREAGI_EVAL_TYPES else False
    runner = EvaluationRunner(
        eval_id,
        is_only_eval=is_only_eval,
        format_output=True,
        futureagi_eval=futureagi_eval,
        source=source,
        source_id=str(template.id),
        protect=protect,
        organization_id=org.id,
        workspace_id=workspace.id if workspace else None,
        use_working_copy=use_working_copy,
        actor_user_id=actor_user_id,
    )
    # Ground-truth and feedback examples join the evaluator's message. A caller
    # that measured that message before sending passes ``with_examples=False``,
    # so what it measured is what is sent.
    runner.examples_from_feedback = with_examples
    # Read by the evaluator's set-up below, so set first. The caller passes the
    # version only when building from saved versions is enabled; otherwise the
    # legacy branch overlays its snapshot.
    runner._resolved_version = resolved_version
    runner.eval_template = template
    if "mapping" in data_config:
        data_config.pop("mapping")

    eval_instance = runner._create_eval_instance(
        config=data_config,
        eval_class=eval_class,
        model=model,
        kb_id=kb_id,
        runtime_config=safe_config,
    )
    return runner, eval_instance, eval_id, futureagi_eval


def build_eval_instance(
    config,
    template,
    org,
    model=ModelChoices.TURING_LARGE.value,
    *,
    eval_id=None,
    workspace=None,
    kb_id=None,
    source="eval_playground",
    with_examples=True,
    use_working_copy=False,
    resolved_version=None,
    actor_user_id=None,
):
    """Build an evaluator instance the same way ``run_eval_func`` does, without grading."""
    template, tracked_version, build_from_version = _prepare_eval_template_for_call(
        template,
        org,
        use_working_copy=use_working_copy,
        resolved_version=resolved_version,
        resolve_when_off=False,
        tracking_path="views.utils.evals.build_eval_instance",
    )
    _, eval_instance, _, _ = _build_eval_setup(
        config,
        template,
        org,
        model=model,
        eval_id=eval_id,
        workspace=workspace,
        kb_id=kb_id,
        source=source,
        with_examples=with_examples,
        use_working_copy=use_working_copy,
        resolved_version=tracked_version if build_from_version else None,
        actor_user_id=actor_user_id,
    )
    return eval_instance


def _reports_tokens(token_usage: Any) -> bool:
    """Whether a usage dict counts at least one prompt or completion token (the
    two keys the token pricing reads)."""
    if not isinstance(token_usage, Mapping):
        return False
    return any(
        isinstance(count, (int, float)) and not isinstance(count, bool) and count > 0
        for count in (
            token_usage.get("prompt_tokens"),
            token_usage.get("completion_tokens"),
        )
    )


def run_eval_func(
    config,
    mappings,
    template,
    org,
    model=ModelChoices.TURING_LARGE.value,
    *args,
    # The step this run evaluates, when the caller knows it (a composite's
    # child on a cell or an Observe entry): its usage events are keyed to it,
    # so a step a worker runs again is billed once.
    usage_step: UsageStep | None = None,
    **kwargs,
):
    use_working_copy = bool(kwargs.get("use_working_copy", False))
    template, tracked_version, build_from_version = _prepare_eval_template_for_call(
        template,
        org,
        use_working_copy=use_working_copy,
        resolved_version=kwargs.get("resolved_version"),
        resolve_when_off=True,
        tracking_path="views.utils.evals.run_eval_func",
    )

    api_call_log_row = None
    try:
        # Agent-type evals need the ee/ AgentEvaluator. Gate via the
        # capability service: self-hosted runs them on any user-keyed model
        # (turing/protect model choice is licensed separately by the turing
        # gates), so only a capability denial — or genuinely absent ee code
        # before the service is configured — blocks here.
        if getattr(template, "eval_type", "") == "agent":
            try:
                from tfc.capabilities import service as capability_service

                if capability_service.is_configured():
                    decision = capability_service.check(
                        "agentic_eval",
                        org_id=str(org.id) if org is not None else None,
                    )
                    denied = not decision.allowed
                else:
                    from tfc.ee_loader import has_ee

                    denied = not has_ee("ee.evals")
            except Exception:
                # A permission check must fail closed. Do not fall back to
                # has_ee() (True on every build shipping ee/) — that would
                # silently allow. Deny and log with the stack trace.
                logger.exception("agentic_eval_capability_check_failed")
                denied = True
            if denied:
                raise ValueError(
                    "Agent evaluations are not available on OSS. "
                    "Use LLM-as-a-Judge or Code evaluations instead."
                )

        workspace = kwargs.get("workspace", None)
        input_data_types = kwargs.get("input_data_types", {})
        error_localizer = kwargs.get("error_localizer", False)
        # Called with the credits this eval billed, once it billed them.
        on_billed = kwargs.get("on_billed")
        # Called with the evaluator instance this eval runs, once it is built.
        on_evaluator = kwargs.get("on_evaluator")
        kb_id = kwargs.get("kb_id", None)
        # Auto-context payloads — forwarded untouched to the evaluator's
        # run() so `{{row.X}}` / `{{span.X}}` / `{{trace.X}}` /
        # `{{session.X}}` resolve at render time.
        row_context = kwargs.get("row_context")
        span_context = kwargs.get("span_context")
        trace_context = kwargs.get("trace_context")
        session_context = kwargs.get("session_context")
        call_context = kwargs.get("call_context")
        # Agent evaluator Data Injection handling; eval tasks pass False while
        # AGENT_EVAL_CONTEXT_DIGEST_TASKS is off (see
        # EvalRequest.agent_context_evidence). Other evaluators ignore it.
        agent_context_evidence = kwargs.get("agent_context_evidence", True)
        source = kwargs.get("source", "eval_playground")
        with_examples = kwargs.get("with_examples", True)

        # Clean any call_context carried inside config/params before evaluator
        # setup, usage logging, or code-eval kwargs injection without mutating
        # the caller's dict.
        safe_config = (
            without_call_context_urls(config) if isinstance(config, dict) else config
        )

        runner, eval_instance, eval_id, futureagi_eval = _build_eval_setup(
            config,
            template,
            org,
            model=model,
            eval_id=kwargs.get("eval_id", None),
            workspace=workspace,
            kb_id=kb_id,
            source=source,
            actor_user_id=kwargs.get("actor_user_id"),
            with_examples=with_examples,
            use_working_copy=use_working_copy,
            resolved_version=tracked_version if build_from_version else None,
        )
        if on_evaluator is not None:
            on_evaluator(eval_instance)
        if kwargs.get("read_inputs_as_text"):
            # An ask's inputs are read as text: the evaluator takes none for media.
            # Set on the instance, not passed in the run's keywords, which reach the
            # evaluator as template variables.
            eval_instance.read_inputs_as_text = True

        if not mappings and isinstance(safe_config, dict):
            for key, value in safe_config.items():
                # Exclude "mapping" to avoid a self-reference cycle: the view
                # passes `mappings` as a reference to `config["mapping"]`
                # when no top-level mapping is provided; copying that key
                # back into itself would create mappings["mapping"] == mappings.
                # The cycle then blows up json.dumps in the usage logger.
                if key not in [
                    "model",
                    "choices",
                    "multi_choice",
                    "params",
                    "config",
                    "mapping",
                ]:
                    mappings[key] = value
                    input_data_types[key] = "text"

        updated_mapping = mappings.copy()
        if mappings is not None:
            param_keys = []
            param_values = []
            for key, value in mappings.items():
                param_keys.append(key)
                if key == "call_type":
                    param_values.append(value)
                    continue
                if isinstance(value, str) and (
                    "https://" in value or "http://" in value
                ):
                    param_values.append(value)
                    updated_mapping[key] = param_values[-1]
                    continue
                if isinstance(value, list):
                    data_list = []
                    for item in value:
                        try:
                            data_list.append(item)
                        except Exception:
                            data_list.append(None)
                    param_values.append(data_list)
                else:
                    try:
                        param_values.append(value)
                    except Exception as e:
                        logger.error(f"e***** {e}")
                        param_values.append(None)

            updated_mapping = runner.map_fields(
                required_field=param_keys,
                mapping=param_values,
                eval_template=template,
                config=(
                    safe_config.get("config")
                    if kwargs.get("test", False) and isinstance(safe_config, dict)
                    else {}
                ),
                bypass=kwargs.get("test", False),
            )

        source_config = {
            "reference_id": str(template.id),
            "is_futureagi_eval": futureagi_eval,
            "mappings": mappings,
            "required_keys": list(mappings.keys()),
            "source": source,
            "error_localizer": error_localizer,
        }
        if kb_id:
            source_config.update({"kb_id": str(kb_id)})
        if model:
            source_config.update({"model": str(model)})
        if input_data_types:
            source_config.update({"input_data_types": input_data_types})
        # The caller's keys are copied first, without the run location keys
        # (trace_id, project_id), which are written by the server on
        # trace-attached runs that do not go through run_eval_func. The keys
        # built above are written over them, so a caller key with the same
        # name (source, reference_id, model, ...) does not replace the value
        # built here. A caller's dataset_id (the eval dataset column) and
        # input_tokens (the row's token count and cost) are not recorded:
        # this function builds neither. A caller's inputs_as_text is not
        # recorded either: only the keyword below sets the meter's text mark.
        # Every other caller key is kept. The version stamp below is also
        # written after the caller's keys. The caller's dict is not modified.
        source_config = merge_under_server_fields(
            source_config,
            safe_config,
            server_only_keys=("dataset_id", "input_tokens", "inputs_as_text"),
        )
        if kwargs.get("read_inputs_as_text"):
            # The meter reads this caller's inputs as text too.
            source_config["inputs_as_text"] = True
        # The simulation call the eval playground checked this run against,
        # so a later run from this log (feedback recalculate) is checked
        # against the same call. Set after the caller's config, which can
        # never replace it; a run that names no call carries none.
        source_config.pop(PLAYGROUND_CALL_ID_LOG_KEY, None)
        playground_call_id = kwargs.get("playground_call_id")
        if playground_call_id:
            source_config[PLAYGROUND_CALL_ID_LOG_KEY] = str(playground_call_id)

        if use_working_copy:
            source_config["working_copy"] = True
            source_config["version_id"] = None
            source_config["version_number"] = None
        elif tracked_version:
            source_config["version_id"] = str(tracked_version.id)
            source_config["version_number"] = tracked_version.version_number

        try:
            from ee.usage.schemas.event_types import BillingEventType
        except ImportError:
            BillingEventType = None

        billing_runtime_config = (
            {
                **(safe_config if isinstance(safe_config, dict) else {}),
                "input_data_types": input_data_types,
            }
            if input_data_types
            else safe_config
        )
        _is_code_eval = template_runs_code(template)
        api_call_type = (
            BillingEventType.CODE_EVALUATOR.value
            if _is_code_eval and BillingEventType is not None
            else _get_api_call_type(
                model,
                template=template,
                runtime_config=billing_runtime_config,
                mappings=updated_mapping,
                inputs_as_text=bool(kwargs.get("read_inputs_as_text")),
            )
        )

        # Pre-check: enforce free tier limits before running eval
        try:
            from ee.usage.exceptions import UsageLimitExceeded
        except ImportError:
            UsageLimitExceeded = None
        try:
            from ee.usage.services.metering import check_usage
        except ImportError:
            check_usage = None

        if check_usage is not None:
            usage_check = check_usage(str(org.id), api_call_type)
            if not usage_check.allowed:
                record_usage_limit_denial(org.id, usage_check)
                if UsageLimitExceeded is not None:
                    raise UsageLimitExceeded(usage_check)
                else:
                    raise ValueError(str(usage_check))

        if log_and_deduct_cost_for_api_request is not None:
            api_call_log_row = log_and_deduct_cost_for_api_request(
                organization=org,
                api_call_type=api_call_type,
                config=source_config,
                source=source,
                source_id=template.id,
                workspace=workspace,
            )

            if not api_call_log_row:
                raise ValueError(
                    "API call not allowed : Error validating the api call."
                )

            raise_if_rate_limited(api_call_log_row)

            if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
                raise ValueError("API call not allowed : ", api_call_log_row.status)

            logged_call_type = getattr(
                getattr(api_call_log_row, "api_call_type", None), "name", None
            )
            if (
                isinstance(logged_call_type, str)
                and logged_call_type
                and logged_call_type != api_call_type
            ):
                api_call_type = logged_call_type
                if check_usage is not None:
                    usage_check = check_usage(str(org.id), api_call_type)
                    if not usage_check.allowed:
                        api_call_log_row.status = APICallStatusChoices.ERROR.value
                        if hasattr(api_call_log_row, "save"):
                            api_call_log_row.save(update_fields=["status"])
                        record_usage_limit_denial(org.id, usage_check)
                        if UsageLimitExceeded is not None:
                            raise UsageLimitExceeded(usage_check)
                        raise ValueError(str(usage_check))
        else:
            api_call_log_row = None

        start_time = time.time()
        # Layer in auto-context kwargs alongside the mapped variables. Any
        # unset context is simply absent from the kwargs dict and the
        # evaluator will substitute "(... data not provided)" placeholders
        # for references it can't resolve.
        _run_kwargs = dict(updated_mapping)
        # For code evals, inject static user-defined params as kwargs so
        # the user's evaluate() function can receive them via **kwargs.
        # Params use cleaned call_context values and are merged before
        # server-resolved auto-context kwargs so params cannot replace them.
        if _is_code_eval:
            code_eval_params = (
                safe_config.get("params", {}) if isinstance(safe_config, dict) else {}
            )
            if isinstance(code_eval_params, dict):
                # The evaluator page sends "" for a field left blank: that is
                # not an input, so the param's default still applies. In a real
                # run "" is the mapped value. A child of a composite reads the
                # mapping all children share, so the value set on that child
                # stays its own.
                test_page = str(source).startswith("eval_playground")
                kept = {
                    key
                    for key in inputs_kept_over_params(template, _run_kwargs)
                    if not kwargs.get("composite_child")
                    and not (test_page and _run_kwargs[key] == "")
                }
                _run_kwargs.update(
                    {k: v for k, v in code_eval_params.items() if k not in kept}
                )
        if row_context is not None:
            _run_kwargs["row_context"] = row_context
        if span_context is not None:
            _run_kwargs["span_context"] = span_context
        if trace_context is not None:
            _run_kwargs["trace_context"] = trace_context
        if session_context is not None:
            _run_kwargs["session_context"] = session_context
        if call_context is not None:
            _run_kwargs["call_context"] = call_context

        if with_examples:
            GroundTruthService.inject_context(
                _run_kwargs,
                template,
                organization_id=org.id if org else None,
                workspace_id=workspace.id if workspace else None,
            )

        # Preprocess inputs for code evals that need external data (e.g. CLIP embeddings)
        if _is_code_eval:
            from evaluations.engine.preprocessing import preprocess_inputs

            _run_kwargs = preprocess_inputs(template.name, _run_kwargs)

        # Apply the shared empty-input rules so the playground (and
        # every other caller of run_eval_func — composite children,
        # protect, simulation) behaves the same way as the dataset path.
        # The validator also normalizes kwargs for custom evals so the
        # underlying engine doesn't raise "Missing required key" when
        # the caller omits unmapped variables.
        from model_hub.utils.eval_input_validation import validate_eval_inputs

        partial_input_warning, _run_kwargs = validate_eval_inputs(template, _run_kwargs)
        validate_eval_configuration(eval_id, eval_instance)

        if not agent_context_evidence and hasattr(eval_instance, "context_evidence"):
            # Set on this new instance only, as run_eval does.
            eval_instance.context_evidence = False
        eval_result = eval_instance.run(**_run_kwargs)
        end_time = time.time()

        # An empty or unreadable result raises MissingEvalResult here, before
        # anything is formatted as a pass or any usage is emitted.
        raw_result = extract_raw_result(eval_result, template)
        response = {
            "data": raw_result["data"],
            "failure": raw_result["failure"],
            "reason": raw_result["reason"],
            "runtime": raw_result["runtime"],
            "model": raw_result["model"],
            "metrics": raw_result["metrics"],
            "metadata": raw_result["metadata"],
            "start_time": start_time,
            "end_time": end_time,
            "duration": end_time - start_time,
            "output": (
                template.config.get("output", "score")
                if not kwargs.get("test", False)
                else _resolve_test_output_type(config, template)
            ),
        }
        if partial_input_warning:
            response["warnings"] = [partial_input_warning]

        # Examples are for a caller that wants them: with examples off the stores
        # are not read and the response holds none.
        response["ground_truth_examples"] = (
            _resolve_preview_examples_for_run(
                eval_template=template,
                eval_inputs=_run_kwargs,
                organization=org,
                organization_id=org.id if org else None,
                workspace_id=workspace.id if workspace else None,
                playground_call_id=playground_call_id,
            )
            if with_examples
            else None
        )

        metadata = response.get("metadata")
        # Format the result based on output type

        value = runner.format_output(result_data=response, eval_template=template)
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except Exception as e:
                logger.exception(f"Error in parsing metadata: {str(e)}")
                metadata = {}

        if api_call_log_row is None:
            return _canonical_playground_output(
                value, response, template, None, ran_working_copy=use_working_copy
            )
        config_dict = json.loads(api_call_log_row.config)
        output_payload = {"output": value, "reason": response["reason"]}
        # Mirror the dataset path: propagate partial-input warnings into
        # the API call log so the eval usage view (which reads APICallLog)
        # can surface them alongside the eval's output.
        if response.get("warnings"):
            output_payload["warnings"] = response["warnings"]
        config_dict.update(
            {
                "output": output_payload,
                "input": response["data"],
            }
        )
        api_call_log_row.input_token_count = (
            metadata.get("usage", {}).get("prompt_tokens") or 0 if metadata else 0
        )
        # default=str so trace/span values mapped into inputs (Decimal from
        # clickhouse-driver, datetime, UUID) don't blow up the usage logger.
        api_call_log_row.config = json.dumps(config_dict, default=str)
        api_call_log_row.status = APICallStatusChoices.SUCCESS.value
        api_call_log_row.save()

        api_call_type = _reconcile_turing_api_call_type(
            api_call_type,
            model,
            evaluator=eval_instance,
            model_used=response.get("model"),
            api_call_log_row=api_call_log_row,
        )

        # Dual-write: emit usage event for new billing system (cost-based)
        try:
            try:
                from ee.usage.schemas.events import UsageEvent
            except ImportError:
                UsageEvent = None
            try:
                from ee.usage.services.config import BillingConfig
            except ImportError:
                BillingConfig = None
            try:
                from ee.usage.services.emitter import emit
            except ImportError:
                emit = None
            try:
                from ee.usage.utils.event_properties import token_usage_properties
            except ImportError:

                def token_usage_properties(token_usage):
                    return {}

            billing_config = None
            if BillingConfig is not None:
                billing_config = BillingConfig.get()
            eval_cost = getattr(eval_instance, "cost", None) or {}
            own_key = paid_with_own_key(eval_instance)
            llm_cost, _ = eval_llm_cost(
                eval_cost, eval_instance, model=model, template=template.name
            )
            base_per_run_fee = (
                billing_config.get_eval_per_run_fee() if billing_config else 0
            )
            fee_waived = False
            per_run_fee = base_per_run_fee
            if base_per_run_fee:
                try:
                    from ee.usage.services.scoped_credits import (
                        resolve_eval_per_run_fee_for_org,
                    )

                    _eval_idem = (
                        f"model_hub_eval:{api_call_log_row.log_id}"
                        if api_call_log_row
                        and getattr(api_call_log_row, "log_id", None)
                        else ""
                    )
                    per_run_fee, fee_waived = resolve_eval_per_run_fee_for_org(
                        str(org.id), base_per_run_fee, idempotency_key=_eval_idem
                    )
                except Exception:  # noqa: BLE001 - waiver lookup must never break eval billing
                    logger.warning("eval_fee_waiver_lookup_failed", exc_info=True)
            actual_cost: float | Decimal = llm_cost + per_run_fee
            _token_usage = getattr(eval_instance, "token_usage", {})

            # Fallback cost for comparison logging and composite eval billing.
            # Composite children can return token usage with a zero `cost`;
            # in that case, charge model token pricing plus the per-run fee.
            _fallback_cost = 0
            _fallback_priced: dict | None = None
            try:
                from agentic_eval.core_evals.fi_utils.token_count_helper import (
                    calculate_total_cost,
                )

                effective_model = getattr(eval_instance, "_effective_model", None)
                pricing_model = (
                    effective_model
                    if isinstance(effective_model, str) and effective_model
                    else (
                        model
                        or getattr(template, "model", None)
                        or ModelChoices.TURING_LARGE.value
                    )
                )
                _fallback = calculate_total_cost(
                    pricing_model, _token_usage, platform=True
                )
                _fallback_cost = _fallback.get("total_cost") or 0
                _fallback_priced = _fallback
            except Exception:
                pass

            is_composite_source = source in {
                "composite_eval",
                "composite_eval_adhoc",
                "composite_eval_dataset",
                "tracer_composite",
            }
            # The unknown-price flag is read from the cost the amount came from.
            # A composite child that reports no amount but used tokens is priced
            # here from its tokens, so the lookup above is that cost (and "no
            # price" from it is a real unknown price). Otherwise it is the
            # evaluator's own cost: one it never collected is not unknown.
            _amount_cost: dict = eval_cost
            # A run on the customer's own key is never priced from its tokens.
            prices_from_tokens = is_composite_source and not own_key and not llm_cost
            if (
                prices_from_tokens
                and _fallback_priced is not None
                and _reports_tokens(_token_usage)
            ):
                _amount_cost = _fallback_priced
            cost_unknown = not own_key and cost_is_unknown(_amount_cost)
            cost_properties = dict(OWN_KEY_EVENT_PROPERTIES) if own_key else {}
            if prices_from_tokens and _fallback_cost:
                actual_cost = Decimal(str(_fallback_cost)) + Decimal(str(per_run_fee))
                cost_properties = {
                    "llm_cost_usd": str(_fallback_cost),
                    "reported_llm_cost_usd": str(llm_cost),
                    "llm_cost_source": "token_pricing",
                    "pricing_source": _amount_cost.get("pricing_source", ""),
                }

            logger.info(
                "eval_cost_breakdown",
                template=template.name,
                model=model,
                llm_cost=cost_properties.get(
                    "llm_cost_usd",
                    eval_cost.get("total_cost") if own_key else llm_cost,
                ),
                per_run_fee=per_run_fee,
                actual_cost=actual_cost,
                fallback_calculated_cost=_fallback_cost,
                llm_cost_source=cost_properties.get("llm_cost_source"),
                eval_charge=cost_properties.get("eval_charge"),
                token_usage=getattr(eval_instance, "token_usage", {}),
            )

            credits = (
                0.0
                if (fee_waived and actual_cost <= 0)
                else (
                    billing_config.calculate_ai_credits(actual_cost)
                    if billing_config
                    else 0
                )
            )

            raw_usage_properties = kwargs.get("usage_properties")
            extra_usage_properties = (
                {
                    str(prop_key): (
                        str(prop_value)
                        if isinstance(prop_value, uuid.UUID)
                        else prop_value
                    )
                    for prop_key, prop_value in raw_usage_properties.items()
                    if prop_value is not None and prop_value != ""
                }
                if isinstance(raw_usage_properties, Mapping)
                else {}
            )
            usage_workspace = kwargs.get("workspace")
            usage_workspace_id = getattr(usage_workspace, "id", usage_workspace)
            if usage_workspace_id:
                extra_usage_properties.setdefault(
                    "workspace_id", str(usage_workspace_id)
                )

            billed: float | None = 0
            if (
                emit is not None
                and UsageEvent is not None
                and BillingEventType is not None
            ):
                step_id = step_event_id(usage_step)
                if extra_usage_properties:
                    billed = _emit_jev_usage_billed(
                        eval_instance,
                        org_id=str(org.id),
                        run_id=step_id or str(api_call_log_row.log_id),
                        extra_properties=extra_usage_properties,
                    )
                else:
                    billed = _emit_jev_usage_billed(
                        eval_instance,
                        org_id=str(org.id),
                        run_id=step_id or str(api_call_log_row.log_id),
                    )
                event_type: str = BillingEventType.JEV_EVALUATOR.value
                event_props: dict = {}
                if billed is None:
                    billed = credits
                    event_type = _get_billing_event_type(
                        api_call_type,
                        model,
                        evaluator=eval_instance,
                        eval_template=template,
                    )
                    event_props = {
                        **extra_usage_properties,
                        "source": source,
                        "source_id": str(template.id),
                        **cost_properties,
                        **token_usage_properties(_token_usage),
                    }
                    # The amount charged is recorded either way (the per-run fee
                    # alone on an unpriced model); an unknown price is flagged.
                    event_props["raw_cost_usd"] = str(actual_cost)
                    if cost_unknown:
                        event_props.setdefault("pricing_source", "unknown")
                    if fee_waived:
                        event_props["eval_fee_waived"] = True
                    emit(
                        UsageEvent(
                            **usage_event_id_kwargs(step_id),
                            org_id=str(org.id),
                            event_type=event_type,
                            amount=credits,
                            properties=event_props,
                        )
                    )
                if on_billed is not None:
                    from ee.usage.services.plan_credits import billed_credits

                    # A run's limit and cost count what the plan pays for the event.
                    billed = billed_credits(org.id, billed, event_type, event_props)
            if on_billed is not None:
                on_billed(billed)
        except Exception:
            pass  # Metering failure must not break the action

        output = _canonical_playground_output(
            value,
            response,
            template,
            api_call_log_row,
            ran_working_copy=use_working_copy,
        )

        if error_localizer:
            from model_hub.tasks.user_evaluation import (
                trigger_error_localization_for_playground,
            )

            logger.info(
                "error_localizer_dispatch",
                log_id=api_call_log_row.log_id,
                eval_template_id=str(template.id),
                input_count=len(mappings),
            )
            trigger_error_localization_for_playground(
                eval_template=template,
                log=api_call_log_row,
                value=value,
                mapping=mappings,
                eval_explanation=response.get("reason"),
                eval_config=config,
                # Keyed to this run's step, so a retry that makes the task
                # again is billed for its localization once.
                usage_event_id=step_event_id(
                    error_localizer_step(usage_step, "playground")
                ),
            )

        return output

    except EvaluationDenied:
        # The ledger already records RATE_LIMITED with no charge.
        raise
    except Exception as e:
        if isinstance(e, MissingEvalResult) or without_a_knowledge_base(e):
            # No result: record the error and reverse the reservation, so
            # nothing is charged for an evaluation that produced no verdict.
            record_eval_call_error(api_call_log_row, e)
        try:
            if api_call_log_row:
                api_call_log_row.status = APICallStatusChoices.ERROR.value
                current_config = json.loads(api_call_log_row.config)
                current_config.update(
                    {
                        "output": {
                            "output": None,
                            "reason": failed_evaluation_reason(e),
                        },
                        "mappings": mappings,
                        "required_keys": list(mappings.keys()),
                    }
                )
                api_call_log_row.config = json.dumps(current_config, default=str)
                api_call_log_row.save()
        except Exception as exc:  # noqa: BLE001 - best-effort record of a failure
            # Raised while handling the run's failure: a rendered traceback
            # would quote the run's exception too, so log classes and frames.
            logger.error(
                "evaluation_failure_not_recorded",
                error_type=type(exc).__name__,
                exception_traceback=sanitized_exception_traceback(exc),
            )

        if isinstance(e, UnavailableModelError):
            # A saved model retired from the catalog is the user's to replace,
            # not a fault; name it, since nothing else in the log does.
            logger.warning(
                "evaluation_configuration_invalid",
                error_type=type(e).__name__,
                model=e.model_name,
            )
        elif isinstance(
            e, (EvalConfigError, MissingProviderKeyError, ProviderKeyRejectedError)
        ):
            logger.warning(
                "evaluation_configuration_invalid", error_type=type(e).__name__
            )
        elif _did_not_answer(e):
            logger.warning("evaluation_source_unavailable", error_type=type(e).__name__)
        elif isinstance(e, CodeEvalUserScriptError):
            logger.warning(
                "evaluation_user_code_failed",
                error_type=type(e).__name__,
                fault_category=e.fault_category,
                language=e.language,
            )
        else:
            logger.error(
                "evaluation_run_failed",
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
        raise e


def _is_scope_id(value: object) -> bool:
    return isinstance(value, (uuid.UUID, str, int)) and not isinstance(value, bool)


def _resolve_preview_scope(
    row, user, *, runner=None, organization=None, workspace=None
):
    """Resolve the request organization and workspace for a preview row.

    Prefer an explicit ``organization`` argument when the caller passes one,
    then the request-scoped ``row.dataset`` relation loaded inside the
    metadata retry boundary, then an explicit ``runner.organization_id``,
    falling back to ``get_current_organization()`` or ``user.organization``
    only for synthetic callers without a dataset or organization scope.
    """
    row_dataset = getattr(row, "dataset", None)
    raw_row_org_id = getattr(row_dataset, "organization_id", None)
    row_org_id = raw_row_org_id if _is_scope_id(raw_row_org_id) else None
    raw_workspace_id = (
        getattr(workspace, "id", None)
        if workspace is not None
        else getattr(row_dataset, "workspace_id", None)
    )
    row_workspace_id = raw_workspace_id if _is_scope_id(raw_workspace_id) else None

    if organization is not None:
        raw_org_id = getattr(organization, "id", None)
        cred_org_id = raw_org_id if _is_scope_id(raw_org_id) else None
        cred_workspace_id = None
        if (
            row_org_id is not None
            and cred_org_id is not None
            and str(row_org_id) == str(cred_org_id)
        ):
            cred_workspace_id = row_workspace_id
        return organization, cred_org_id, cred_workspace_id

    if row_dataset is not None and row_org_id is not None:
        preview_org = getattr(row_dataset, "organization", None)
        return preview_org, row_org_id, row_workspace_id

    if isinstance(runner, EvaluationRunner):
        raw_runner_org_id: Any = getattr(runner, "organization_id", None)
        if _is_scope_id(raw_runner_org_id):
            raw_runner_ws_id = getattr(runner, "workspace_id", None)
            runner_ws_id = raw_runner_ws_id if _is_scope_id(raw_runner_ws_id) else None
            preview_org = Organization.objects.filter(id=raw_runner_org_id).first()
            return preview_org, raw_runner_org_id, runner_ws_id

    preview_org = get_current_organization() or getattr(user, "organization", None)
    raw_fallback_org_id = getattr(preview_org, "id", None)
    cred_org_id = raw_fallback_org_id if _is_scope_id(raw_fallback_org_id) else None
    return preview_org, cred_org_id, None


def process_eval_for_single_row(
    runner,
    user,
    row,
    mappings,
    data_config,
    run_prompt_column,
    eval_class,
    eval_template,
    futureagi_eval,
    source,
    dataset_id,
    model=ModelChoices.TURING_LARGE.value,
    runtime_config=None,
    organization=None,
):
    try:
        close_old_connections()

        # Extract base column IDs from mappings (handle JSON paths like uuid.field)
        mapping_uids = []
        for value in mappings.values():
            if isinstance(value, uuid.UUID):
                mapping_uids.append(value)
            elif isinstance(value, str) and value:
                base_col_id, _ = _extract_column_id_and_path(value)
                if base_col_id:
                    mapping_uids.append(base_col_id)

        col_map = read_evaluation_column_types(mapping_uids)
        # process_mapping and credential scope read the row's dataset and
        # workspace. Load them inside the retry boundary first so those checks
        # use the cache.
        preview_workspace = read_evaluation_workspace(row)
        preview_org, cred_org_id, cred_workspace_id = _resolve_preview_scope(
            row,
            user,
            runner=runner,
            organization=organization,
            workspace=preview_workspace,
        )

        eval_template = runner._prepare_template(eval_template)
        runner.eval_template = eval_template
        create_eval_kwargs = {
            "config": data_config,
            "eval_class": eval_class,
            "model": model,
            "runtime_config": runtime_config,
        }
        if cred_org_id is not None:
            create_eval_kwargs["organization_id"] = cred_org_id
            create_eval_kwargs["workspace_id"] = cred_workspace_id
        actor_id = getattr(user, "id", None)
        if actor_id is not None:
            create_eval_kwargs["actor_user_id"] = actor_id
        eval_instance = runner._create_eval_instance(**create_eval_kwargs)

        required_field, mapping = process_mapping(
            mappings, row, run_prompt_column=run_prompt_column, runner=runner
        )

        api_call_config = {
            "preview": True,
            "dataset_id": str(dataset_id),
            "row_id": str(row.id),
            "required_keys": required_field,
        }
        if isinstance(runtime_config, dict) and runtime_config.get("params"):
            api_call_config["params"] = runtime_config.get("params")

        api_call_log_row = runner._handle_api_call(
            row,
            mappings,
            config=api_call_config,
            eval_template=eval_template,
            org=preview_org,
            preview=True,
            req_map={"required_field": required_field, "mapping": mapping},
        )

        eval_inputs = runner.map_fields(
            required_field,
            mapping,
            eval_template,
            config=(
                runtime_config if isinstance(runtime_config, dict) else data_config
            ),
        )
        if (
            getattr(eval_template, "eval_type", "") == "code"
            and isinstance(runtime_config, dict)
            and isinstance(runtime_config.get("params"), dict)
        ):
            kept = inputs_kept_over_params(eval_template, eval_inputs)
            eval_inputs.update(
                {k: v for k, v in runtime_config["params"].items() if k not in kept}
            )

        eval_result = eval_instance.run(**eval_inputs)

        response = {
            "data": eval_result.eval_results[0].get("data"),
            "failure": eval_result.eval_results[0].get("failure"),
            "reason": eval_result.eval_results[0].get("reason"),
            "runtime": eval_result.eval_results[0].get("runtime"),
            "model": eval_result.eval_results[0].get("model"),
            "metrics": eval_result.eval_results[0].get("metrics"),
            "metadata": eval_result.eval_results[0].get("metadata"),
            "output": eval_template.config.get("output"),
        }

        # Format the result based on output type

        value = runner.format_output(response)

        config_dict = json.loads(api_call_log_row.config)

        if (
            eval_template
            and eval_template.config.get("eval_type_id") == "DeterministicEvaluator"
        ):
            metadata_json = eval_result.eval_results[0].get("metadata", "{}")
            json.loads(metadata_json)
            config_dict.update(
                {"output": {"output": value, "reason": response["reason"]}}
            )

        else:
            config_dict.update(
                {"output": {"output": value, "reason": response["reason"]}}
            )

        input_types = {}
        for key, mapping_value in mappings.items():
            # Extract base column ID to look up data type
            if isinstance(mapping_value, uuid.UUID):
                base_col_id = str(mapping_value)
            elif isinstance(mapping_value, str) and mapping_value:
                base_col_id, _ = _extract_column_id_and_path(mapping_value)
            else:
                base_col_id = None
            data_type = col_map.get(str(base_col_id)) if base_col_id else None
            input_types[key] = data_type if data_type in ["image", "audio"] else "text"
        config_dict.update({"input_data_types": input_types})
        api_call_log_row.config = json.dumps(config_dict, default=str)
        api_call_log_row.status = APICallStatusChoices.SUCCESS.value
        api_call_log_row.save()

        output = {}
        for index, key in enumerate(required_field):
            output[key] = mapping[index]
        output["output"] = value
        output["reason"] = response.get("reason")
        # output["model"] = response.get("model")
        output["metadata"] = response.get("metadata")
        output["output_type"] = eval_template.config.get("output")
        output["runtime"] = response.get("runtime")

        if cred_org_id is not None:
            gt_org_id = cred_org_id
            gt_workspace_id = cred_workspace_id
        else:
            gt_org_id = runner.organization_id
            gt_workspace_id = runner.workspace_id
        output["ground_truth_examples"] = _resolve_preview_examples_for_run(
            eval_template=eval_template,
            eval_inputs=eval_inputs,
            organization=preview_org,
            organization_id=gt_org_id,
            workspace_id=gt_workspace_id,
        )

        # if source == DatasetSourceChoices.SDK.value:
        #     response["output_type"] = eval_template.config.get("output")
        #     response["eval_output"] = value
        #     return response
        # else:
        return output
    except EvaluationMetadataUnavailable as error:
        logger.warning("evaluation_metadata_unavailable", error_code=error.code)
        return {
            "reason": str(error),
            "output_type": "reason",
            "error_code": error.code,
        }
    except Exception as e:
        reason = failed_evaluation_reason(e)
        try:
            api_call_log_row.status = APICallStatusChoices.ERROR.value
            current_config = json.loads(api_call_log_row.config)
            current_config.update({"output": {"output": None, "reason": reason}})
            api_call_log_row.config = json.dumps(current_config, default=str)
            api_call_log_row.save()
        except Exception:
            pass
        if isinstance(e, CodeEvalUserScriptError):
            logger.warning(
                "evaluation_row_user_code_failed",
                error_type=type(e).__name__,
                fault_category=e.fault_category,
                language=e.language,
            )
        else:
            logger.error(
                "evaluation_row_run_failed",
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
        return {"reason": reason, "output_type": "reason"}
    finally:
        close_old_connections()


def _eval_func_task_step(log_id, template_id, model) -> UsageStep | None:
    """The step a run_eval_func_task runs, as its usage events are keyed: the
    log it evaluates for, the task's workflow run, and the template with its
    model. A retry of the task is billed once, a new task again. None without
    a log id or outside an activity: the run then gets fresh event ids."""
    if not log_id:
        return None
    run = activity_workflow_run()
    if run is None:
        return None
    return {
        "evaluated": ("eval_func_task", str(log_id)),
        "run": run,
        "evaluator": (str(template_id), model),
    }


def _logged_playground_call_id(log_id, org) -> str | None:
    """The simulation call an eval playground log names, if any.

    ``log_id`` is the log a feedback recalculate runs again; it is read in
    ``org`` only. ``None`` when there is no such log, it names no call, or
    the usage log is not available in this build.

    A failed lookup is raised, not read as ``None``: the recalculate then
    stops before it runs or writes a log (``run_eval_func_task``), rather
    than writing one that names no call, whose feedback would never be
    checked against the call.
    """
    if not log_id or org is None:
        return None
    try:
        from ee.usage.models.usage import APICallLog
    except ImportError:
        return None
    from model_hub.utils.api_log_config import parse_api_log_config

    # Scoped by organization only, like the task's other reads: a worker has
    # no workspace context, and the log's workspace is not asked.
    raw = (
        APICallLog.no_workspace_objects.filter(log_id=log_id, organization=org)
        .values_list("config", flat=True)
        .first()
    )
    call_id = parse_api_log_config(raw).get(PLAYGROUND_CALL_ID_LOG_KEY)
    return str(call_id) if call_id else None


@temporal_activity(time_limit=3600, queue="tasks_s")
def run_eval_func_task(
    mappings,
    template_id,
    org_id,
    model=ModelChoices.TURING_LARGE.value,
    kb_id=None,
    log_id=None,
    workspace_id=None,
    input_data_types=None,
):
    # The signature is unchanged on purpose: a run queued by one release can
    # be taken by a worker on another, so no argument is added here. The call
    # a logged run was checked against is read from that log instead
    # (``_logged_playground_call_id``).
    log_lookup_failed = False
    try:
        try:
            template = EvalTemplate.no_workspace_objects.get(id=template_id)
        except EvalTemplate.DoesNotExist:
            logger.exception(f"Evaluation template not found for {template_id}")
            return

        try:
            org = Organization.objects.get(id=org_id)
        except Organization.DoesNotExist:
            logger.exception(f"Organization not found for {org_id}")
            return

        # Re-hydrate workspace from ID (callers pass a string ID for Temporal serialization)
        workspace = None
        if workspace_id:
            from accounts.models.workspace import Workspace

            workspace = Workspace.objects.filter(
                id=workspace_id, organization=org
            ).first()

        # The call the logged run was checked against, so the new log names
        # it too and feedback on it is checked the same way. Read before the
        # run: a failed lookup stops the recalculate here, before any log is
        # written. A database error (``OperationalError``) is raised again
        # past the handler below, so the activity is retried; any other
        # failure of the lookup is handled below like any other failure of
        # the run.
        try:
            playground_call_id = _logged_playground_call_id(log_id, org)
        except OperationalError:
            log_lookup_failed = True
            raise
        run_eval_func(
            {},
            mappings,
            template,
            org,
            model=model,
            kb_id=kb_id,
            workspace=workspace,
            input_data_types=input_data_types,
            usage_step=_eval_func_task_step(log_id, template_id, model),
            playground_call_id=playground_call_id,
        )

        logger.info(f"Evaluation for feedback completed for {log_id}")
    except EvaluationDenied as denial:
        logger.warning("feedback_evaluation_denied", code=denial.code)
        return {"status": "denied", "denial": denial.as_dict(), "output": None}
    except CodeEvalUserScriptError as e:
        logger.warning(
            "feedback_evaluation_user_code_failed",
            error_type=type(e).__name__,
            fault_category=e.fault_category,
            language=e.language,
        )
    except Exception as e:
        if log_lookup_failed:
            raise
        # Usually the run's own failure, raised again by run_eval_func: its
        # text is not logged there, so it is not logged here either.
        logger.error(
            "feedback_evaluation_failed",
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
