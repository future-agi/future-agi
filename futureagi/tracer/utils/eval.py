import functools
import json
import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import structlog
from django.core.exceptions import ObjectDoesNotExist
from django.db import DatabaseError, transaction

from accounts.models.workspace import Workspace

# NOTE: trigger_error_localization_for_span is imported lazily inside the
# function that uses it (see line ~1358). Eager import here re-enters
# model_hub.tasks.__init__ which imports tracer.utils.eval_tasks, which imports
# back from this module — a cycle that surfaces under settings where the
# ClickHouse client warms up at startup. Keep it lazy.
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_utils.code_sandbox_cause import code_sandbox_cause
from common.utils.data_injection import normalize as _di_normalize
from evaluations.api_call_log import record_eval_call_error
from evaluations.engine.billing import (
    OWN_KEY_EVENT_PROPERTIES,
    eval_llm_cost,
    paid_with_own_key,
)
from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    input_too_large_refusal,
)
from evaluations.usage_step import (
    UsageStep,
    activity_event_id,
    scheduled_activity,
    usage_event_id_kwargs,
)
from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_input_validation import NOT_GIVEN, is_empty_value
from model_hub.utils.eval_mapping import require_mapping_paths
from sdk.utils.helpers import (
    _ROUTABLE_TURING_MODELS,
    _ROUTED_TURING_LARGE_MODELS,
    _emit_jev_usage,
    _get_api_call_type,
    _get_billing_event_type,
    _reconcile_turing_api_call_type,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.middleware.workspace_context import restores_workspace_context
from tfc.routers import force_primary, primary_required
from tfc.temporal import temporal_activity
from tfc.utils.case import to_camel_case, to_snake_case
from tfc.utils.error_codes import UsageLimitDeclined, get_error_for_api_status
from tfc.utils.evaluation_denials import (
    DENIAL_CODE_KEY,
    EvaluationDenied,
    api_call_refusal_status,
    record_usage_limit_denial,
)
from tracer.models.custom_eval_config import CustomEvalConfig, EvalOutputType
from tracer.models.eval_task import EvalTask
from tracer.models.observation_span import (
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
    ObservationType,
)
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services.eval_tasks.entries import soft_delete_eval_results
from tracer.utils.attribute_accessor import span_raw_log
from tracer.utils.eval_tags import span_type_eval_tags
from tracer.utils.helper import (
    FieldConfig,
    get_default_project_version_config,
    get_default_trace_config,
)

if TYPE_CHECKING:
    from tracer.serializers.usage_coverage import CostCoverage

logger = structlog.get_logger(__name__)

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None

custom_prompt_eval_types = ["CustomPrompt"]
EXPERIMENT = "experiment"
OBSERVE = "observe"


_UNSET = object()


def _prepare_tracer_eval_template(eval_template, organization=None):
    """Resolve the active template version once and materialize a copy when enabled."""
    from evaluations.engine import instance as eval_instance_module
    from evaluations.engine.version_switch import (
        build_from_version_enabled,
        resolve_version_for_tracking,
    )
    from model_hub.services.eval_template_as_of import template_as_of_version

    resolved_version = resolve_version_for_tracking(
        lambda: eval_instance_module.resolve_version(
            eval_template, organization=organization
        ),
        path="tracer.utils.eval._prepare_tracer_eval_template",
        template_id=str(getattr(eval_template, "id", "")),
    )
    if build_from_version_enabled():
        eval_template = template_as_of_version(eval_template, resolved_version)
    return eval_template, resolved_version


def _resolve_run_version(custom_eval_config, eval_template):
    """The version a tracer run executes and the template as that version
    sees it: ``(version, template)``.

    A live pin runs that version. A stored pin that no longer applies runs
    the template default, resolved here once so the run and its stamp name
    the same version. No pin returns ``(None, eval_template)``: the caller
    then runs the template's active version (``_prepare_tracer_eval_template``),
    as before pins existed. The same rule as
    ``EvalTemplateVersionManager.resolve_for_metric``. Not best-effort: if
    the pin cannot be read, the run fails rather than quietly running a
    different version.
    """
    from evaluations.engine.instance import with_version_config
    from model_hub.models.evals_metric import EvalTemplateVersion

    live_pin = getattr(custom_eval_config, "live_pinned_version", None)
    pinned_id = getattr(custom_eval_config, "pinned_version_id", None)
    if not callable(live_pin) or not pinned_id:
        return None, eval_template
    if eval_template.template_type == "composite":
        return None, eval_template
    version = live_pin()
    if version is None:
        version = EvalTemplateVersion.objects.db_manager("default").get_default(
            eval_template
        )
    if not isinstance(version, EvalTemplateVersion):
        return None, eval_template
    return version, with_version_config(eval_template, version)


def _run_model(custom_eval_config, run_version, run_template):
    """The model a tracer run is metered and billed as.

    A pinned run executes its version's model, unless the config's
    ``run_config`` sets a model its evaluator accepts as an override: the
    engine applies that override last, so it is the model that runs. With
    no pin this is the config's model, as before pins existed.
    """
    if run_version is None:
        return custom_eval_config.model
    from evaluations.engine.instance import _RUNTIME_ALLOWED_KEYS

    eval_type_id = (run_template.config or {}).get("eval_type_id", "")
    if "model" in _RUNTIME_ALLOWED_KEYS.get(eval_type_id, ()):
        run_config = (custom_eval_config.config or {}).get("run_config") or {}
        if run_config.get("model"):
            return run_config["model"]
    return getattr(run_version, "model", None) or custom_eval_config.model


def _stamp_eval_version(source_config, eval_template, resolved_version=_UNSET):
    """Record which template version produced this usage log.

    Reuses the caller's resolved version when supplied so stamping and execution
    read the same version: a pinned run's version (from ``_resolve_run_version``)
    or the active version ``_prepare_tracer_eval_template`` resolved.
    """
    if resolved_version is _UNSET:
        from evaluations.engine import instance as eval_instance_module
        from evaluations.engine.version_switch import resolve_version_for_tracking

        resolved_version = resolve_version_for_tracking(
            lambda: eval_instance_module.resolve_version(eval_template),
            path="tracer.utils.eval._stamp_eval_version",
            template_id=str(getattr(eval_template, "id", "")),
        )
    if resolved_version is not None:
        source_config["version_id"] = str(resolved_version.id)
        source_config["version_number"] = resolved_version.version_number


# Re-export for backward compat
from tracer.utils.eval_helpers import resolve_eval_config_id  # noqa: F401, E402


# Friendly eval-mapping shorthands used in saved configs. The user-
# facing variable picker (voice projects in particular) lets people map
# variables to things like ``recording_url`` or ``transcript``; the
# actual span attribute written by the ingestion layer depends on the
# provider — Vapi writes ``conversation.recording.stereo``, the GenAI
# semantic convention path writes ``gen_ai.voice.recording.url``, the
# simulator writes ``stereo_recording_url``, etc. Without a resolver
# here each provider would require a hand-written mapping per span.
# When the exact attribute isn't present we probe these fallbacks in
# order — first match wins.
def _walk_dotted_path(root, path):
    """Walk a dotted path through nested dicts/lists; return None on miss."""
    if not isinstance(path, str) or not path:
        return None
    current = root
    for part in path.split("."):
        if current is None:
            return None
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return current


def _walk_raw_log(raw_log: dict, path: str):
    """Walk raw_log with snake_case ↔ camelCase coercion per segment.

    Voice-only fallback in ``_process_mapping``. Bridges FE picker
    snake_case paths (``messages.0.end_time``) to vapi/retell camelCase
    keys (``endTime``). Returns ``_MISSING`` on miss — distinguishing
    that from a legitimate ``None`` matters because voice transcripts
    store real ``null`` for fields like ``duration``/``metadata``.
    """
    if not isinstance(path, str) or not path:
        return _MISSING

    current = raw_log
    for part in path.split("."):
        if isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return _MISSING
            continue
        if not isinstance(current, dict):
            return _MISSING
        if part in current:
            current = current[part]
            continue
        camel = to_camel_case(part)
        if camel != part and camel in current:
            current = current[camel]
            continue
        snake = to_snake_case(part)
        if snake != part and snake in current:
            current = current[snake]
            continue
        return _MISSING
    return current


# Sentinel: ``None`` is a legitimate stored value, so we can't use it for "miss".
_MISSING = object()


def _voice_call_log(span, raw_log: dict, span_attrs: dict) -> dict:
    """The call fields the voice call list and detail show for ``span``.

    Built by the same ``process_raw_logs`` those endpoints use, so a field
    mapped from the call preview (``call_summary``, ``ended_reason``, …)
    resolves to the value the user saw there. A fallback, never a gate:
    returns ``{}`` when the builder cannot read the payload; any other error
    fails the eval. The builder rewrites ``raw_log["messages"]`` in place, so
    it gets a copy and the raw_log walk in ``_process_mapping`` keeps reading
    the stored payload.
    """
    from tracer.services.observability_providers import ObservabilityService

    try:
        processed = ObservabilityService.process_raw_logs(
            deepcopy(raw_log),
            getattr(span, "provider", None),
            span_attributes=span_attrs,
        )
    # What the builder raises on a payload it cannot read: a field of another
    # type or shape, a value it cannot parse or validate (pydantic's
    # ValidationError is a ValueError), or a timestamp past what datetime
    # (OverflowError) or the platform's gmtime (OSError) can represent.
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        OSError,
    ) as e:
        # The payload carries phone numbers and a message can echo it: log the
        # class and sanitized frames only, never the message or exc_info.
        from tfc.utils.safe_traceback import sanitized_exception_traceback

        logger.warning(
            "voice_call_log_unavailable",
            span_id=str(getattr(span, "id", "")),
            error_type=type(e).__name__,
            exception_traceback=sanitized_exception_traceback(e),
        )
        return {}
    return processed if isinstance(processed, dict) else {}


def _build_apicall_output(result, run_warnings):
    """Build the ``APICallLog.config.output`` payload for an eval success.

    Bundles the run warnings into the same payload so the single save below
    carries both the result and the warnings, avoiding the earlier
    double-save (which silently dropped the warning if the second save
    raised).
    """
    payload = {"output": result.value, "reason": result.reason}
    if run_warnings:
        payload["warnings"] = list(run_warnings)
    return payload


def _report_eval_failure(error):
    """Log expected input, config, and user-script eval failures at WARNING.

    Unexpected failures continue logging their class and sanitized frame
    locations at ERROR without echoing raw exception text.
    """
    from agentic_eval.core_evals.fi_utils.exceptions import (
        CodeEvalUserScriptError,
        EvalConfigError,
    )
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
        UnavailableModelError,
    )
    from model_hub.services.provider_key_auth import ProviderKeyRejectedError

    if input_too_large_refusal(error) is not None:
        logger.warning(
            "eval_input_too_large_not_sent", error_code=INPUT_TOO_LARGE_NOT_SENT
        )
        return
    if isinstance(error, UnavailableModelError):
        logger.warning(
            "evaluation_configuration_invalid",
            error_type=type(error).__name__,
            model=error.model_name,
        )
        return
    if isinstance(
        error,
        (EvalConfigError, MissingProviderKeyError, ProviderKeyRejectedError),
    ):
        logger.warning(
            "evaluation_configuration_invalid", error_type=type(error).__name__
        )
        return
    if isinstance(error, CodeEvalUserScriptError):
        logger.warning(
            "evaluation_user_code_failed",
            error_type=type(error).__name__,
            fault_category=error.fault_category,
            language=error.language,
        )
        return
    if isinstance(error, EvalInputError):
        logger.warning("evaluation_input_invalid", error_type=type(error).__name__)
        return
    _log_failure_class("evaluation_run_failed", error)


def _with_fit_warnings(run_warnings, result):
    """Add the Ground Truth warning when the judge sent none of its examples.

    The run carried reference examples, so the pre-run check stayed quiet,
    but the agent evaluator dropped every one to fit its first message
    (``examples_dropped.ground_truth_kept == 0``): the result is uncalibrated
    all the same.
    """
    metadata = getattr(result, "metadata", None)
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except json.JSONDecodeError:
            metadata = None
    dropped = (
        (metadata or {}).get("examples_dropped") if isinstance(metadata, dict) else None
    )
    if not (
        isinstance(dropped, dict)
        and dropped.get("ground_truth")
        and dropped.get("ground_truth_kept") == 0
    ):
        return run_warnings
    warnings = list(run_warnings or [])
    if not any(
        isinstance(w, dict) and w.get("type") == GROUND_TRUTH_NOT_APPLIED_WARNING_TYPE
        for w in warnings
    ):
        warnings.append({"type": GROUND_TRUTH_NOT_APPLIED_WARNING_TYPE})
    return warnings


def _attach_warnings_to_metadata(response, output_metadata, run_warnings):
    """Mirror the run warnings onto the response and EvalLogger metadata."""
    if not run_warnings:
        return
    response["warnings"] = list(run_warnings)
    output_metadata["warnings"] = list(run_warnings)


def _attach_ran_on_model(output_metadata, result):
    """Record the model an agent evaluator's client ran on in the EvalLogger
    metadata. Its readers pick named keys only, so nothing shows it, and the
    response the row keeps still names the configured model."""
    ran_on_model = getattr(getattr(result, "evaluator", None), "ran_on_model", None)
    if isinstance(ran_on_model, str) and ran_on_model:
        output_metadata["ran_on_model"] = ran_on_model


GROUND_TRUTH_NOT_APPLIED_WARNING_TYPE = "ground_truth_not_applied"

GROUND_TRUTH_NOT_APPLIED_MESSAGE = (
    "Ground Truth is enabled on this eval template but no reference examples "
    "reached this run, so the result is uncalibrated. Reference examples "
    "apply to prompt and agent evals; other eval types cannot take them, and "
    "a retrieval that matched no rows leaves the run uncalibrated too. "
    "Ground Truth never supplies 'expected_value'. To provide one, emit it "
    "as a span attribute and map 'expected_value' to that attribute name."
)


def _ground_truth_not_applied_warning(
    eval_template, run_params, *, organization_id, workspace_id
):
    """Warning when GT is embedded and enabled but this run carries none.

    Keying off the injected blocks rather than off the config leaves the
    warning on exactly the runs injection could not cover: evaluator types
    that cannot take the blocks, and retrievals that came back empty.
    Fail-open: a lookup failure returns ``None`` so GT can never block a run.
    """
    if (run_params or {}).get("ground_truth_blocks"):
        return None
    try:
        from model_hub.services.ground_truth_service import GroundTruthService

        if not GroundTruthService.is_enabled_for_template(
            eval_template=eval_template,
            organization_id=organization_id,
            workspace_id=workspace_id,
        ):
            return None
    except Exception as exc:
        logger.warning(
            "ground_truth_not_applied_check_failed",
            template_id=str(getattr(eval_template, "id", "") or ""),
            error_type=type(exc).__name__,
        )
        return None

    return {"type": GROUND_TRUTH_NOT_APPLIED_WARNING_TYPE}


def _collect_run_warnings(
    partial_input_warning, run_params, eval_template, *, organization_id, workspace_id
):
    """Every warning this eval run should carry, in display order."""
    run_warnings = []
    if partial_input_warning:
        run_warnings.append(partial_input_warning)
    gt_warning = _ground_truth_not_applied_warning(
        eval_template,
        run_params,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    if gt_warning:
        run_warnings.append(gt_warning)
    return run_warnings


def _inject_ground_truth(
    run_params, eval_template, eval_type_id, *, organization_id, workspace_id
):
    """Ground Truth few-shot blocks for the Observe simple-eval path.

    Returns a copy so the pristine mapping still reaches ``source_config``.
    Gated on the evaluators that read the blocks: every other type splats its
    kwargs into a bare operation and raises on the unexpected key.
    """
    params = dict(run_params or {})
    try:
        from evaluations.constants import GROUND_TRUTH_AWARE_EVAL_TYPES

        if eval_type_id not in GROUND_TRUTH_AWARE_EVAL_TYPES:
            return params

        from model_hub.services.ground_truth_service import GroundTruthService

        return GroundTruthService.inject_context(
            params,
            eval_template,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
    except Exception as exc:
        logger.warning(
            "ground_truth_injection_skipped",
            template_id=str(getattr(eval_template, "id", "") or ""),
            error_type=type(exc).__name__,
        )
        return params


_METADATA_ATTR = "metadata"
_METADATA_PREFIX = "metadata."


def _metadata_parent_value(span_attrs: dict, candidate: str, literal):
    """Original JSON integer for a ``metadata.<key>`` number derived at ingest.

    Ingest copies top-level scalars of the ``metadata`` JSON string into
    typed ``metadata.<key>`` attributes. Numbers come back from ClickHouse
    as floats, so ``{"retry_count": 3}`` reads as ``3.0`` and would render
    as ``"3.0"``. When the literal is a float and the ``metadata`` parent
    holds the same top-level key as an equal integer, return that integer
    so the mapping renders as the sender wrote it. Anything else (a string,
    bool or int literal, no parent, a different value) keeps the literal,
    so a ``metadata.*`` attribute the sender set explicitly is unchanged.
    """
    if not candidate.startswith(_METADATA_PREFIX) or not isinstance(literal, float):
        return literal
    parent = span_attrs.get(_METADATA_ATTR)
    if isinstance(parent, str):
        try:
            parent = json.loads(parent)
        except (ValueError, RecursionError):
            return literal
    if not isinstance(parent, dict):
        return literal
    key = candidate[len(_METADATA_PREFIX) :]
    if key not in parent:
        return literal
    original = parent[key]
    # Python compares int and float exactly, so an integer past 2**53 never
    # matches a float that only approximates it. ``bool`` is excluded.
    if type(original) is not int or original != literal:
        return literal
    return original


def _resolve_attr(span_attrs: dict, candidate: str):
    """Literal lookup → dotted walk → JSON-parsed parent walk on miss.

    Last step matches the dataset-eval resolver so the trace-eval path
    can resolve picker paths inside JSON-stringified ``input.value`` /
    ``output.value`` flat keys.

    A literal ``metadata.<key>`` number derived from the ``metadata`` JSON
    string resolves to the JSON value (``3``, not ``3.0``); see
    ``_metadata_parent_value``.
    """
    if candidate in span_attrs:
        return _metadata_parent_value(span_attrs, candidate, span_attrs[candidate])
    walked = _walk_dotted_path(span_attrs, candidate)
    if walked is not None:
        return walked

    from model_hub.utils.json_path_resolver import parse_json_safely

    parts = candidate.split(".")
    for split_idx in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:split_idx])
        remainder = ".".join(parts[split_idx:])
        for key in (f"{prefix}.value", prefix):
            if key not in span_attrs:
                continue
            parsed, ok = parse_json_safely(span_attrs[key])
            if not ok:
                continue
            walked = _walk_dotted_path(parsed, remainder)
            if walked is not None:
                return walked
    return _MISSING


_ATTRIBUTE_ALIASES: dict[str, list[str]] = {
    "recording_url": [
        # Vapi ingestion (``tracer.utils.vapi._extract_recording_urls``)
        "conversation.recording.stereo",
        "conversation.recording.mono.combined",
        "conversation.recording.mono.customer",
        "conversation.recording.mono.assistant",
        # GenAI semantic convention (``tracer.utils.semantic_conventions``)
        "gen_ai.voice.recording.stereo_url",
        "gen_ai.voice.recording.url",
        # Simulator (``simulate.temporal.activities.xl``)
        "stereo_recording_url",
        "voice_recording_url",
    ],
    "stereo_recording_url": [
        "conversation.recording.stereo",
        "gen_ai.voice.recording.stereo_url",
    ],
    "customer_recording_url": [
        "conversation.recording.mono.customer",
        "gen_ai.voice.recording.customer_url",
    ],
    "assistant_recording_url": [
        "conversation.recording.mono.assistant",
        "gen_ai.voice.recording.assistant_url",
    ],
    "transcript": [
        "conversation.transcript",
        "gen_ai.voice.transcript",
        "voice_transcript",
        "call.transcript",
        "provider_transcript",
    ],
    "call_summary": [
        "conversation.summary",
        "gen_ai.voice.summary",
    ],
}


# ── Span input/output digest ────────────────────────────────────────────────
#
# ``trace_context`` and ``session_context`` list span ids and metadata only.
# The agent judge could read span content solely by calling ``span_detail``
# on the right ids, and when it did not, a reply that a tool output
# contradicts could pass. The digest below puts the clipped input/output of
# the context's spans into the payload itself (key ``span_io``), so the
# evidence reaches the judge without depending on tool calls.
#
# Size bound (documented contract, also stated in the digest's ``note``):
#   * the serialized ``entries`` stay within SPAN_IO_DIGEST_MAX_CHARS;
#   * spans are kept in priority order: TOOL spans first, then spans with
#     status ERROR, then other non-LLM spans (agent, chain, retriever, ...),
#     then LLM spans. Within a tier the most recent span wins (undated
#     spans last), so trimming removes long LLM chatter before tool evidence;
#   * each input/output/status_message is clipped to at most
#     SPAN_IO_FIELD_MAX_CHARS. Tiers are fitted in priority order: a tier
#     gets the largest clip step at which all of it fits the budget still
#     left, shrinking down to SPAN_IO_FIELD_MIN_CHARS (then dropping its
#     oldest spans) only when it cannot. Lower tiers never force a tool
#     span to be clipped harder;
#   * every clipped value carries an explicit "[clipped ...]" marker, and
#     dropped spans are counted and listed by id (``omitted_span_ids``) so
#     the judge knows where to call ``span_detail`` for the rest.
# The judge prompt resends this text on every agent iteration, so the bound
# is deliberately small (about 3k tokens).
SPAN_IO_DIGEST_MAX_CHARS = 12_000
SPAN_IO_FIELD_MAX_CHARS = 600
SPAN_IO_FIELD_MIN_CHARS = 160
SPAN_IO_OMITTED_IDS_LIMIT = 50
_SPAN_IO_FIELD_STEPS = (
    SPAN_IO_FIELD_MAX_CHARS,
    400,
    280,
    200,
    SPAN_IO_FIELD_MIN_CHARS,
)
_SPAN_IO_LLM_TYPES = frozenset({"llm", "embedding"})
SPAN_IO_DIGEST_NOTE = (
    "Clipped span inputs/outputs from this context, chosen deterministically "
    f"within {SPAN_IO_DIGEST_MAX_CHARS} characters: tool spans first, then "
    "error spans, then other non-LLM spans, then LLM spans. Values marked "
    "'[clipped' and spans listed in omitted_span_ids are incomplete; read "
    "them in full with explore_trace span_detail."
)
# Cap for the input/output carried inside ``span_context`` itself. Below the
# 4,000 characters explore_trace ``get`` shows of one value, so a clipped
# value still ends with its "[clipped, N chars total]" marker when read.
SPAN_CONTEXT_IO_MAX_CHARS = 3_900

# Session read behind a digest-carrying ``session_context``
# (``CHSpanReader.list_by_session_bounded``). At most this many span rows are
# read, tool spans first, then error spans, then other non-LLM spans, then LLM
# spans, newest first in each group; the digest itself shows well under a
# hundred of them, so 2,000 leaves the evidence untouched for any ordinary
# session while bounding the read for a runaway one. When the cap bites, the
# context and its digest both say "truncated: N of M spans", and the
# session totals cover the N spans read.
SESSION_CONTEXT_SPAN_READ_CAP = 2_000
# Input/output cut in ClickHouse for that read. Larger than any clip the
# digest applies (SPAN_IO_FIELD_MAX_CHARS), so the digest decides what shows.
SESSION_CONTEXT_IO_READ_MAX_CHARS = 2_000
# The same bounds for the trace read behind a digest-carrying
# ``trace_context`` (``CHSpanReader.list_by_trace_bounded``), in eval tasks
# and in Test Evaluation. When the cap bites, the context and its digest say
# "truncated: N of M spans" and the trace totals cover the N spans read.
TRACE_CONTEXT_SPAN_READ_CAP = SESSION_CONTEXT_SPAN_READ_CAP
TRACE_CONTEXT_IO_READ_MAX_CHARS = SESSION_CONTEXT_IO_READ_MAX_CHARS


def _span_io_text(value) -> str:
    """A span input/output as plain text: JSON strings stay as they are."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return str(value)


def _clip_span_io(
    text: str, limit: int, *, maybe_longer: bool = False
) -> tuple[str, bool]:
    """``text`` cut to ``limit`` with a marker. ``maybe_longer``: the text was
    already cut where it was read, so its length is only a lower bound."""
    if len(text) <= limit:
        return text, False
    total = f"at least {len(text)}" if maybe_longer else str(len(text))
    return f"{text[:limit]} [clipped, {total} chars total]", True


def _span_io_tier(span) -> int:
    kind = str(getattr(span, "observation_type", "") or "").lower()
    if kind == "tool":
        return 0
    if str(getattr(span, "status", "") or "").upper() == "ERROR":
        return 1
    if kind not in _SPAN_IO_LLM_TYPES:
        return 2
    return 3


def _span_sort_time(span) -> tuple[bool, datetime]:
    start = getattr(span, "start_time", None)
    return _created_sort_key(start if isinstance(start, datetime) else None)


def _span_newest_first_key(span) -> tuple[bool, datetime]:
    """Sort key for ``reverse=True``: dated spans newest first, undated last."""
    undated, start = _span_sort_time(span)
    return (not undated, start)


def build_span_io_digest(
    spans, *, source_clip_chars: int | None = None, read_note: str | None = None
) -> dict:
    """Bounded, deterministic digest of span inputs/outputs for the eval judge.

    ``spans`` are span rows (ClickHouse ``CHSpan`` or span-shaped objects)
    already read for the context; no extra read happens here. See the
    module comment above SPAN_IO_DIGEST_MAX_CHARS for the size contract.

    ``source_clip_chars``: the read already cut input/output to this many
    characters, so a value that long reports its length as a lower bound.
    ``read_note``: set when the read itself was capped ("truncated: N of M
    spans ..."); carried as ``read_note`` and shown to the judge.
    """
    candidates = []
    for span in spans or ():
        raw_input = _span_io_text(getattr(span, "input", None))
        raw_output = _span_io_text(getattr(span, "output", None))
        is_error = str(getattr(span, "status", "") or "").upper() == "ERROR"
        if not (raw_input or raw_output or is_error):
            continue
        candidates.append((span, raw_input, raw_output))

    # Priority order: tier, then newest first inside a tier, undated spans
    # last (the stable sort keeps the read order for equal start times).
    by_tier: dict[int, list] = {}
    for cand in candidates:
        by_tier.setdefault(_span_io_tier(cand[0]), []).append(cand)
    ranked_tiers = [
        sorted(
            by_tier[tier],
            key=lambda c: _span_newest_first_key(c[0]),
            reverse=True,
        )
        for tier in sorted(by_tier)
    ]

    def _cut_at_source(text: str) -> bool:
        return source_clip_chars is not None and len(text) >= source_clip_chars

    def _entry(span, raw_input, raw_output, limit):
        clipped_any = False
        entry = {
            "span_id": str(getattr(span, "id", "") or ""),
            "trace_id": str(getattr(span, "trace_id", "") or "") or None,
            "name": getattr(span, "name", None),
            "type": str(getattr(span, "observation_type", "") or "") or None,
            "status": getattr(span, "status", None) or None,
        }
        status_message = _span_io_text(getattr(span, "status_message", None))
        if status_message:
            entry["status_message"], c = _clip_span_io(status_message, limit)
            clipped_any = clipped_any or c
        entry["input"], c = _clip_span_io(
            raw_input, limit, maybe_longer=_cut_at_source(raw_input)
        )
        clipped_any = clipped_any or c
        entry["output"], c = _clip_span_io(
            raw_output, limit, maybe_longer=_cut_at_source(raw_output)
        )
        clipped_any = clipped_any or c
        if clipped_any:
            entry["clipped"] = True
        return entry

    def _size(entry) -> int:
        return len(json.dumps(entry, default=str, ensure_ascii=False)) + 2

    # Tiers are fitted in priority order, each at the largest per-field clip
    # at which the whole tier fits the budget still left (else the smallest,
    # newest first). Tool spans are therefore clipped only when tool spans
    # alone exceed the budget; lower tiers shrink or are dropped first.
    kept: list = []
    omitted: list = []
    used = 0
    largest_limit_used = None
    for tier_cands in ranked_tiers:
        remaining = SPAN_IO_DIGEST_MAX_CHARS - used
        tier_limit = _SPAN_IO_FIELD_STEPS[-1]
        for limit in _SPAN_IO_FIELD_STEPS:
            total = 0
            for cand in tier_cands:
                total += _size(_entry(cand[0], cand[1], cand[2], limit))
                if total > remaining:
                    break
            else:
                tier_limit = limit
                break
        for cand in tier_cands:
            entry = _entry(cand[0], cand[1], cand[2], tier_limit)
            size = _size(entry)
            if used + size <= SPAN_IO_DIGEST_MAX_CHARS:
                kept.append((cand[0], entry))
                used += size
                if largest_limit_used is None or tier_limit > largest_limit_used:
                    largest_limit_used = tier_limit
            else:
                omitted.append(entry["span_id"])

    # Present the kept spans in time order so the judge reads them as a story.
    kept.sort(key=lambda pair: _span_sort_time(pair[0]))
    entries = [entry for _span, entry in kept]
    digest = {
        "note": SPAN_IO_DIGEST_NOTE,
        "max_chars": SPAN_IO_DIGEST_MAX_CHARS,
        # No shown field is longer than this (plus the clip marker); lower
        # tiers may be clipped harder.
        "field_max_chars": largest_limit_used or SPAN_IO_FIELD_MAX_CHARS,
        "spans_considered": len(candidates),
        "spans_included": len(entries),
        "spans_omitted": len(omitted),
        "omitted_span_ids": omitted[:SPAN_IO_OMITTED_IDS_LIMIT],
        "truncated": bool(read_note)
        or bool(omitted)
        or any(e.get("clipped") for e in entries),
        "entries": entries,
    }
    if read_note:
        digest["read_note"] = read_note
    return digest


def _session_read_note(read: int, total: int) -> str | None:
    """The "truncated: N of M spans" note for a capped session read."""
    if total <= read:
        return None
    return (
        f"truncated: {read} of {total} spans read (cap "
        f"{SESSION_CONTEXT_SPAN_READ_CAP}; tool spans first, then error spans, "
        "then other non-LLM spans, then LLM spans, newest first). Session "
        "totals, cost coverage and per-trace span lists cover the spans read "
        "only; use explore_trace for the rest."
    )


def trace_read_note(read: int, total: int) -> str | None:
    """The "truncated: N of M spans" note for a capped trace read."""
    if total <= read:
        return None
    return (
        f"truncated: {read} of {total} spans read (cap "
        f"{TRACE_CONTEXT_SPAN_READ_CAP}; tool spans first, then error spans, "
        "then other non-LLM spans, then LLM spans, newest first). Trace "
        "totals and the span list cover the spans read only; use "
        "explore_trace for the rest."
    )


def _effective_data_injection(custom_eval_config, eval_template) -> dict:
    """Return the normalized data_injection flags for an attachment.

    Same precedence the engine uses to configure the evaluator: an explicit
    ``run_config.data_injection`` on the attachment wins (even when it turns
    flags off); otherwise the template's own ``data_injection`` applies.
    """
    run_config = (custom_eval_config.config or {}).get("run_config") or {}
    override = run_config.get("data_injection")
    if override is not None:
        return _di_normalize(override)
    template_config = getattr(eval_template, "config", None) or {}
    return _di_normalize(template_config.get("data_injection"))


def build_span_context(
    span,
    *,
    anchor_span_id: str | None = None,
    include_io: bool = False,
    whole_io: bool = False,
) -> dict:
    """Build the ``span_context`` payload that AgentEvaluator receives.

    Identical shape across span / trace / session handlers so the agent
    sees a consistent dict regardless of which surface triggered the eval.
    ``cost`` is float-coerced because the ORM returns a Decimal — JSON
    serialization would otherwise fail. With ``include_io`` (the context
    digest is on), ``input`` / ``output`` carry the span's own content,
    clipped to SPAN_CONTEXT_IO_MAX_CHARS with an explicit marker. A v2 judge
    gets them whole (``whole_io``): it reads long values in parts, and this copy
    is the only one it can read of the span it judges.
    """
    payload = {
        "id": str(getattr(span, "id", "") or ""),
        "name": getattr(span, "name", None),
        "observation_type": getattr(span, "observation_type", None),
        "status": getattr(span, "status", None),
        "status_message": getattr(span, "status_message", None),
        "model": getattr(span, "model", None),
        "latency_ms": getattr(span, "latency_ms", None),
        "total_tokens": getattr(span, "total_tokens", None),
        "cost": (float(span.cost) if getattr(span, "cost", None) is not None else None),
    }
    if include_io:
        span_input = _span_io_text(getattr(span, "input", None))
        span_output = _span_io_text(getattr(span, "output", None))
        if not whole_io:
            span_input, _ = _clip_span_io(span_input, SPAN_CONTEXT_IO_MAX_CHARS)
            span_output, _ = _clip_span_io(span_output, SPAN_CONTEXT_IO_MAX_CHARS)
        payload["input"] = span_input or None
        payload["output"] = span_output or None
    return payload


def _tool_call_evidence(attrs: object) -> dict:
    """Extract tool-call correlation metadata without exposing arguments."""
    if not isinstance(attrs, dict):
        return {}

    evidence = {}
    for key, value in attrs.items():
        normalized = str(key).lower()
        is_call_id = normalized in {
            "tool_call.id",
            "gen_ai.tool.call.id",
        } or normalized.endswith(".tool_call.id")
        is_tool_name = (
            normalized in {"tool.name", "gen_ai.tool.name"}
            or normalized.endswith(".tool.name")
            or normalized.endswith(".tool_call.function.name")
        )
        is_retry_link = normalized == "fi.tool.retry_of"
        if (is_call_id or is_tool_name or is_retry_link) and value is not None:
            evidence[str(key)] = str(value)

    return evidence


def build_trace_context(
    trace, *, anchor_span_id: str | None = None, digest: bool = False
) -> dict | None:
    """Build the ``trace_context`` payload that AgentEvaluator receives.

    Includes span aggregates (count, error count, tokens, latency) AND an
    inline list of span identifiers so the agent can drill into spans via
    ``span_detail`` directly — no preliminary ``list_trace_spans`` call
    required. Span list capped at 200 to bound payload size; aggregates
    cover the full trace. Each span also carries ``tool_call_evidence``
    (tool-call ids, tool names and ``fi.tool.retry_of`` links, never tool
    arguments). ``digest`` adds bounded span input/output context.

    ``anchor_span_id`` is set by the span handler to pin the originating
    span — null for trace-level evals. Aggregate query failures fall back
    to empty values rather than raising; the eval continues without the
    optional context fields.

    ``digest`` adds ``span_io`` (see build_span_io_digest) and reads the
    spans through the capped, lean ``list_by_trace_bounded``
    (TRACE_CONTEXT_SPAN_READ_CAP rows, no heavy JSON columns, input/output
    cut at TRACE_CONTEXT_IO_READ_MAX_CHARS). When the cap bites, the payload
    carries ``span_read_truncated`` and the totals cover the spans read.
    Without it the read and the payload are the ones from before the digest
    existed.

    With ``digest``, a span read that failed or could not be scoped (no
    trace id or project) returns None instead of an empty payload: an empty
    ``span_io`` would tell the judge that no span recorded anything. The
    caller then omits the context (the judge is told it is missing) and the
    run cache does not keep the failure. A read that succeeds with no spans
    still returns the payload.
    """
    _read_failed = False
    _read_error: str | None = None
    _read_note: str | None = None
    _span_evidence_available = False
    _spans_truncated = False

    try:
        # Read from CH 25.3 (was ObservationSpan.objects.filter(trace=trace,
        # deleted=False).aggregate(...) + .order_by("start_time").values(...)).
        # CHSpanReader.list_by_trace already filters is_deleted=0 and orders
        # by start_time, id; we aggregate in Python so we can preserve the
        # Count(filter=Q(status='ERROR')) shape without a new reader method.
        # Per-trace span count is bounded (UI/agent already caps display at
        # 200) so a single pass over the rows is cheap.
        from tracer.services.clickhouse.query_builders.trace_usage import (
            repeated_usage_summary_ids,
        )
        from tracer.services.clickhouse.v2 import get_reader
        from tracer.services.clickhouse.v2.span_reader import merge_span_attributes

        trace_id = getattr(trace, "id", None)
        project_id = getattr(trace, "project_id", None)
        _ch_spans: list = []

        if trace_id is None or not project_id:
            # Without the trace's project there is no tenant to read in: the
            # same trace id can exist in another project or organization.
            _agg, _spans = {}, []
            _read_failed = True
        else:
            with get_reader() as reader:
                if digest:
                    _page = reader.list_by_trace_bounded(
                        str(trace_id),
                        limit=TRACE_CONTEXT_SPAN_READ_CAP,
                        io_max_chars=TRACE_CONTEXT_IO_READ_MAX_CHARS,
                        project_id=str(project_id),
                    )
                    _ch_spans = list(_page.spans)
                    _read_note = trace_read_note(len(_ch_spans), _page.total)
                else:
                    _ch_spans = reader.list_by_trace(
                        str(trace_id), project_id=str(project_id)
                    )

            _span_evidence_available = True
            _spans_truncated = len(_ch_spans) > 200 or _read_note is not None

            _span_count = len(_ch_spans)
            _error_count = sum(1 for s in _ch_spans if s.status == "ERROR")
            repeated_ids = repeated_usage_summary_ids([vars(s) for s in _ch_spans])
            _total_tokens = 0
            _total_cost = 0.0
            _known_cost_facts = 0
            _unknown_cost_facts = 0
            for s in _ch_spans:
                additive = s.attrs_string.get("fi.usage.contribution") != "none" and (
                    s.observation_type == "llm" or s.id not in repeated_ids
                )
                if additive:
                    _total_tokens += s.total_tokens or 0
                cost, known_cost, unknown_cost = _span_cost_accounting(
                    s, additive=additive
                )
                _total_cost += cost
                _known_cost_facts += int(known_cost)
                _unknown_cost_facts += int(unknown_cost)
            _total_latency = sum((s.latency_ms or 0) for s in _ch_spans)
            _agg = {
                "span_count": _span_count,
                "error_count": _error_count,
                "total_tokens": _total_tokens,
                "total_latency_ms": _total_latency,
                "total_cost": _total_cost,
                "known_cost_facts": _known_cost_facts,
                "unknown_cost_facts": _unknown_cost_facts,
            }

            _span_evidence_failed = False

            def _safe_span_evidence(span) -> dict:
                nonlocal _span_evidence_failed
                try:
                    attrs = merge_span_attributes(
                        span.attrs_string,
                        span.attrs_number,
                        span.attrs_bool,
                        span.attributes_extra,
                    )
                    return _tool_call_evidence(attrs)
                except Exception:  # noqa: BLE001 - evidence is optional; flag it unavailable
                    _span_evidence_failed = True
                    return {}

            _spans = [
                {
                    "id": s.id,
                    "name": s.name,
                    "observation_type": s.observation_type,
                    "status": s.status,
                    "parent_span_id": s.parent_span_id or None,
                    "tool_call_evidence": _safe_span_evidence(s),
                }
                for s in _ch_spans[:200]
            ]
            if _span_evidence_failed:
                _span_evidence_available = False

    except Exception as e:  # noqa: BLE001 - CH read; digest path returns None
        _agg, _spans, _ch_spans = {}, [], []
        _read_failed = True
        _read_error = type(e).__name__
        _span_evidence_available = False
        _spans_truncated = False

    if digest and _read_failed:
        logger.warning(
            "agent_eval_trace_context_unavailable",
            trace_id=str(getattr(trace, "id", "") or ""),
            scoped=bool(getattr(trace, "project_id", None)),
            error_type=_read_error,
        )
        return None

    _created_at = getattr(trace, "created_at", None)
    _agg_cost = float(_agg.get("total_cost") or 0.0)
    _agg_known = int(_agg.get("known_cost_facts") or 0)
    _agg_unknown = int(_agg.get("unknown_cost_facts") or 0)
    _trace_cost_note = (
        (
            "Incomplete cost: total_cost is NOT a complete total. "
            "It is a numeric compatibility amount (rounded known subtotal). "
            "Unknown price is not free. "
            if _agg_unknown
            else ""
        )
        + "Costs describe observed additive usage only, excluding source "
        "summaries; monetary coverage does not prove capture completeness."
    )
    if _read_note:
        _trace_cost_note = (
            "Partial read: totals cover only the spans read. " + _trace_cost_note
        )
    payload = {
        "id": str(getattr(trace, "id", "") or ""),
        "name": getattr(trace, "name", None),
        "created_at": _created_at.isoformat() if _created_at else None,
        "span_count": _agg.get("span_count") or 0,
        "error_count": _agg.get("error_count") or 0,
        "total_tokens": _agg.get("total_tokens") or 0,
        "total_latency_ms": _agg.get("total_latency_ms") or 0,
        "total_cost": float(round(_agg_cost, 6)) if _agg_cost else 0,
        "cost_coverage": _context_cost_coverage(
            _agg_cost,
            _agg_known,
            _agg_unknown,
            read_truncated=bool(_read_note),
        ),
        "cost_note": _trace_cost_note,
        "has_error": bool(_agg.get("error_count") or 0),
        "span_evidence_available": _span_evidence_available,
        "spans_truncated": _spans_truncated,
        "spans": [
            {
                "id": str(s["id"]),
                "name": s.get("name"),
                "observation_type": s.get("observation_type"),
                "status": s.get("status"),
                "parent_span_id": (
                    str(s["parent_span_id"]) if s.get("parent_span_id") else None
                ),
                "tool_call_evidence": s.get("tool_call_evidence") or {},
            }
            for s in _spans
        ],
    }
    if digest:
        if _read_note:
            payload["span_read_truncated"] = _read_note
        # Clipped span inputs/outputs (tool spans first), bounded; see
        # build_span_io_digest.
        payload["span_io"] = build_span_io_digest(
            _ch_spans,
            source_clip_chars=TRACE_CONTEXT_IO_READ_MAX_CHARS,
            read_note=_read_note,
        )
    if anchor_span_id is not None:
        payload["span_id"] = anchor_span_id
    return payload


_SESSION_CONTEXT_TRACE_LIMIT = 100


def _created_sort_key(value) -> tuple[bool, datetime]:
    """Order traces by creation time, undated last, naive values read as UTC."""
    if value is None:
        return (True, datetime.min.replace(tzinfo=UTC))
    if value.tzinfo is None:
        return (False, value.replace(tzinfo=UTC))
    return (False, value.astimezone(UTC))


class _SpanDerivedTrace:
    """A session trace with no Postgres ``Trace`` row, described by its spans.

    Traces ingested through the collector exist only in ClickHouse. The
    session context still lists them: the name of the root span (else the
    earliest span), the earliest span start as the creation time.
    """

    error = None

    def __init__(self, trace_id: str):
        self.id = trace_id
        self.created_at: datetime | None = None
        self._root_name: str | None = None
        self._earliest_name: str | None = None

    @property
    def name(self):
        return self._root_name or self._earliest_name

    def observe(self, span) -> None:
        start = getattr(span, "start_time", None)
        if not getattr(span, "parent_span_id", None) and self._root_name is None:
            self._root_name = getattr(span, "name", None)
        if start is not None and (
            self.created_at is None
            or _created_sort_key(start) < _created_sort_key(self.created_at)
        ):
            self.created_at = start
            self._earliest_name = getattr(span, "name", None)


def _session_trace_page(trace_qs, session_trace_ids, ch_spans):
    """The session's live traces, oldest first, capped for the prompt.

    Returns ``(page, trace_count)``. A trace with a live Postgres row keeps
    that row; one without (collector ingestion writes ClickHouse only) is
    described by its spans. ``session_trace_ids`` already holds only traces
    with live spans.
    """
    pg_page = list(trace_qs.order_by("created_at")[:_SESSION_CONTEXT_TRACE_LIMIT])
    pg_count = trace_qs.count()
    if pg_count > len(pg_page):
        pg_ids = {str(tid) for tid in trace_qs.values_list("id", flat=True)}
    else:
        pg_ids = {str(t.id) for t in pg_page}
    span_derived = {
        tid: _SpanDerivedTrace(tid)
        for tid in dict.fromkeys(str(t) for t in session_trace_ids)
        if tid not in pg_ids
    }
    for span in ch_spans:
        derived = span_derived.get(str(span.trace_id))
        if derived is not None:
            derived.observe(span)
    page = sorted(
        [*pg_page, *span_derived.values()],
        key=lambda t: _created_sort_key(getattr(t, "created_at", None)),
    )
    return page[:_SESSION_CONTEXT_TRACE_LIMIT], pg_count + len(span_derived)


def _span_cost_accounting(span, *, additive: bool) -> tuple[float, bool, bool]:
    """Return ``(known_cost, is_known_fact, is_unknown_fact)`` for one span.

    Mirrors ``usage_coverage_sql``: ``None`` alone does not invent unknown
    pricing for unmarked legacy or tokenless activity.
    """
    attrs = getattr(span, "attrs_string", None) or {}
    cost_raw = getattr(span, "cost", None)
    has_usage = (
        (getattr(span, "total_tokens", None) or 0) > 0
        or (getattr(span, "prompt_tokens", None) or 0) > 0
        or (getattr(span, "completion_tokens", None) or 0) > 0
        or getattr(span, "observation_type", None) == "llm"
        or attrs.get("fi.usage.scope") == "turn"
    )
    unknown_cost = additive and has_usage and attrs.get("fi.cost.kind") == "unknown"
    known_cost = (
        additive
        and not unknown_cost
        and (
            has_usage
            or cost_raw not in (None, 0)
            or attrs.get("fi.cost.kind") in ("provider_reported", "estimated")
        )
    )
    cost = float(cost_raw or 0.0) if known_cost else 0.0
    return cost, known_cost, unknown_cost


def _context_cost_coverage(
    subtotal: float, known: int, unknown: int, *, read_truncated: bool = False
) -> "CostCoverage":
    """``read_truncated``: the span read was capped, so spans were left out
    and the facts counted are not all of them; never "complete" then."""
    status: Literal["complete", "partial", "unknown"] = (
        "complete" if not unknown else "partial" if known else "unknown"
    )
    if read_truncated and status == "complete":
        status = "partial" if known else "unknown"
    return {
        "status": status,
        "known_subtotal": subtotal,
        "known_fact_count": known,
        "unknown_fact_count": unknown,
    }


def build_session_context(
    session, *, digest: bool = False, capped: bool | None = None
) -> dict | None:
    """Build the ``session_context`` payload that AgentEvaluator receives.

    Same shape the playground produces (model_hub/views/separate_evals.py),
    so the agent gets a consistent payload regardless of which surface
    triggered the eval. Returns None on lookup/aggregation failure rather
    than raising — the eval continues without the optional context.

    ``capped`` (default: same as ``digest``) reads the session's spans
    through the capped, lean ``list_by_session_bounded``
    (SESSION_CONTEXT_SPAN_READ_CAP rows, input/output cut at
    SESSION_CONTEXT_IO_READ_MAX_CHARS). When the cap bites, the payload
    carries ``span_read_truncated`` and the totals cover the spans read.
    ``digest`` adds ``span_io`` (see build_span_io_digest). With neither,
    the read and the payload are the ones from before the digest existed.
    With ``digest``, a session with no id or project returns None (no read):
    an empty ``span_io`` would read as "no span recorded anything".
    """
    if capped is None:
        capped = digest
    if session is None:
        return None

    try:
        from tracer.models.trace import Trace
        from tracer.services.clickhouse.query_builders.trace_usage import (
            repeated_usage_summary_ids,
        )
        from tracer.services.clickhouse.v2 import get_reader

        # Derive the session's trace set from CH spans, NOT the ``Trace.session``
        # reverse FK (Slice D, DESIGN §5 / PG_ORM_READ_MIGRATION): post-flip that
        # FK is ``None`` for EVERY trace (only spans carry ``trace_session_id``),
        # so ``Trace.objects.filter(session=session)`` returns EMPTY for ALL
        # sessions. ``session_trace_ids`` resolves the input id AND each span's id
        # new→old (remap-aware), so a straddler yields its old∪new spans' traces as
        # ONE set and a net-new session (no PG row) yields its real trace set.
        # ``session`` here is either a saved PG ``TraceSession`` (span/trace-level
        # callers) or the unsaved vehicle ``evaluate_trace_session_observe`` builds
        # — both carry ``.id`` and the owning ``.project_id``. Trace itself is
        # still PG, so the ids drive a PG ``id__in`` filter (Trace is never
        # re-keyed; only the session surrogate).
        session_id = getattr(session, "id", None)
        project_id = getattr(session, "project_id", None)
        if digest and (session_id is None or project_id is None):
            # No session or project to read in: with the digest an empty
            # ``span_io`` would tell the judge no span recorded anything, so
            # the context is left out instead (as for a failed read).
            logger.warning(
                "build_session_context_unscoped",
                session_id=str(session_id),
                scoped=project_id is not None,
            )
            return None
        if session_id is None or project_id is None:
            _session_trace_ids: list[str] = []
        else:
            with get_reader() as reader:
                _session_trace_ids = reader.session_trace_ids(
                    str(project_id), str(session_id)
                )
        trace_qs = Trace.objects.filter(
            project_id=project_id,
            id__in=_session_trace_ids,
            deleted=False,
        )

        # Read from CH 25.3 (was three separate ObservationSpan.objects
        # queries: session-wide aggregate, per-trace aggregate, per-trace
        # span listing). list_by_session covers the same row set as the
        # original ObservationSpan.objects.filter(trace__in=trace_qs,
        # deleted=False) — soft-deleted traces cascade to spans (see
        # _soft_delete_trace_tree in tracer/views/trace.py) and
        # CHSpanReader filters is_deleted=0. The session aggregate is
        # computed over the FULL row set (matching the original ORM
        # aggregate which was not capped); the per-trace breakdown and
        # the inline span list are only populated for traces in the
        # 100-trace page so trace_summaries below still iterates the
        # capped set. (``session_id`` resolved once at the top of the try.)
        # ``list_by_session`` matches the RAW input ``session_id`` (it resolves
        # each span new→old and compares to this id), whereas ``session_trace_ids``
        # above resolves the INPUT id too. They agree because every caller of this
        # path hands a SURVIVOR (old) or NET-NEW id, never a straddler's raw NEW id
        # (the session list/detail surfaces resolved/old ids — trace_session.py — and
        # the eval session vehicle is built with the survivor/net-new id); for those
        # the input resolves to itself, so both reads see the same session. (A
        # straddler's NEW id would split here — empty span-agg vs full trace set —
        # but no entry point produces one.)
        _read_note = None
        if session_id is None or project_id is None:
            _ch_spans = []
        elif capped:
            with get_reader() as reader:
                _page = reader.list_by_session_bounded(
                    str(session_id),
                    limit=SESSION_CONTEXT_SPAN_READ_CAP,
                    io_max_chars=SESSION_CONTEXT_IO_READ_MAX_CHARS,
                    project_id=str(project_id),
                )
                if hasattr(_page, "spans") and isinstance(_page.spans, (list, tuple)):
                    _ch_spans = list(_page.spans)
                    _read_note = _session_read_note(len(_ch_spans), _page.total)
                else:
                    _ch_spans = reader.list_by_session(
                        str(session_id),
                        project_id=str(project_id),
                    )
        else:
            with get_reader() as reader:
                _ch_spans = reader.list_by_session(
                    str(session_id),
                    project_id=(str(project_id) if project_id is not None else None),
                )

        # Cap at 100 traces for the in-prompt summary; the agent uses
        # explore_trace for deeper drill-down. A trace with no Postgres row
        # (collector ingestion writes ClickHouse only) is listed from its
        # spans instead of being dropped (TH-11001).
        traces_page, _trace_count = _session_trace_page(
            trace_qs, _session_trace_ids, _ch_spans
        )
        # Stringified, as a set, so the per-trace bucket lookups below stay
        # O(1) and match the str trace_id CH returns on each span row.
        _page_trace_id_strs = {str(t.id) for t in traces_page}

        # Scope the proof to each trace, including descendant LLMs under
        # tokenless event-loop spans. Reuse the already-selected live rows.
        usage_by_trace: dict = {}
        for s in _ch_spans:
            usage_by_trace.setdefault(s.trace_id, []).append(vars(s))
        repeated_by_trace = {
            trace_id: repeated_usage_summary_ids(rows)
            for trace_id, rows in usage_by_trace.items()
        }

        _start_time = None
        _end_time = None
        _total_spans = 0
        _error_count = 0
        _total_tokens = 0
        _total_cost = 0.0
        _known_cost_facts = 0
        _unknown_cost_facts = 0
        per_trace: dict = {}
        spans_by_trace: dict = {}
        for s in _ch_spans:
            # Session totals span every trace; this matches the original
            # filter(trace__in=trace_qs).aggregate(...) which had no
            # 100-trace cap.
            _total_spans += 1
            if s.status == "ERROR":
                _error_count += 1
            attrs = s.attrs_string
            additive = attrs.get("fi.usage.contribution") != "none" and not (
                s.observation_type != "llm"
                and s.id in repeated_by_trace.get(s.trace_id, set())
            )
            # Same billable predicate as usage_coverage_sql; None alone does not
            # invent unknown pricing for unmarked legacy or tokenless activity.
            has_usage = (
                (s.total_tokens or 0) > 0
                or (s.prompt_tokens or 0) > 0
                or (s.completion_tokens or 0) > 0
                or s.observation_type == "llm"
                or attrs.get("fi.usage.scope") == "turn"
            )
            unknown_cost = (
                additive and has_usage and attrs.get("fi.cost.kind") == "unknown"
            )
            known_cost = (
                additive
                and not unknown_cost
                and (
                    has_usage
                    or s.cost not in (None, 0)
                    or attrs.get("fi.cost.kind") in ("provider_reported", "estimated")
                )
            )
            tokens = (s.total_tokens or 0) if additive else 0
            cost = float(s.cost or 0.0) if known_cost else 0.0
            _total_tokens += tokens
            _total_cost += cost
            _known_cost_facts += int(known_cost)
            _unknown_cost_facts += int(unknown_cost)
            if s.start_time and (_start_time is None or s.start_time < _start_time):
                _start_time = s.start_time
            if s.end_time and (_end_time is None or s.end_time > _end_time):
                _end_time = s.end_time

            # Per-trace breakdown + inline span listing are scoped to the
            # traces in the page so the payload size stays bounded.
            if s.trace_id not in _page_trace_id_strs:
                continue
            agg = per_trace.setdefault(
                s.trace_id,
                {
                    "trace_id": s.trace_id,
                    "span_count": 0,
                    "error_count": 0,
                    "total_tokens": 0,
                    "total_latency": 0,
                    "known_subtotal": 0.0,
                    "known_fact_count": 0,
                    "unknown_fact_count": 0,
                },
            )
            agg["span_count"] += 1
            if s.status == "ERROR":
                agg["error_count"] += 1
            agg["total_tokens"] += tokens
            agg["total_latency"] += s.latency_ms or 0
            agg["known_subtotal"] += cost
            agg["known_fact_count"] += int(known_cost)
            agg["unknown_fact_count"] += int(unknown_cost)

            bucket = spans_by_trace.setdefault(s.trace_id, [])
            if len(bucket) >= 50:
                continue
            bucket.append(
                {
                    "id": str(s.id),
                    "name": s.name,
                    "observation_type": s.observation_type,
                    "status": s.status,
                    "parent_span_id": (
                        str(s.parent_span_id) if s.parent_span_id else None
                    ),
                }
            )

        sess_agg = {
            "total_spans": _total_spans,
            "error_count": _error_count,
            "total_tokens": _total_tokens,
            "total_cost": _total_cost,
            "start_time": _start_time,
            "end_time": _end_time,
        }

        trace_summaries = []
        for t in traces_page:
            # getattr guards against incomplete Trace rows (None on nullable
            # columns from in-flight ingests or older surfaces).
            t_id = getattr(t, "id", None)
            if t_id is None:
                continue
            # CH returns trace_id as a string, but Trace.id is a UUID — look
            # up per_trace / spans_by_trace by the stringified id so the join
            # works regardless of source type.
            t_id_key = str(t_id)
            t_created = getattr(t, "created_at", None)
            t_error = getattr(t, "error", None)
            agg = per_trace.get(t_id_key, {})
            err_count = agg.get("error_count") or 0
            trace_summaries.append(
                {
                    "id": str(t_id),
                    "name": getattr(t, "name", None),
                    "created_at": t_created.isoformat() if t_created else None,
                    "span_count": agg.get("span_count") or 0,
                    "error_count": err_count,
                    "total_tokens": agg.get("total_tokens") or 0,
                    "total_latency_ms": agg.get("total_latency") or 0,
                    "has_error": bool(t_error or err_count > 0),
                    "cost_coverage": _context_cost_coverage(
                        agg.get("known_subtotal", 0.0),
                        agg.get("known_fact_count", 0),
                        agg.get("unknown_fact_count", 0),
                        read_truncated=bool(_read_note),
                    ),
                    "spans": spans_by_trace.get(t_id_key, []),
                }
            )

        start = sess_agg["start_time"]
        end = sess_agg["end_time"]
        duration = (end - start).total_seconds() if start and end else None

        payload = {
            "id": str(session.id),
            "name": session.name,
            "project_id": (str(session.project_id) if session.project_id else None),
            "bookmarked": session.bookmarked,
            "created_at": (
                session.created_at.isoformat() if session.created_at else None
            ),
            "trace_count": _trace_count,
            "total_spans": sess_agg["total_spans"] or 0,
            "error_count": sess_agg["error_count"] or 0,
            "total_tokens": sess_agg["total_tokens"] or 0,
            "total_cost": (
                float(round(sess_agg["total_cost"], 6)) if sess_agg["total_cost"] else 0
            ),
            "cost_coverage": _context_cost_coverage(
                _total_cost,
                _known_cost_facts,
                _unknown_cost_facts,
                read_truncated=bool(_read_note),
            ),
            "cost_note": (
                # The explorer's session summary previews only 60 characters.
                # Put the incomplete-price warning first, not after the caveat.
                (
                    "Incomplete cost: total_cost is NOT a complete total. "
                    "It is a numeric compatibility amount (rounded known subtotal). "
                    "Unknown price is not free. "
                    if _unknown_cost_facts
                    else ""
                )
                + "Costs describe observed additive usage only, excluding source "
                "summaries; monetary coverage does not prove capture completeness. "
                "Per-trace cost_coverage.known_subtotal is also a subtotal, not a "
                "complete price unless that trace's monetary coverage is complete."
            ),
            "start_time": str(start) if start else None,
            "end_time": str(end) if end else None,
            "duration_seconds": duration,
            "traces": trace_summaries,
        }
        if _read_note:
            payload["span_read_truncated"] = _read_note
            payload["cost_note"] = (
                "Partial read: totals cover only the spans read. "
                + payload["cost_note"]
            )
        if digest:
            # Clipped span inputs/outputs across every trace of the session
            # (not only the inline-listed ones), tool spans first, bounded;
            # see build_span_io_digest.
            payload["span_io"] = build_span_io_digest(
                _ch_spans,
                source_clip_chars=(
                    SESSION_CONTEXT_IO_READ_MAX_CHARS if capped else None
                ),
                read_note=_read_note,
            )
        return payload
    except Exception as e:  # noqa: BLE001 - best-effort context; class logged only
        logger.warning(
            "build_session_context_failed",
            session_id=str(getattr(session, "id", None)),
            error_type=type(e).__name__,
        )
        return None


_CONTEXT_FLAG_KEYS = ("span_context", "trace_context", "session_context")
_PROMPT_CONTEXT_ROOT = re.compile(
    r"\{\{\s*(span|trace|session)(?:\.[A-Za-z_]\w*)*\s*\}\}"
)


def eval_context_flags(eval_template, binding_config) -> dict[str, bool]:
    """Which Data Injection contexts the evaluator will ask for.

    Only the agent evaluator reads these contexts. Its effective flags are
    the binding's ``run_config.data_injection`` when set, else the
    template's ``data_injection`` (the runtime override in
    evaluations/engine/instance.py replaces the template value), and every
    ``{{span...}}`` / ``{{trace...}}`` / ``{{session...}}`` reference in the
    template prompt switches its flag on (auto-context). Other evaluators
    keep the binding flags only, as before.
    """
    from evaluations.constants import AGENT_EVALUATOR_TYPE_ID

    binding = binding_config if isinstance(binding_config, dict) else {}
    run_config = binding.get("run_config")
    run_config = run_config if isinstance(run_config, dict) else {}
    template_config = getattr(eval_template, "config", None)
    template_config = template_config if isinstance(template_config, dict) else {}
    is_agent = template_config.get("eval_type_id") == AGENT_EVALUATOR_TYPE_ID

    raw = run_config.get("data_injection")
    if raw is None and is_agent:
        raw = template_config.get("data_injection")
    normalized = _di_normalize(raw if isinstance(raw, dict) else {})
    flags = {key: bool(normalized[key]) for key in _CONTEXT_FLAG_KEYS}
    if is_agent:
        for text in (
            template_config.get("rule_prompt"),
            getattr(eval_template, "criteria", None),
        ):
            if isinstance(text, str):
                for match in _PROMPT_CONTEXT_ROOT.finditer(text):
                    flags[f"{match.group(1)}_context"] = True
    return flags


class _TraceRef:
    """A trace known only by id and project, as ``build_trace_context`` reads it."""

    name = None
    created_at = None

    def __init__(self, id, project_id):
        self.id = id
        self.project_id = project_id


def _session_fk(obj):
    """``obj.session`` (a Postgres FK), or None when unset or unloadable."""
    try:
        return getattr(obj, "session", None)
    except Exception as e:  # noqa: BLE001 - lazy FK load; CH lookup follows
        logger.warning("eval_session_fk_load_failed", error_type=type(e).__name__)
        return None


def eval_session_for_trace(trace_id, project_id, *, fk_session=None):
    """The session a span- or trace-level eval runs in, for ``session_context``.

    Prefers a loaded Postgres ``Trace.session``. Post-flip that FK is None for
    every trace, and collector-ingested traces have no Postgres row at all, so
    otherwise the session id is read from the trace's root span in ClickHouse
    (remap-resolved) within the trace's project, and an unsaved
    ``TraceSession`` vehicle is built from the curated CH session fields,
    the same shape the session-level handler uses. Returns None when the
    trace has no session or the read fails.
    """
    if fk_session is not None:
        return fk_session
    if not trace_id or not project_id:
        return None
    try:
        from tracer.services.clickhouse.v2 import get_reader
        from tracer.services.clickhouse.v2.trace_session_dict_reader import (
            resolve_session_fields,
        )

        with get_reader() as reader:
            session_id = reader.trace_session_ids_by_trace_ids(
                [str(trace_id)], project_ids=[str(project_id)]
            ).get(str(trace_id))
        if not session_id:
            return None
        fields = resolve_session_fields(
            [str(session_id)], project_id=str(project_id)
        ).get(str(session_id))
        if not fields:
            return None
        if str(fields.get("project_id") or project_id) != str(project_id):
            return None
        session = TraceSession(
            id=str(session_id),
            project_id=project_id,
            name=str(
                fields.get("display_name") or fields.get("external_session_id") or ""
            ),
            bookmarked=bool(fields.get("bookmarked")),
        )
        # Unsaved vehicle: created_at stays None unless CH has first_seen.
        first_seen = fields.get("first_seen")
        if isinstance(first_seen, datetime):
            session.created_at = first_seen
        return session
    except Exception as e:  # noqa: BLE001 - CH reads; no session context
        logger.warning(
            "eval_session_for_trace_failed",
            trace_id=str(trace_id),
            error_type=type(e).__name__,
        )
        return None


# ── Data Injection contexts for eval tasks ───────────────────────────────────
#
# Two settings switch the span input/output digest (and the capped session
# read behind it) per surface: AGENT_EVAL_CONTEXT_DIGEST_PLAYGROUND (Test
# Evaluation, default on) and AGENT_EVAL_CONTEXT_DIGEST_TASKS (eval tasks,
# default off). With the task setting off, the eval-task context builders
# below run the code that predates the digest, unchanged: binding
# ``run_config.data_injection`` flags only, ids-only span-level
# ``trace_context``, session through the Postgres ``Trace.session`` FK, no
# ``span_io`` and no extra reads.


def playground_context_digest_enabled() -> bool:
    """AGENT_EVAL_CONTEXT_DIGEST_PLAYGROUND, read at call time."""
    from django.conf import settings

    return bool(getattr(settings, "AGENT_EVAL_CONTEXT_DIGEST_PLAYGROUND", True))


def task_context_digest_enabled(organization_id=None) -> bool:
    """AGENT_EVAL_CONTEXT_DIGEST_TASKS, read at call time, or a v2 judge.

    A v2 judge reads the same evidence in a task as in Test Evaluation. With the
    organization given, it is asked in the same group of evals as the evaluator
    asks, so the contexts built here and the run that reads them agree.
    """
    from django.conf import settings

    return bool(
        getattr(settings, "AGENT_EVAL_CONTEXT_DIGEST_TASKS", False)
    ) or _agent_judge_is_v2(organization_id)


def _judge_org_id(eval_template, obj):
    """The organization to ask an engine for, or None: only agent evals have one,
    and every other evaluator must get what it always got."""
    config = getattr(eval_template, "config", None) or {}
    return _org_id_of(obj) if config.get("eval_type_id") == "AgentEvaluator" else None


def _agent_judge_is_v2(organization_id) -> bool:
    """Whether agent evals of this organization run on a v2 engine."""
    if organization_id is None:
        return False
    try:
        import ee.agent_runtime.selection  # noqa: F401
    except ImportError:
        return False
    from model_hub.services.agent_engine_groups import engine_for_eval

    return engine_for_eval(organization_id).v2


def _engine_failure_metadata(error: BaseException | str | None) -> dict:
    """The ``output_metadata`` entry saying which engine judged a failed run, or {}.

    Where a stored verdict has it: under ``agent_metadata``. Names, counts and
    codes only; the error's own text is not touched. A legacy run has none.
    """
    seen: set[int] = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        diagnostics = getattr(error, "diagnostics", None)
        if isinstance(diagnostics, dict) and "profile" in diagnostics:
            from ee.evals.llm.agent_evaluator.engine_record import ENGINE_RECORD_KEYS

            return {
                "agent_metadata": {
                    key: diagnostics[key]
                    for key in ENGINE_RECORD_KEYS
                    if key in diagnostics
                }
            }
        error = error.__cause__
    return {}


# Contexts built in one eval run, keyed by (kind, id, project_id, org_id) with
# kind "trace" (trace-level build from the trace row), "span_trace" (span-level
# build, no trace row), "session" or "trace_session" (the session lookup for a
# trace). None outside a run: every build reads. A run opens it with
# ``eval_context_cache()`` and it is dropped when the run ends; nothing is
# shared between runs, and the entry count is bounded. A run is one Temporal
# activity (one eval-task entry, or every eval tag of one span), so separate
# spans of a session dispatched as separate entries each read it once.
_eval_context_cache: ContextVar[dict | None] = ContextVar(
    "eval_context_cache", default=None
)
EVAL_CONTEXT_CACHE_MAX_ENTRIES = 64


@contextmanager
def eval_context_cache():
    """Scope one eval run's context cache. Re-entrant: a nested scope uses
    the outer run's cache, so the outermost entry point owns its lifetime."""
    if _eval_context_cache.get() is not None:
        yield
        return
    token = _eval_context_cache.set({})
    try:
        yield
    finally:
        _eval_context_cache.reset(token)


def _with_eval_context_cache(func):
    """Run ``func`` inside an ``eval_context_cache()`` scope."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with eval_context_cache():
            return func(*args, **kwargs)

    return wrapper


def _cached_context(kind, key_id, project_id, org_id, build, *, copy=True):
    """``build()``, or this run's earlier result for the same key.

    Built payloads are stored and handed out as copies (callers add keys such
    as the anchor ``span_id``). A None result (nothing found, or a failed
    build) is not stored, so the next caller tries again.
    """
    cache = _eval_context_cache.get()
    if cache is None or not key_id or not project_id:
        return build()
    key = (kind, str(key_id), str(project_id), str(org_id) if org_id else "")
    if key in cache:
        return deepcopy(cache[key]) if copy else cache[key]
    value = build()
    if value is not None and len(cache) < EVAL_CONTEXT_CACHE_MAX_ENTRIES:
        cache[key] = deepcopy(value) if copy else value
    return value


def _org_id_of(obj):
    """The organization id of ``obj.project``, or None when not loadable."""
    try:
        return getattr(getattr(obj, "project", None), "organization_id", None)
    except (ObjectDoesNotExist, DatabaseError):
        return None


def _binding_context_flags(binding_config, eval_template=None) -> dict:
    """Effective data_injection flags for eval tasks when the digest is off:
    an explicit ``run_config.data_injection`` on the binding wins; otherwise
    the template's own ``data_injection`` applies."""
    run_config = (binding_config or {}).get("run_config") or {}
    override = run_config.get("data_injection")
    if override is not None:
        return _di_normalize(override)
    template_config = getattr(eval_template, "config", None) or {}
    return _di_normalize(template_config.get("data_injection"))


def _span_session_vehicle(observation_span, trace_id, project_id):
    try:
        span_trace = getattr(observation_span, "trace", None)
    except (ObjectDoesNotExist, DatabaseError):
        span_trace = None
    return eval_session_for_trace(
        trace_id, project_id, fk_session=_session_fk(span_trace)
    )


_PROMPT_CALL_ROOT = re.compile(r"\{\{\s*call(?:\.[A-Za-z_]\w*)*\s*\}\}")
# The providers' names for the agent's side of a call. Any other speaker (the
# caller, a tool) keeps the name the provider gave it.
_CALL_AGENT_ROLES = frozenset({"agent", "assistant", "bot"})


def _reads_call_context(eval_template, binding_config) -> bool:
    """Whether the evaluator's judge reads the call a span records: an agent
    evaluator with call context on, or one whose prompt names ``{{call}}``."""
    from common.utils.data_injection import effective_data_injection, is_enabled
    from evaluations.constants import AGENT_EVALUATOR_TYPE_ID
    from simulate.services.harness_call_context import takes_call_context

    template_config = getattr(eval_template, "config", None)
    template_config = template_config if isinstance(template_config, dict) else {}
    if template_config.get("eval_type_id") != AGENT_EVALUATOR_TYPE_ID:
        return False
    names_the_call = any(
        isinstance(text, str) and _PROMPT_CALL_ROOT.search(text)
        for text in (
            template_config.get("rule_prompt"),
            getattr(eval_template, "criteria", None),
        )
    )
    on = names_the_call or is_enabled(
        effective_data_injection(template_config, binding_config), "call_context"
    )
    return on and takes_call_context(eval_template, binding_config)


def _call_turns(call_log: dict, span_attrs: dict) -> list[dict]:
    """What was said in a call, in order: ``{"speaker", "content"}``.

    From the provider's log as the call detail shows it, else the transcript
    the collector stored beside the span, else the flattened
    ``conversation.transcript.<n>.message.*`` attributes.
    """
    entries = call_log.get("transcript")
    if not entries:
        entries = span_attrs.get("fi.conversation.transcript")
        if isinstance(entries, str):
            try:
                entries = json.loads(entries)
            except json.JSONDecodeError:
                entries = None
    if not isinstance(entries, list) or not entries:
        numbers = sorted(
            int(match.group(1))
            for key in span_attrs
            if (
                match := re.fullmatch(
                    r"conversation\.transcript\.(\d+)\.message\.content", str(key)
                )
            )
        )
        entries = [
            {
                part: span_attrs.get(f"conversation.transcript.{n}.message.{part}")
                for part in ("role", "content")
            }
            for n in numbers
        ]
    turns = []
    for entry in entries:
        content = entry.get("content") if isinstance(entry, dict) else None
        if not isinstance(content, str) or not content.strip():
            continue
        role = str(entry.get("role") or "")
        speaker = "agent" if role.lower() in _CALL_AGENT_ROLES else role
        turns.append({"speaker": speaker or "unknown", "content": content})
    return turns


def build_call_context(span) -> dict | None:
    """The ``call_context`` a voice call's conversation span gives the judge:
    what was said and how the call went, or None when the span records no
    conversation. Phone numbers, recordings and provider settings stay out.
    """
    from tracer.utils.attribute_accessor import get_span_attributes

    if getattr(span, "observation_type", None) != ObservationType.CONVERSATION:
        return None
    span_attrs = get_span_attributes(span)
    raw_log = span_raw_log(span_attrs, span_id=str(span.id))
    call_log = _voice_call_log(span, raw_log, span_attrs)
    turns = _call_turns(call_log, span_attrs)
    if not turns:
        return None
    kept = {
        key: call_log.get(key)
        for key in (
            "status",
            "call_type",
            "started_at",
            "duration_seconds",
            "call_summary",
            "ended_reason",
        )
    }
    return {
        "id": str(span.id),
        "trace_id": str(getattr(span, "trace_id", "") or ""),
        "project_id": str(getattr(span, "project_id", "") or ""),
        **{key: value for key, value in kept.items() if value not in (None, "")},
        "message_count": len(turns),
        "transcript": turns,
    }


def span_eval_contexts(observation_span, eval_template, binding_config) -> dict:
    """Data Injection context kwargs for a span-level eval."""
    contexts: dict = {}
    if _reads_call_context(eval_template, binding_config):
        # A span with no conversation skips the kwarg, so the judge is told the
        # call is missing instead of reading an empty one.
        call_context = build_call_context(observation_span)
        if call_context is not None:
            contexts["call_context"] = call_context
    judge_org_id = _judge_org_id(eval_template, observation_span)
    if not task_context_digest_enabled(judge_org_id):
        _di = _binding_context_flags(binding_config, eval_template)
        if _di["span_context"]:
            contexts["span_context"] = build_span_context(observation_span)
        if _di["trace_context"]:
            # Span-handler trace_context stays minimal — the agent already has
            # span_context for the originating span; trace-level aggregates are
            # only built when the eval is at trace/session level.
            contexts["trace_context"] = {
                "id": str(observation_span.trace_id),
                "span_id": str(observation_span.id),
            }
        if _di["session_context"]:
            # Trace.session is nullable (orphan traces aren't bound to a
            # session) — when missing, skip the kwarg entirely so the agent
            # sees no session_context at all rather than partial / null data.
            _session = getattr(
                getattr(observation_span, "trace", None), "session", None
            )
            _session_ctx = build_session_context(_session) if _session else None
            if _session_ctx is not None:
                contexts["session_context"] = _session_ctx
        return contexts

    # Same flag source as the evaluator: binding, else template, plus roots
    # the prompt references; see eval_context_flags.
    _di = eval_context_flags(eval_template, binding_config)
    project_id = getattr(observation_span, "project_id", None)
    _span_trace_id = getattr(observation_span, "trace_id", None)
    trace_id = str(_span_trace_id) if _span_trace_id else None
    org_id = (
        _org_id_of(observation_span)
        if _di["trace_context"] or _di["session_context"]
        else None
    )
    if _di["span_context"]:
        contexts["span_context"] = build_span_context(
            observation_span,
            include_io=True,
            whole_io=_agent_judge_is_v2(judge_org_id),
        )
    if _di["trace_context"]:
        # The originating span's trace, read from ClickHouse in the span's
        # project: span list plus the clipped span input/output digest, with
        # the span pinned as ``span_id``.
        # Own cache kind: this build has no trace row (name and created_at
        # are None), so it must not be served to a trace-level eval.
        # A failed or unscoped read builds None: not cached, and the kwarg
        # is skipped so the judge is told the trace context is missing.
        trace_ctx = _cached_context(
            "span_trace",
            trace_id,
            project_id,
            org_id,
            lambda: build_trace_context(
                _TraceRef(id=trace_id, project_id=project_id), digest=True
            ),
        )
        if trace_ctx is not None:
            trace_ctx["span_id"] = str(observation_span.id)
            contexts["trace_context"] = trace_ctx
    if _di["session_context"]:
        # Sessions are resolved from ClickHouse when the Postgres
        # ``Trace.session`` FK is absent (always, post-flip; collector traces
        # have no Postgres row). A trace with no session skips the kwarg so
        # the agent sees no session_context rather than partial data.
        _session = _cached_context(
            "trace_session",
            trace_id,
            project_id,
            org_id,
            lambda: _span_session_vehicle(observation_span, trace_id, project_id),
            copy=False,
        )
        _session_ctx = (
            _cached_context(
                "session",
                getattr(_session, "id", None),
                getattr(_session, "project_id", None),
                org_id,
                lambda: build_session_context(_session, digest=True),
            )
            if _session
            else None
        )
        if _session_ctx is not None:
            contexts["session_context"] = _session_ctx
    return contexts


def trace_eval_contexts(trace, anchor_span, eval_template, binding_config) -> dict:
    """Data Injection context kwargs for a trace-level eval.

    At trace level, the entity being evaluated is the Trace itself (anchored
    on a span):
      trace_context   → trace identity, span list and aggregates. Agents
                        drill into spans via the explore_trace tool.
      session_context → the trace's session, when it has one.
      span_context    → the anchor_span data, same shape as the span-level
                        handler.
    """
    contexts: dict = {}
    judge_org_id = _judge_org_id(eval_template, trace)
    if not task_context_digest_enabled(judge_org_id):
        _di = _binding_context_flags(binding_config, eval_template)
        if _di["trace_context"]:
            contexts["trace_context"] = build_trace_context(trace)
        if _di["session_context"]:
            _session = getattr(trace, "session", None)
            _session_ctx = build_session_context(_session) if _session else None
            if _session_ctx is not None:
                contexts["session_context"] = _session_ctx
        if _di["span_context"]:
            contexts["span_context"] = build_span_context(anchor_span)
        return contexts

    _di = eval_context_flags(eval_template, binding_config)
    _trace_id = getattr(trace, "id", None)
    trace_id = str(_trace_id) if _trace_id else None
    project_id = getattr(trace, "project_id", None)
    org_id = (
        _org_id_of(trace) if _di["trace_context"] or _di["session_context"] else None
    )
    if _di["trace_context"]:
        # None (failed or unscoped read) skips the kwarg, as for sessions.
        _trace_ctx = _cached_context(
            "trace",
            trace_id,
            project_id,
            org_id,
            lambda: build_trace_context(trace, digest=True),
        )
        if _trace_ctx is not None:
            contexts["trace_context"] = _trace_ctx
    if _di["session_context"]:
        # ClickHouse-resolved when the Postgres ``Trace.session`` FK is absent
        # (always, post-flip); see eval_session_for_trace.
        _session = _cached_context(
            "trace_session",
            trace_id,
            project_id,
            org_id,
            lambda: eval_session_for_trace(
                trace_id, project_id, fk_session=_session_fk(trace)
            ),
            copy=False,
        )
        _session_ctx = (
            _cached_context(
                "session",
                getattr(_session, "id", None),
                getattr(_session, "project_id", None),
                org_id,
                lambda: build_session_context(_session, digest=True),
            )
            if _session
            else None
        )
        if _session_ctx is not None:
            contexts["session_context"] = _session_ctx
    if _di["span_context"]:
        contexts["span_context"] = build_span_context(
            anchor_span,
            include_io=True,
            whole_io=_agent_judge_is_v2(judge_org_id),
        )
    return contexts


def session_eval_contexts(trace_session, eval_template, binding_config) -> dict:
    """Data Injection context kwargs for a session-level eval.

    At session level, the entity being evaluated is the TraceSession, so:
      session_context → full session aggregate (traces, span/error counts,
                        tokens, cost, time range — via build_session_context)
      trace_context   → not applicable at session-level (no single focal
                        trace; the session has many). Omitted to avoid
                        committing to an ambiguous "first trace" semantic.
                        Agents can drill into individual traces via the
                        session_context.traces[] summaries + explore_trace.
      span_context    → not applicable at session-level.
    """
    contexts: dict = {}
    if not task_context_digest_enabled(_judge_org_id(eval_template, trace_session)):
        _di = _binding_context_flags(binding_config, eval_template)
        if _di["session_context"]:
            _session_ctx = build_session_context(trace_session)
            if _session_ctx is not None:
                contexts["session_context"] = _session_ctx
        return contexts

    _di = eval_context_flags(eval_template, binding_config)
    if _di["session_context"]:
        _session_ctx = _cached_context(
            "session",
            getattr(trace_session, "id", None),
            getattr(trace_session, "project_id", None),
            _org_id_of(trace_session),
            lambda: build_session_context(trace_session, digest=True),
        )
        if _session_ctx is not None:
            contexts["session_context"] = _session_ctx
    return contexts


class EvalSkippedMissingAttribute(ValueError):
    """A mapped span attribute the eval needs is absent, so the eval is skipped.

    There was no input to evaluate — this is a skip, not a failure. Subclasses
    ValueError so existing ``except ValueError`` handlers still catch it, while
    carrying the structured reason the eval logger persists.
    """

    def __init__(self, attribute: str, key: str, span_id):
        self.skipped_reason = f"missing_required_attribute: {attribute}"
        super().__init__(
            f"Required attribute '{attribute}' for key '{key}' not found for span {span_id}"
        )


class EvalInputError(ValueError):
    """An eval input the user can fix: a required attribute missing on the
    trace or session, or a mapping value that is not an attribute path.

    Its message is written here from the configured keys, attribute paths and
    ids only, never from span or judge text, so a failed run records it as it
    is. Subclasses ValueError so existing ``except ValueError`` handlers still
    catch it.
    """


def _require_mapping_paths(mapping, target):
    """Guard the mapping before any walker touches it.

    The heavy-id scan reads the raw values first, so a per-value check inside
    the resolve loop never sees them. A refusal names only the mapping's keys
    and value types, so it is raised as an input the user can fix.
    """
    try:
        require_mapping_paths(mapping, target)
    except ValueError as e:
        raise EvalInputError(str(e)) from None


def _mapping_template(eval_template_id):
    """The template whose optional keys a mapping is resolved by: the one
    given (a pinned run's template as its version saw it), or the row for
    an id."""
    if isinstance(eval_template_id, EvalTemplate):
        return eval_template_id
    return EvalTemplate.no_workspace_objects.get(id=eval_template_id)


def _mapping_template_for(custom_eval_config):
    """What to resolve ``custom_eval_config``'s mapping by: the template id,
    or for a config whose run is pinned, the template as that version saw it,
    so a run's inputs are mapped by the version that runs."""
    if not getattr(custom_eval_config, "pinned_version_id", None):
        return custom_eval_config.eval_template_id
    eval_template = custom_eval_config.eval_template
    run_version, run_template = _resolve_run_version(custom_eval_config, eval_template)
    return run_template if run_version is not None else eval_template.id


def _process_mapping(
    mapping: dict | None, span: ObservationSpan, eval_template_id: int
) -> dict:
    """
    Process the mapping from custom eval config to span attributes.

    Uses SpanAttributeAccessor for backward-compatible attribute access,
    supporting both span_attributes (new) and eval_attributes (deprecated).

    Args:
        mapping: Dict mapping eval input keys to span attribute keys
        span: The ObservationSpan to get attributes from
        eval_template_id: The eval template ID for optional key handling,
            or the template itself (see ``_mapping_template_for``)

    Returns:
        dict: Parsed mapping with values from span attributes
    """
    from tracer.utils.attribute_accessor import get_span_attributes

    if not mapping:
        return {}
    _require_mapping_paths(mapping, f"span {span.id}")

    parsed_mapping = {}
    # Use accessor for backward compatibility (span_attributes || eval_attributes)
    span_attrs = get_span_attributes(span)

    # Handle optional keys from eval template + record whether this is a
    # user-built custom eval. For custom evals, a missing span attribute
    # is treated as an empty value (not a hard error) — the shared
    # validator later decides whether to fail (all empty) or warn
    # (partial). This is what makes the tracer path consistent with
    # dataset / playground / simulation.
    is_user_custom_eval = False
    try:
        given_eval_template = _mapping_template(eval_template_id)
        optional_keys = given_eval_template.config.get("optional_keys", [])
        is_user_custom_eval = bool(given_eval_template.config.get("custom_eval", False))
        if len(optional_keys) > 0:
            for key in optional_keys:
                if key in mapping and (mapping[key] is None or mapping[key] == ""):
                    mapping.pop(key)

    except EvalTemplate.DoesNotExist:
        pass

    # Voice fallback inputs, built on first use and shared across keys.
    voice_raw_log = None
    voice_call_log = None
    for key, attribute in mapping.items():
        # Try exact match first, then common fallback patterns.
        # The frontend column picker shows simplified names like "input"
        # but span_attributes often stores them as "input.value". Voice
        # shorthands (``recording_url``, ``transcript``, …) resolve to
        # one of several provider-specific attribute names via the
        # ``_ATTRIBUTE_ALIASES`` table above — first hit wins.
        # A cleared value on a required key: _resolve_attr would reach
        # ``None.split(".")``. Falls through to the miss branch, as trace does.
        candidates = [attribute, f"{attribute}.value"] if attribute else []
        for alias in _ATTRIBUTE_ALIASES.get(attribute, []):
            candidates.append(alias)
            candidates.append(f"{alias}.value")

        resolved_value = _MISSING
        for candidate in candidates:
            value = _resolve_attr(span_attrs, candidate)
            if value is not _MISSING:
                resolved_value = value
                break

        if resolved_value is _MISSING and attribute in _SPAN_PUBLIC_FIELDS:
            model_val = getattr(span, attribute, _MISSING)
            if model_val is not _MISSING:
                resolved_value = model_val

        # Voice raw_log fallback: paths the BE response builder normalizes
        # from raw_log at API time (messages.<n>.*, started_at, …) but
        # never persists as flat span_attributes. Gated on observation_type
        # so non-voice spans are unaffected. See _walk_raw_log. Fields the
        # call list derives rather than copies (``call_summary`` is vapi's
        # ``summary``, retell's ``call_analysis.call_summary``) come from the
        # list's own builder. It emits every field, filling ones the call has
        # no data for with None or an empty default ("", {}, ...); those are a
        # miss, so the call skips instead of failing "No input received".
        if (
            resolved_value is _MISSING
            and attribute
            and span.observation_type == ObservationType.CONVERSATION
        ):
            if voice_raw_log is None:
                voice_raw_log = span_raw_log(span_attrs, span_id=str(span.id))
            walked = _walk_raw_log(voice_raw_log, attribute)
            if walked is _MISSING:
                if voice_call_log is None:
                    voice_call_log = _voice_call_log(span, voice_raw_log, span_attrs)
                walked = _walk_raw_log(voice_call_log, attribute)
                if is_empty_value(walked):
                    walked = _MISSING
            if walked is not _MISSING:
                resolved_value = walked

        if resolved_value is not _MISSING:
            if isinstance(resolved_value, str):
                parsed_mapping[key] = resolved_value
            else:
                parsed_mapping[key] = json.dumps(resolved_value)
        elif is_user_custom_eval:
            # Custom eval: missing span attribute is treated as empty so
            # the shared validator can decide whether to fail (all empty)
            # or run with a partial_input warning. Span path mirrors
            # what dataset/playground do when a column cell is empty. A key
            # mapped to nothing was never given.
            parsed_mapping[key] = "" if attribute else NOT_GIVEN
        else:
            # Expected: the user's eval references an attribute absent on this
            # span. Raw emitter before the ValueError that the outer
            # evaluate_*_observe handler catches and persists as failed. Warning.
            logger.warning(
                f"Required attribute '{attribute}' for key '{key}' not found for span {span.id}"
            )
            raise EvalSkippedMissingAttribute(attribute, key, span.id)

    return parsed_mapping


def mapping_resolution_coverage(mapping, spans, eval_template_id) -> int:
    """How many of ``spans`` an eval run could read ``mapping`` on.

    Resolves through ``_process_mapping``, as the run does. A span is a miss
    when the resolver refuses it (a required attribute is absent, or a mapping
    value is not a path) or when every mapped value it reads is empty: the
    two cases where the run errors or skips the row. A span where only some
    values are empty still counts, because a custom eval runs those with a
    partial-input warning.

    ``eval_template_id`` takes what ``_mapping_template_for`` returns.
    """
    if not mapping:
        return len(spans)
    hits = 0
    for span in spans:
        try:
            # _process_mapping drops empty optional keys from the dict it gets.
            resolved = _process_mapping(dict(mapping), span, eval_template_id)
        except ValueError:
            continue
        if not resolved or any(not is_empty_value(v) for v in resolved.values()):
            hits += 1
    return hits


def _dedupe_preserve_order(items):
    """Return ``items`` with duplicates removed, keeping first-seen order.

    Used to guarantee ``EvalLogger.output_str_list`` never repeats a choice
    when the upstream eval emits duplicates (per-item dicts, choices arrays,
    plain string lists — all funnel through here).
    """
    seen = set()
    out = []
    for x in items:
        if x in seen:
            continue
        seen.add(x)
        out.append(x)
    return out


def _dual_write_eval_value(value, config_output, logger_kwargs):
    """Populate ``logger_kwargs`` with one eval result, dual-writing both the
    new (``output_str``) and legacy (``output_float`` / ``output_str_list``)
    shapes so FE readers that still consume the typed columns keep working.

    Gating (see the dual-write plan):
      * ``output_float`` is (re-)populated only when ``config_output == "score"``.
      * ``output_str_list`` is (re-)populated only when ``config_output == "choices"``.
      * ``output_bool`` is never touched here; the bool / "Passed"/"Failed"
        branches behave exactly as today's dispatch.
      * Any other ``config_output`` (``Pass/Fail``, ``reason``, ``numeric``, …)
        keeps today's isinstance-chain behaviour unchanged.

    The dict shape ``{"score": …, "choice": …}`` / ``{"score": …, "choices": […]}``
    comes from ``evaluations/engine/formatting.py``'s choices branch; we serialize
    it as JSON into ``output_str`` for the new format.
    """
    from evaluations.result_status import SkippedValue, is_skipped
    from tracer.models.observation_span import EvalEntryStatus

    if isinstance(value, SkippedValue) or is_skipped(
        logger_kwargs.get("output_metadata")
    ):
        logger_kwargs.update(
            status=EvalEntryStatus.SKIPPED,
            skipped_reason="not_applicable",
            output_bool=None,
            output_float=None,
            output_str=None,
            output_str_list=[],
        )
        return
    if isinstance(value, bool):
        logger_kwargs["output_bool"] = value
        return
    if config_output != "choices" and value in ("Passed", "Failed"):
        logger_kwargs["output_bool"] = value == "Passed"
        return

    if config_output == "score":
        if isinstance(value, dict):
            logger_kwargs["output_str"] = json.dumps(value)
            score = value.get("score")
            if isinstance(score, int | float) and not isinstance(score, bool):
                logger_kwargs["output_float"] = float(score)
        elif isinstance(value, int | float):
            logger_kwargs["output_float"] = float(value)
        elif isinstance(value, list):
            # Score evals never store a list — collapse to the mean so the FE
            # always reads a single scalar from output_float. Elements may be
            # raw numbers or per-item dicts shaped like ``{"score": …, "choice": …}``
            # from the choices-promoted code path; extract the score from each.
            # Keep the original list in output_str so per-element values stay
            # inspectable.
            logger_kwargs["output_str"] = json.dumps(value)
            numerics = []
            for v in value:
                if isinstance(v, bool):
                    continue
                if isinstance(v, int | float):
                    numerics.append(v)
                elif isinstance(v, dict):
                    s = v.get("score")
                    if isinstance(s, int | float) and not isinstance(s, bool):
                        numerics.append(s)
            if numerics:
                logger_kwargs["output_float"] = sum(numerics) / len(numerics)
        else:
            logger_kwargs["output_str"] = str(value)
        return

    if config_output == "choices":
        if isinstance(value, dict):
            logger_kwargs["output_str"] = json.dumps(value)
            choice = value.get("choice")
            choices = value.get("choices")
            if isinstance(choice, str):
                logger_kwargs["output_str_list"] = [choice]
            elif isinstance(choices, list):
                logger_kwargs["output_str_list"] = _dedupe_preserve_order(choices)
        elif isinstance(value, str):
            logger_kwargs["output_str"] = value
            logger_kwargs["output_str_list"] = [value]
        elif isinstance(value, list):
            # Two shapes can arrive here:
            #   * Plain list of choice strings.
            #   * List of per-item dicts shaped like ``{"choice": …}`` /
            #     ``{"choices": [...]}`` (mirrors the dict branch above).
            # Flatten + dedupe to a single ordered list either way. If any
            # element is a dict, also dump the raw list to ``output_str`` so the
            # per-item payloads stay inspectable.
            if any(isinstance(v, dict) for v in value):
                logger_kwargs["output_str"] = json.dumps(value)
            collected = []
            for v in value:
                if isinstance(v, str):
                    collected.append(v)
                elif isinstance(v, dict):
                    inner_choice = v.get("choice")
                    inner_choices = v.get("choices")
                    if isinstance(inner_choice, str):
                        collected.append(inner_choice)
                    elif isinstance(inner_choices, list):
                        collected.extend(c for c in inner_choices if isinstance(c, str))
            logger_kwargs["output_str_list"] = _dedupe_preserve_order(collected)
        elif isinstance(value, int | float):
            logger_kwargs["output_float"] = float(value)
        else:
            logger_kwargs["output_str"] = str(value)
        return

    # Other output types — preserve today's dispatch verbatim.
    if isinstance(value, int | float):
        logger_kwargs["output_float"] = float(value)
    elif isinstance(value, list):
        logger_kwargs["output_str_list"] = value
    else:
        logger_kwargs["output_str"] = str(value)


def _eval_config_output(custom_eval_config, eval_template=None):
    """Read the stored ``output`` type from an eval template config.

    Never use the runtime-promoted value (``format_eval_value`` internally
    promotes ``score`` → ``choices`` when ``choice_scores`` exist); the gating
    rules in :func:`_dual_write_eval_value` are keyed on the **stored** type.
    ``eval_template`` is the template as the run's version saw it, when the
    caller resolved one.
    """
    try:
        target_template = (
            eval_template
            if eval_template is not None
            else custom_eval_config.eval_template
        )
        return target_template.config.get("output", "score")
    except (AttributeError, TypeError):
        return "score"


def _is_code_eval_template(template) -> bool:
    """Return True when ``template`` is a custom/system code evaluator."""
    from sdk.utils.helpers import template_runs_code

    return template_runs_code(template)


def _tracer_eval_api_call_type(
    model,
    *,
    template=None,
    runtime_config=None,
    mappings=None,
) -> str:
    """Resolve the APICallType used for metering and rate-limiting tracer evals.

    Code evaluators execute in the code-executor rather than on Turing Large,
    so they are bucketed under ``code_evaluator`` instead of
    ``turing_large_evaluator``.
    """
    if _is_code_eval_template(template):
        return APICallTypeChoices.CODE_EVALUATOR.value
    return str(
        _get_api_call_type(
            model,
            template=template,
            runtime_config=runtime_config,
            mappings=mappings,
        )
    )


def _enforce_tracer_routed_usage_limit(
    organization, api_call_type: str, *, api_call_log_row=None
) -> None:
    """Enforce usage limits when audio/PDF inputs route a Turing call to Large."""
    if organization is None:
        return
    try:
        from ee.usage.services.metering import check_usage
    except ImportError:
        return
    usage_check = check_usage(str(organization.id), api_call_type)
    if not usage_check.allowed:
        if api_call_log_row is not None:
            api_call_log_row.status = APICallStatusChoices.ERROR.value
            if hasattr(api_call_log_row, "save"):
                api_call_log_row.save(update_fields=["status"])
        record_usage_limit_denial(organization.id, usage_check)
        try:
            from ee.usage.exceptions import UsageLimitExceeded
        except ImportError:
            raise ValueError(usage_check.reason or "Usage limit exceeded") from None
        raise UsageLimitExceeded(usage_check)


def _run_eval_with_task_cost(run_eval, request, *, custom_eval_config):
    """Run the evaluator; inside an eval-task entry run, record its cost once.

    The cost is recorded as soon as the evaluator returns, before its result
    is processed, so the next entry's spend gate sees it. A failure after a
    paid model call started records an unknown cost; a failure before any
    paid call records nothing. Outside an eval-task entry run this is
    ``run_eval(request)``.
    """
    from tracer.services.eval_tasks.entries import engine_cost_owner, engine_run_epoch

    owner = engine_cost_owner()
    if owner is None:
        return run_eval(request)
    run = engine_run_epoch()

    from evaluations.charge_boundary import on_paid_call_failure
    from tracer.services.eval_tasks.costs import billable_eval_cost, record_eval_cost

    config_id = getattr(custom_eval_config, "id", None)
    with on_paid_call_failure(
        lambda: record_eval_cost(
            None, custom_eval_config_id=config_id, owner=owner, run=run
        )
    ):
        result = run_eval(request)
    record_eval_cost(
        billable_eval_cost(
            getattr(result, "cost", None),
            getattr(result, "evaluator", None),
            org_id=getattr(request, "organization_id", None),
        ),
        custom_eval_config_id=config_id,
        owner=owner,
        run=run,
    )
    return result


def _judging(project, workspace=None):
    """Names the evaluated project to the tools of an agent judge, while it runs.

    An eval task has no user, so this project is all that its judge may read of
    what is stored. The evaluated text cannot widen it.
    """
    from ai_tools.tools.web.trace_explorer import judging_project

    return judging_project(project, workspace)


def _emit_eval_billing(
    org_id: str,
    api_call_type,
    source_id: str,
    target_type: str,
    result,
    custom_eval_config,
    ws_id: str | None,
    api_call_log_row,
    feedback_id=None,
    model=None,
    target_id=None,
):
    """Emit a UsageEvent for the new billing pipeline after a successful eval.

    Centralizes the dual-write block used by span/trace/session eval paths.
    Silently no-ops when ee billing modules are unavailable or on any error.
    ``model`` is the model the run resolved (a pinned version's, when it has
    one); without it the config's model is used. ``target_id`` is the span, trace or
    session that was evaluated.
    """
    if model is None:
        model = getattr(custom_eval_config, "model", None)
    try:
        from ee.usage.schemas.events import UsageEvent
    except ImportError:
        return
    try:
        from ee.usage.services.config import BillingConfig
    except ImportError:
        return
    try:
        from ee.usage.services.emitter import emit
    except ImportError:
        return
    try:
        from ee.usage.utils.event_properties import token_usage_properties
    except ImportError:

        def token_usage_properties(token_usage):
            return {}

    try:
        event_id = activity_event_id(
            scheduled_activity(),
            "tracer_eval",
            target_type,
            target_id,
            getattr(custom_eval_config, "id", None),
            feedback_id or "",
        )
        # Each try of the activity logs a row of its own, so the row identifies
        # the run only where no activity does.
        if _emit_jev_usage(
            getattr(result, "evaluator", None),
            org_id=org_id,
            run_id=event_id
            or (
                str(api_call_log_row.log_id) if api_call_log_row else str(uuid.uuid4())
            ),
            workspace_id=ws_id,
        ):
            return
        billing_config = BillingConfig.get()
        _cost_dict = result.cost or {}
        _own_key = paid_with_own_key(getattr(result, "evaluator", None))
        _llm_cost, _cost_unknown = eval_llm_cost(
            _cost_dict,
            getattr(result, "evaluator", None),
            source="tracer" if not feedback_id else "feedback",
            model=model or "",
        )
        _base_fee = billing_config.get_eval_per_run_fee()
        _fee_waived = False
        _per_run_fee = _base_fee
        try:
            from ee.usage.services.scoped_credits import (
                resolve_eval_per_run_fee_for_org,
            )

            _idem = (
                f"tracer:{api_call_log_row.log_id}"
                if api_call_log_row and getattr(api_call_log_row, "log_id", None)
                else ""
            )
            _per_run_fee, _fee_waived = resolve_eval_per_run_fee_for_org(
                org_id, _base_fee, idempotency_key=_idem
            )
        except Exception:  # noqa: BLE001 - waiver lookup must never break eval billing
            logger.warning("eval_fee_waiver_lookup_failed", exc_info=True)
        _actual_cost = _llm_cost + _per_run_fee
        _token_usage = result.token_usage or {}
        credits = (
            0.0
            if (_fee_waived and _actual_cost <= 0)
            else billing_config.calculate_ai_credits(_actual_cost)
        )

        evaluator = getattr(result, "evaluator", None)
        raw_model_used = getattr(result, "model_used", None)
        raw_effective = getattr(evaluator, "_effective_model", None)
        api_call_type = _reconcile_turing_api_call_type(
            api_call_type,
            model,
            evaluator=evaluator,
            model_used=raw_model_used,
            api_call_log_row=api_call_log_row,
        )
        routed_model = model
        if model in _ROUTABLE_TURING_MODELS:
            if (
                isinstance(raw_model_used, str)
                and raw_model_used in _ROUTED_TURING_LARGE_MODELS
            ):
                routed_model = raw_model_used
            elif (
                isinstance(raw_effective, str)
                and raw_effective in _ROUTED_TURING_LARGE_MODELS
            ):
                routed_model = raw_effective
            elif api_call_type == APICallTypeChoices.TURING_LARGE_EVALUATOR.value:
                routed_model = "turing_large"
        _props = {
            "source": "tracer" if not feedback_id else "feedback",
            "source_id": source_id,
            "model": routed_model or "",
            "workspace_id": ws_id or "",
            "log_id": str(api_call_log_row.log_id) if api_call_log_row else "",
            "target_type": target_type,
            **token_usage_properties(_token_usage),
        }
        # The amount charged is recorded either way (the per-run fee alone on
        # an unpriced model); an unknown price is flagged.
        _props["raw_cost_usd"] = str(_actual_cost)
        if _cost_unknown:
            _props["pricing_source"] = "unknown"
        if _own_key:
            _props.update(OWN_KEY_EVENT_PROPERTIES)
        if _fee_waived:
            _props["eval_fee_waived"] = True

        emit(
            UsageEvent(
                org_id=org_id,
                event_type=_get_billing_event_type(
                    api_call_type,
                    raw_model_used,
                    model,
                    evaluator=evaluator,
                ),
                amount=credits,
                properties=_props,
                **usage_event_id_kwargs(event_id),
            )
        )
    except Exception:
        pass  # Metering failure must not break eval


def _composite_usage_step(
    target_type: str, target_id, custom_eval_config, feedback_id=None
) -> UsageStep | None:
    """The step a composite on a span, trace or session evaluates. Its children
    key their usage events to it, so a retry of the activity bills a child that
    had already finished once. None outside an activity: nothing runs that again.
    """
    scheduled = scheduled_activity()
    if scheduled is None:
        return None
    return {
        "evaluated": (target_type, target_id),
        "run": scheduled,
        "evaluator": (
            "tracer_composite",
            custom_eval_config.id,
            custom_eval_config.eval_template_id,
            feedback_id or "",
        ),
    }


def _log_failure_class(event: str, error: BaseException) -> None:
    """Log a failure by its class and frame locations only.

    A failed run's exception text can quote a judge's reply, so it is never
    logged.
    """
    from tfc.utils.safe_traceback import sanitized_exception_traceback

    logger.error(
        event,
        error_type=type(error).__name__,
        exception_traceback=sanitized_exception_traceback(error),
    )


def _run_failure_text(error: BaseException) -> str:
    """The reason a failed eval run records and returns, never the judge's text.

    An input the user can fix, the fixed filter-mapping refusal and an
    input-too-large refusal keep their own text, which the backend writes.
    Anything else records the fixed reason, or a setup error's own text.
    """
    from evaluations.engine.formatting import MissingEvalResult
    from model_hub.views.utils.evals import failed_evaluation_reason

    # The refusal can sit anywhere in the cause chain: keep its own text, never
    # the text of the error that wraps it.
    refusal = input_too_large_refusal(error)
    if refusal is not None:
        return str(refusal)
    if (
        isinstance(error, (EvalInputError, MissingEvalResult))
        or str(error) == _SAFE_FILTER_MAPPING_ERROR
    ):
        return str(error)
    if isinstance(error, (UsageLimitDeclined, EvaluationDenied)):
        return str(error)
    status = api_call_refusal_status(error)
    if status is not None:
        return str(get_error_for_api_status(status))
    return failed_evaluation_reason(error)


def _denial_metadata(error: BaseException | str) -> dict[str, str]:
    """The ``output_metadata`` entry naming a usage refusal's code, or {}."""
    code: str | None = None
    if isinstance(error, EvaluationDenied):
        code = error.code
    elif isinstance(error, UsageLimitDeclined):
        code = error.error_code
    elif isinstance(error, BaseException):
        code = api_call_refusal_status(error)
    return {DENIAL_CODE_KEY: code} if code else {}


def _failure_reason(error: BaseException, event: str) -> str:
    """The reason a failed run records; logs ``event`` with the class only."""
    _log_failure_class(event, error)
    return _run_failure_text(error)


def _settle_group_before_children(organization, child_links) -> dict:
    """Fail a composite whose group of evals cannot be read, before a child runs.

    Returns what its metadata says about the grading of its agent judges, on a v2
    engine only. Asks nothing with the setting off.
    """
    from model_hub.services.agent_engine_groups import (
        settings_of_children,
        settle_group_inside,
    )

    profile = settle_group_inside(
        getattr(organization, "id", None), settings_of_children(child_links)
    )
    return {"agent_metadata": {"profile": profile}} if profile else {}


def _composite_failure_reason(error: BaseException) -> str:
    """The fixed reason a failed composite run records."""
    return _failure_reason(error, "composite_evaluation_failed")


def _record_incomplete_composite(logger_kwargs: dict[str, Any], reason: str) -> None:
    """Make a composite's result an error, because a child of it failed. The
    children's own results stay in its metadata."""
    message = f"Composite eval failed: {reason}"
    logger_kwargs["output_metadata"]["error"] = reason
    logger_kwargs["results_explanation"]["failure"] = True
    logger_kwargs.update(
        output_str="ERROR",
        error=True,
        error_message=message,
        eval_explanation=message,
    )


class CrossOrganizationSpanTraceError(ValueError):
    """Raised when a span links to a trace outside its own organization."""


def _log_span_trace_outside_organization(observation_span: Any) -> None:
    logger.warning(
        "eval_span_trace_outside_organization",
        span_id=str(getattr(observation_span, "id", "")),
        project_id=str(getattr(observation_span, "project_id", "")),
    )


def _span_trace_belongs_to_span_org(observation_span: Any) -> bool:
    """Return True when ``observation_span``'s trace belongs to the span's org.

    Mirrors ``tracer.utils.inline_evals.span_in_scope``: a trace may live in
    another project of the same organization (a trace can move between projects
    while its spans stay), while a link to a trace in another organization is
    rejected before reading trace context or writing an ``EvalLogger`` row.
    """
    if not isinstance(observation_span, ObservationSpan):
        return True

    span_project_id: Any = observation_span.project_id
    trace_id: Any = observation_span.trace_id
    if not span_project_id or not trace_id:
        return False

    try:
        trace = observation_span.trace
    except Trace.DoesNotExist:
        return False
    if trace.deleted:
        return False

    trace_project_id: Any = trace.project_id
    if not trace_project_id:
        return False
    if trace_project_id == span_project_id:
        return True

    from tracer.models.project import Project

    cached_project = observation_span._state.fields_cache.get("project")
    span_org_id: Any
    if isinstance(cached_project, Project) and cached_project.id == span_project_id:
        if cached_project.deleted:
            return False
        span_org_id = cached_project.organization_id
    else:
        span_org_id = (
            Project.with_simulation.using("default")
            .filter(id=span_project_id, deleted=False)
            .values_list("organization_id", flat=True)
            .first()
        )
    if not span_org_id:
        return False

    trace_org_id = (
        Project.with_simulation.using("default")
        .filter(id=trace_project_id, deleted=False)
        .values_list("organization_id", flat=True)
        .first()
    )
    return bool(trace_org_id and trace_org_id == span_org_id)


def _require_span_trace_in_organization(observation_span: Any) -> None:
    """Raise when a span links to a trace outside its own organization."""
    if not _span_trace_belongs_to_span_org(observation_span):
        _log_span_trace_outside_organization(observation_span)
        raise CrossOrganizationSpanTraceError(
            "Span trace belongs to another organization"
        )


def _load_scoped_custom_eval_config(
    custom_eval_config_id,
    scoped_project_id,
    *,
    eval_task_id=None,
):
    """Load a CustomEvalConfig scoped to ``scoped_project_id`` (or a same-org config
    explicitly linked to ``eval_task_id`` on ``scoped_project_id``)."""
    if scoped_project_id is None or scoped_project_id == "":
        raise CustomEvalConfig.DoesNotExist()
    try:
        return CustomEvalConfig.objects.using("default").get(
            id=custom_eval_config_id,
            project_id=scoped_project_id,
            deleted=False,
        )
    except CustomEvalConfig.DoesNotExist:
        if not eval_task_id:
            raise
        from django.db.models import F

        return CustomEvalConfig.objects.using("default").get(
            id=custom_eval_config_id,
            deleted=False,
            eval_tasks__id=eval_task_id,
            eval_tasks__project_id=scoped_project_id,
            eval_tasks__deleted=False,
            project__organization_id=F("eval_tasks__project__organization_id"),
        )


def _execute_composite_on_span(
    observation_span_id,
    custom_eval_config_id,
    eval_task_id,
    run_params=None,
    feedback_id=None,
    *,
    observation_span=None,
    project_id=None,
):
    """Execute a composite `EvalTemplate` against a tracer span.

    Loads the span + custom eval config, resolves the composite's child
    links, and delegates to `execute_composite_children_sync`. Returns a
    `logger_kwargs` dict matching the shape `_execute_evaluation` emits
    for single evals, so the downstream `EvalLogger` writes behave
    identically regardless of composite vs single.
    """
    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils.composite_execution import (
        execute_composite_children_sync,
        incomplete_composite_reason,
    )

    try:
        # CH 25.3 read when EVAL_SPAN_READ_SOURCE=clickhouse. Hybrid loader
        # constructs a partial Django ObservationSpan from the CH row; the
        # `select_related` FK preload is honored on the PG fallback path,
        # and project/organization/workspace lazy-load from PG on attribute
        # access in the CH path.
        from tracer.services.clickhouse.v2.eval_loader import (
            EvalTelemetryReadError,
            get_observation_span,
        )

        if observation_span is None:
            observation_span = get_observation_span(
                observation_span_id,
                select_related=(
                    "project",
                    "project__organization",
                    "project__workspace",
                ),
                project_id=project_id,
            )
        # Primary: the config may have been created or edited a moment ago,
        # and an eval-task run stamps the primary config's hash.
        scoped_project_id = getattr(observation_span, "project_id", None) or project_id
        custom_eval_config = _load_scoped_custom_eval_config(
            custom_eval_config_id,
            scoped_project_id,
            eval_task_id=eval_task_id,
        )
    except EvalTelemetryReadError:
        raise
    except (ObservationSpan.DoesNotExist, CustomEvalConfig.DoesNotExist) as e:
        raise ValueError(f"Span composite eval load failed: {e}") from e

    _require_span_trace_in_organization(observation_span)

    parent = custom_eval_config.eval_template
    org = observation_span.project.organization
    workspace = observation_span.project.workspace

    child_links = list(
        CompositeEvalChild.objects.filter(parent=parent, deleted=False)
        .select_related("child", "pinned_version")
        .order_by("order")
    )
    if not child_links:
        raise ValueError(f"Composite {parent.id} has no children — cannot run on span.")

    try:
        with _judging(observation_span.project, workspace):
            graded = _settle_group_before_children(org, child_links)
            outcome = execute_composite_children_sync(
                parent=parent,
                child_links=child_links,
                mapping=run_params or {},
                config=custom_eval_config.config or {},
                org=org,
                workspace=workspace,
                model=custom_eval_config.model,
                source="tracer_composite",
                agent_context_evidence=task_context_digest_enabled(),
                usage_step=_composite_usage_step(
                    EvalTargetType.SPAN.value,
                    observation_span_id,
                    custom_eval_config,
                    feedback_id,
                ),
            )

        value = (
            outcome.aggregate_score
            if parent.aggregation_enabled
            else (outcome.summary or "")
        )
        response = {
            "data": run_params,
            "failure": False,
            "reason": outcome.summary or "",
            "runtime": 0,
            "model": custom_eval_config.model,
            "metrics": None,
            "metadata": {
                "composite_id": str(parent.id),
                "aggregation_enabled": parent.aggregation_enabled,
                "aggregation_function": parent.aggregation_function,
                "aggregate_pass": outcome.aggregate_pass,
                "children": [cr.model_dump() for cr in outcome.child_results],
                **graded,
            },
            "output": "score" if parent.aggregation_enabled else "text",
        }
        logger_kwargs = {
            "trace": observation_span.trace,
            "observation_span": observation_span,
            "output_metadata": response["metadata"],
            "eval_explanation": outcome.summary or "",
            "results_explanation": response,
            "eval_task_id": eval_task_id,
            "custom_eval_config": custom_eval_config,
            "eval_type_id": None,
            "log_id": None,
        }
        incomplete = incomplete_composite_reason(parent, outcome)
        if incomplete is not None:
            _record_incomplete_composite(logger_kwargs, incomplete)
            value = "ERROR"
    except Exception as e:  # noqa: BLE001 - recorded as a failed eval, text kept out
        reason = _composite_failure_reason(e)
        logger_kwargs = {
            "trace": observation_span.trace,
            "observation_span": observation_span,
            "output_metadata": {
                "error": reason,
                "composite_id": str(parent.id),
            },
            "eval_explanation": f"Composite eval failed: {reason}",
            "results_explanation": {"reason": reason},
            "output_str": "ERROR",
            "error": True,
            "error_message": f"Composite eval failed: {reason}",
            "custom_eval_config": custom_eval_config,
            "eval_type_id": None,
            "eval_task_id": eval_task_id,
        }
        value = "ERROR"

    if value != "ERROR":
        logger_kwargs["value"] = value
        _dual_write_eval_value(
            value, _eval_config_output(custom_eval_config), logger_kwargs
        )

    return logger_kwargs


@restores_workspace_context
def _execute_composite_on_trace(
    *,
    trace: Trace,
    anchor_span: ObservationSpan,
    custom_eval_config: CustomEvalConfig,
    eval_task_id,
    run_params=None,
    feedback_id=None,
):
    """Execute a composite `EvalTemplate` against a Trace.

    Twin of `_execute_composite_on_span` but anchored to a trace. Resolves
    the composite's child links, delegates to `execute_composite_children_sync`,
    and returns a `logger_kwargs` dict shaped like the trace single-eval
    path at the bottom of `_execute_evaluation_for_trace` (target_type=trace,
    trace + anchor_span set, trace_session NULL). The caller writes the
    EvalLogger row.
    """
    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils.composite_execution import (
        execute_composite_children_sync,
        incomplete_composite_reason,
    )

    parent = custom_eval_config.eval_template
    org = trace.project.organization
    workspace = trace.project.workspace
    if workspace is None:
        workspace = Workspace.objects.get(
            organization=org,
            is_default=True,
            is_active=True,
        )

    child_links = list(
        CompositeEvalChild.objects.filter(parent=parent, deleted=False)
        .select_related("child", "pinned_version")
        .order_by("order")
    )
    if not child_links:
        raise ValueError(
            f"Composite {parent.id} has no children — cannot run on trace."
        )

    # Mirror the single-eval trace path: set the workspace ContextVar so child
    # evals' tools (explore_trace etc.) see the right org scope.
    try:
        from tfc.middleware.workspace_context import set_workspace_context

        set_workspace_context(workspace=workspace, organization=org)
    except Exception as _ctx_err:
        logger.debug(
            "Failed to set workspace context for composite trace eval",
            error_type=type(_ctx_err).__name__,
        )

    try:
        with _judging(trace.project, workspace):
            graded = _settle_group_before_children(org, child_links)
            outcome = execute_composite_children_sync(
                parent=parent,
                child_links=child_links,
                mapping=run_params or {},
                config=custom_eval_config.config or {},
                org=org,
                workspace=workspace,
                model=custom_eval_config.model,
                trace_context={
                    "trace_id": str(trace.id),
                    "anchor_span_id": str(anchor_span.id),
                },
                source="tracer_composite",
                agent_context_evidence=task_context_digest_enabled(),
                usage_step=_composite_usage_step(
                    EvalTargetType.TRACE.value,
                    trace.id,
                    custom_eval_config,
                    feedback_id,
                ),
            )

        value = (
            outcome.aggregate_score
            if parent.aggregation_enabled
            else (outcome.summary or "")
        )
        response = {
            "data": run_params,
            "failure": False,
            "reason": outcome.summary or "",
            "runtime": 0,
            "model": custom_eval_config.model,
            "metrics": None,
            "metadata": {
                "composite_id": str(parent.id),
                "aggregation_enabled": parent.aggregation_enabled,
                "aggregation_function": parent.aggregation_function,
                "aggregate_pass": outcome.aggregate_pass,
                "children": [cr.model_dump() for cr in outcome.child_results],
                **graded,
            },
            "output": "score" if parent.aggregation_enabled else "text",
        }
        logger_kwargs = {
            "target_type": EvalTargetType.TRACE.value,
            "trace": trace,
            "observation_span": anchor_span,
            "trace_session": None,
            "output_metadata": response["metadata"],
            "eval_explanation": outcome.summary or "",
            "results_explanation": response,
            "eval_task_id": eval_task_id,
            "custom_eval_config": custom_eval_config,
            "eval_type_id": None,
        }
        incomplete = incomplete_composite_reason(parent, outcome)
        if incomplete is not None:
            _record_incomplete_composite(logger_kwargs, incomplete)
            value = "ERROR"
    except Exception as e:  # noqa: BLE001 - recorded as a failed eval, text kept out
        reason = _composite_failure_reason(e)
        logger_kwargs = {
            "target_type": EvalTargetType.TRACE.value,
            "trace": trace,
            "observation_span": anchor_span,
            "trace_session": None,
            "output_metadata": {
                "error": reason,
                "composite_id": str(parent.id),
            },
            "eval_explanation": f"Composite eval failed: {reason}",
            "results_explanation": {"reason": reason},
            "output_str": "ERROR",
            "error": True,
            "error_message": f"Composite eval failed: {reason}",
            "custom_eval_config": custom_eval_config,
            "eval_type_id": None,
            "eval_task_id": eval_task_id,
        }
        value = "ERROR"

    if value != "ERROR":
        _dual_write_eval_value(
            value, _eval_config_output(custom_eval_config), logger_kwargs
        )

    return logger_kwargs


@restores_workspace_context
def _execute_composite_on_session(
    *,
    trace_session: TraceSession,
    custom_eval_config: CustomEvalConfig,
    eval_task_id,
    run_params=None,
    feedback_id=None,
):
    """Execute a composite `EvalTemplate` against a TraceSession.

    Twin of `_execute_composite_on_trace` but session-scoped. Writes a
    target_type='session' EvalLogger shape (trace_session set, observation_span
    + trace NULL). Sets the workspace ContextVar before delegation so child
    evals' tools (e.g. explore_trace) see the right org scope.
    """
    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils.composite_execution import (
        execute_composite_children_sync,
        incomplete_composite_reason,
    )

    parent = custom_eval_config.eval_template
    org = trace_session.project.organization
    workspace = trace_session.project.workspace
    if workspace is None:
        workspace = Workspace.objects.get(
            organization=org,
            is_default=True,
            is_active=True,
        )

    child_links = list(
        CompositeEvalChild.objects.filter(parent=parent, deleted=False)
        .select_related("child", "pinned_version")
        .order_by("order")
    )
    if not child_links:
        raise ValueError(
            f"Composite {parent.id} has no children — cannot run on session."
        )

    # The explore_trace tool's live DB actions (list_trace_spans, span_detail)
    # call get_current_organization() to enforce tenant isolation. The
    # ContextVar is request-bound and not set in Temporal worker contexts.
    # Mirror the single-eval session path so children can drill into spans.
    try:
        from tfc.middleware.workspace_context import set_workspace_context

        set_workspace_context(
            workspace=workspace,
            organization=org,
        )
    except Exception as _ctx_err:
        logger.debug(
            "Failed to set workspace context for composite session eval",
            error_type=type(_ctx_err).__name__,
        )

    try:
        with _judging(trace_session.project, workspace):
            graded = _settle_group_before_children(org, child_links)
            outcome = execute_composite_children_sync(
                parent=parent,
                child_links=child_links,
                mapping=run_params or {},
                config=custom_eval_config.config or {},
                org=org,
                workspace=workspace,
                model=custom_eval_config.model,
                session_context={"session_id": str(trace_session.id)},
                source="tracer_composite",
                agent_context_evidence=task_context_digest_enabled(),
                usage_step=_composite_usage_step(
                    EvalTargetType.SESSION.value,
                    trace_session.id,
                    custom_eval_config,
                    feedback_id,
                ),
            )

        value = (
            outcome.aggregate_score
            if parent.aggregation_enabled
            else (outcome.summary or "")
        )
        response = {
            "data": run_params,
            "failure": False,
            "reason": outcome.summary or "",
            "runtime": 0,
            "model": custom_eval_config.model,
            "metrics": None,
            "metadata": {
                "composite_id": str(parent.id),
                "aggregation_enabled": parent.aggregation_enabled,
                "aggregation_function": parent.aggregation_function,
                "aggregate_pass": outcome.aggregate_pass,
                "children": [cr.model_dump() for cr in outcome.child_results],
                **graded,
            },
            "output": "score" if parent.aggregation_enabled else "text",
        }
        logger_kwargs = {
            "target_type": EvalTargetType.SESSION.value,
            "trace": None,
            "observation_span": None,
            # Unsaved CH vehicle → write the FK by id column (db_constraint=False);
            # see ``_execute_evaluation_for_session`` for the full rationale.
            "trace_session_id": str(trace_session.id),
            "output_metadata": response["metadata"],
            "eval_explanation": outcome.summary or "",
            "results_explanation": response,
            "eval_task_id": eval_task_id,
            "custom_eval_config": custom_eval_config,
            "eval_type_id": None,
        }
        incomplete = incomplete_composite_reason(parent, outcome)
        if incomplete is not None:
            _record_incomplete_composite(logger_kwargs, incomplete)
            value = "ERROR"
    except Exception as e:  # noqa: BLE001 - recorded as a failed eval, text kept out
        reason = _composite_failure_reason(e)
        logger_kwargs = {
            "target_type": EvalTargetType.SESSION.value,
            "trace": None,
            "observation_span": None,
            # Unsaved CH vehicle → id-column FK write (see success branch).
            "trace_session_id": str(trace_session.id),
            "output_metadata": {
                "error": reason,
                "composite_id": str(parent.id),
            },
            "eval_explanation": f"Composite eval failed: {reason}",
            "results_explanation": {"reason": reason},
            "output_str": "ERROR",
            "error": True,
            "error_message": f"Composite eval failed: {reason}",
            "custom_eval_config": custom_eval_config,
            "eval_type_id": None,
            "eval_task_id": eval_task_id,
        }
        value = "ERROR"

    if value != "ERROR":
        _dual_write_eval_value(
            value, _eval_config_output(custom_eval_config), logger_kwargs
        )

    return logger_kwargs


@_with_eval_context_cache
def _execute_evaluation(
    observation_span_id,
    custom_eval_config_id,
    eval_task_id,
    type,
    run_params=None,
    feedback_id=None,
    *,
    observation_span=None,
    project_id=None,
):
    from evaluations.constants import FUTUREAGI_EVAL_TYPES
    from evaluations.engine import EvalRequest, run_eval

    raw_mapping = run_params.copy()
    try:
        from tracer.services.clickhouse.v2.eval_loader import (
            EvalTelemetryReadError,
            get_observation_span,
        )

        if observation_span is None:
            observation_span = get_observation_span(
                observation_span_id,
                select_related=(
                    "project",
                    "project__organization",
                    "project__workspace",
                ),
                project_id=project_id,
            )

        # Primary: the config may have been created or edited a moment ago,
        # and an eval-task run stamps the primary config's hash.
        scoped_project_id = getattr(observation_span, "project_id", None) or project_id
        custom_eval_config = _load_scoped_custom_eval_config(
            custom_eval_config_id,
            scoped_project_id,
            eval_task_id=eval_task_id,
        )
    except EvalTelemetryReadError:
        raise
    except ObservationSpan.DoesNotExist:
        raise ValueError("Observation span not found")  # noqa: B904
    except CustomEvalConfig.DoesNotExist:
        raise ValueError("Custom eval config not found")  # noqa: B904
    except Exception:
        raise Exception("Error in _execute_evaluation")  # noqa: B904

    _require_span_trace_in_organization(observation_span)

    eval_model = custom_eval_config.eval_template

    # Composite evals: fan out across children via the shared helper and
    # return a synthesised result that matches the shape downstream
    # logging expects. Single-template execution skips this branch.
    # Validator runs per-child inside the recursive call, not at the
    # parent — composite parents don't have their own required_keys.
    if eval_model.template_type == "composite":
        return _execute_composite_on_span(
            observation_span_id=observation_span_id,
            custom_eval_config_id=custom_eval_config_id,
            eval_task_id=eval_task_id,
            run_params=run_params,
            feedback_id=feedback_id,
            observation_span=observation_span,
            project_id=project_id,
        )

    # The version this run executes, resolved before its inputs are checked
    # so a pinned run is validated, run, stamped and stored as that version.
    # Without a pin the run takes the template's active version, built from
    # that version when the rollout switch is on.
    run_version, run_template = _resolve_run_version(custom_eval_config, eval_model)
    if run_version is None:
        eval_model, resolved_version = _prepare_tracer_eval_template(
            eval_model,
            organization=getattr(observation_span.project, "organization", None),
        )
        run_template = eval_model
    else:
        resolved_version = run_version
    run_model = _run_model(custom_eval_config, run_version, run_template)
    eval_type_id = run_template.config.get("eval_type_id")
    futureagi_eval = eval_type_id in FUTUREAGI_EVAL_TYPES

    # Apply the shared empty-input rules so eval tasks behave the same as
    # the dataset / playground / SDK paths. The validator raises when all
    # mapped inputs are empty (for custom evals) and otherwise returns a
    # partial_input warning we attach to the EvalLogger output_metadata.
    from model_hub.utils.eval_input_validation import validate_eval_inputs

    partial_input_warning, run_params = validate_eval_inputs(
        run_template, run_params, mapped_keys=(run_params or {}).keys()
    )

    org_id = str(observation_span.project.organization.id)
    workspace = observation_span.project.workspace
    if workspace is None:
        workspace = Workspace.objects.get(
            organization=observation_span.project.organization,
            is_default=True,
            is_active=True,
        )
    # ws_id stays the project's own workspace: it also selects the provider
    # API key in run_eval and the billing attribution in _emit_eval_billing.
    ws_id = (
        str(observation_span.project.workspace.id)
        if observation_span.project.workspace
        else None
    )

    # GT rows are scoped to a real workspace, so both the retrieval and the
    # warning use the resolved one, as the trace and session paths already do.
    gt_workspace_id = str(workspace.id) if workspace else None
    gt_params = _inject_ground_truth(
        run_params,
        run_template,
        eval_type_id,
        organization_id=org_id,
        workspace_id=gt_workspace_id,
    )

    run_warnings = _collect_run_warnings(
        partial_input_warning,
        gt_params,
        run_template,
        organization_id=org_id,
        workspace_id=gt_workspace_id,
    )

    # --- Cost tracking (caller-side) ---
    source_config = {
        "reference_id": observation_span.id,
        "is_futureagi_eval": futureagi_eval,
        "custom_eval_config_id": str(custom_eval_config.id),
        "project_id": str(observation_span.project_id),
        "mappings": run_params,
        "required_keys": list(run_params.keys()) if run_params else [],
        "span_id": str(observation_span.id),
        "trace_id": str(observation_span.trace.id),
        "source": "tracer",
    }
    if feedback_id:
        source_config["feedback_id"] = str(feedback_id)
    _stamp_eval_version(source_config, eval_model, resolved_version)

    api_call_type = _tracer_eval_api_call_type(
        run_model,
        template=run_template,
        runtime_config=custom_eval_config.config,
        mappings=run_params,
    )
    if (
        api_call_type == APICallTypeChoices.TURING_LARGE_EVALUATOR.value
        and run_model in _ROUTABLE_TURING_MODELS
    ):
        _enforce_tracer_routed_usage_limit(
            observation_span.project.organization, api_call_type
        )

    api_call_log_row = None
    if log_and_deduct_cost_for_api_request is not None:
        api_call_log_row = log_and_deduct_cost_for_api_request(
            organization=observation_span.project.organization,
            api_call_type=api_call_type,
            source="tracer" if not feedback_id else "feedback",
            source_id=eval_model.id,
            config=source_config,
            workspace=workspace,
        )
        if not api_call_log_row:
            raise ValueError("API call not allowed : Error validating the api call.")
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
            _enforce_tracer_routed_usage_limit(
                observation_span.project.organization,
                api_call_type,
                api_call_log_row=api_call_log_row,
            )

    try:
        # --- Build context for data_injection support ---
        # See span_eval_contexts; AGENT_EVAL_CONTEXT_DIGEST_TASKS decides
        # between the original contexts and the digest-carrying ones.
        _eval_inputs = dict(gt_params)
        # The context the running version reads, which a pinned run takes from
        # its own version's settings and prompt.
        _eval_inputs.update(
            span_eval_contexts(
                observation_span, run_template, custom_eval_config.config
            )
        )

        # --- Run eval via unified engine ---
        with _judging(observation_span.project, workspace):
            result = _run_eval_with_task_cost(
                run_eval,
                EvalRequest(
                    eval_template=eval_model,
                    inputs=_eval_inputs,
                    model=custom_eval_config.model,
                    kb_id=(
                        getattr(
                            custom_eval_config.kb_id, "id", custom_eval_config.kb_id
                        )
                        if custom_eval_config.kb_id
                        else None
                    ),
                    runtime_config=custom_eval_config.config,
                    organization_id=org_id,
                    workspace_id=ws_id,
                    pinned_version=run_version,
                    agent_context_evidence=task_context_digest_enabled(),
                ),
                custom_eval_config=custom_eval_config,
            )
        run_warnings = _with_fit_warnings(run_warnings, result)

        # Build the output payload up front so the run warnings ride on the
        # single save below, so a follow-up save cannot drop them if it were
        # fail (see _build_apicall_output).
        if api_call_log_row is not None:
            config_dict = json.loads(api_call_log_row.config)
            config_dict.update(
                {
                    "input": result.data,
                    "output": _build_apicall_output(result, run_warnings),
                }
            )
            api_call_log_row.config = json.dumps(config_dict)
            api_call_log_row.status = APICallStatusChoices.SUCCESS.value
            api_call_log_row.save()

        # Dual-write: emit usage event for new billing system (cost-based)
        _emit_eval_billing(
            org_id=org_id,
            api_call_type=api_call_type,
            source_id=str(eval_model.id),
            target_type=EvalTargetType.SPAN.value,
            result=result,
            custom_eval_config=custom_eval_config,
            ws_id=ws_id,
            api_call_log_row=api_call_log_row,
            feedback_id=feedback_id,
            model=run_model,
            target_id=observation_span_id,
        )

        # Parse metadata
        metadata = result.metadata
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except json.JSONDecodeError:
                metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}

        value = result.value
        response = {
            "data": result.data,
            "failure": result.failure,
            "reason": result.reason,
            "runtime": result.runtime,
            "model": result.model_used,
            "metrics": result.metrics,
            "metadata": result.metadata,
            "output": result.output_type,
            "start_time": result.start_time,
            "end_time": result.end_time,
            "duration": result.duration,
        }

        _output_metadata = {**metadata}
        _attach_warnings_to_metadata(response, _output_metadata, run_warnings)
        _attach_ran_on_model(_output_metadata, result)

        logger_kwargs = {
            "trace": observation_span.trace,
            "observation_span": observation_span,
            "output_metadata": _output_metadata,
            "eval_explanation": result.reason,
            "results_explanation": response,
            "eval_task_id": eval_task_id,
            "custom_eval_config": custom_eval_config,
            "eval_type_id": eval_type_id,
            "log_id": api_call_log_row.log_id if api_call_log_row else None,
        }

    except Exception as e:  # noqa: BLE001 - recorded as a failed eval, text kept out
        _report_eval_failure(e)
        sandbox_cause = code_sandbox_cause(e)
        error_message = (
            sandbox_cause["reason"] if sandbox_cause else _run_failure_text(e)
        )
        record_eval_call_error(api_call_log_row, e, error_message)
        logger_kwargs = {
            "trace": observation_span.trace,
            "observation_span": observation_span,
            "output_metadata": {
                "error": error_message,
                **({"error_code": sandbox_cause["code"]} if sandbox_cause else {}),
                "custom_eval_config_name": custom_eval_config.name,
                "eval_template_name": eval_model.name,
                **_denial_metadata(e),
                **_engine_failure_metadata(e),
            },
            "eval_explanation": f"Error during evaluation: {error_message}",
            "results_explanation": {"reason": error_message},
            "output_str": "ERROR",
            "output_bool": None,
            "output_float": None,
            "output_str_list": [],
            "error": True,
            "error_message": f"Error during evaluation: {error_message}",
            "custom_eval_config": custom_eval_config,
            "eval_type_id": eval_type_id,
            "eval_task_id": eval_task_id,
        }
        value = "ERROR"

    # Determine the appropriate field based on value type
    if value != "ERROR":
        logger_kwargs["value"] = value
        _dual_write_eval_value(
            value, _eval_config_output(custom_eval_config, run_template), logger_kwargs
        )

    # Persist EvalLogger result
    if logger_kwargs:
        # Either entry point can fail after writing its result, including on
        # the joined read-back. Roll back the partial result before the caller
        # records an error. Experiment project updates share this savepoint;
        # evaluator, billing and localization work stay outside it.
        with transaction.atomic():
            value = logger_kwargs.pop("value") if "value" in logger_kwargs else ""
            log_id = logger_kwargs.pop("log_id") if "log_id" in logger_kwargs else None
            from tracer.services.eval_tasks.entries import in_engine_write_mode

            if in_engine_write_mode():
                # Engine: land the result on the materialized entry. A PG get with
                # ``select_related('observation_span')`` would inner-join a CH-only
                # span (no PG row) and find nothing, so route through the entry.
                eval_log = _persist_eval_logger(logger_kwargs)
            else:
                try:
                    # Primary: whether this result already has a row decides
                    # between updating it and creating one.
                    eval_log = (
                        EvalLogger.objects.using("default")
                        .select_related(
                            "observation_span",
                            "observation_span__project",
                            "observation_span__project__organization",
                            "observation_span__project__workspace",
                        )
                        .get(
                            eval_task_id=eval_task_id,
                            observation_span=observation_span,
                            custom_eval_config=custom_eval_config,
                        )
                    )
                    # Set each attribute from logger_kwargs
                    for key, value in logger_kwargs.items():
                        setattr(eval_log, key, value)
                    # Save the changes
                    eval_log.save()

                except EvalLogger.DoesNotExist:
                    eval_log = EvalLogger.objects.create(**logger_kwargs)
                    # Primary: the row was written a moment ago.
                    eval_log = (
                        EvalLogger.objects.using("default")
                        .select_related(
                            "observation_span",
                            "observation_span__project",
                            "observation_span__project__organization",
                            "observation_span__project__workspace",
                        )
                        .get(pk=eval_log.pk)
                    )

            if type == EXPERIMENT:
                # updating project version config
                project = observation_span.project
                project_version = observation_span.project_version
                project_version_config = project_version.config
                project_config = project.config

                if not project_config:
                    project_config = get_default_project_version_config()

                if not project_version_config:
                    project_version_config = get_default_trace_config()

                choices = run_template.choices if run_template.choices else None
                eval_template_config = run_template.config or {}
                output_type = (
                    eval_template_config.get("output", "score")
                    if eval_template_config
                    else "score"
                )

                eval_template_id = str(eval_model.id)

                if choices and output_type == EvalOutputType.CHOICES.value:
                    for choice in choices:
                        present_config = FieldConfig(
                            id=str(custom_eval_config.id) + "**" + choice,
                            name=f"Avg. {choice} ({custom_eval_config.name})",
                            group_by="Evaluation Metrics",
                            output_type=output_type,
                            is_visible=True,
                            reverse_output=eval_template_config.get(
                                "reverse_output", False
                            ),
                            eval_template_id=eval_template_id,
                        )

                        present_config = asdict(present_config)

                        if present_config not in project_config:
                            project_config.append(present_config)
                        if present_config not in project_version_config:
                            project_version_config.append(present_config)
                else:
                    present_config = FieldConfig(
                        id=str(custom_eval_config.id),
                        name=f"Avg. {custom_eval_config.name}",
                        group_by="Evaluation Metrics",
                        output_type=output_type,
                        is_visible=True,
                        reverse_output=eval_template_config.get(
                            "reverse_output", False
                        ),
                        eval_template_id=eval_template_id,
                    )
                    present_config = asdict(present_config)
                    if present_config not in project_config:
                        project_config.append(present_config)
                    if present_config not in project_version_config:
                        project_version_config.append(present_config)

                project.config = project_config
                project_version.config = project_version_config
                project.save()
                project_version.save()

        # Localization may inspect mapped media; keep that work outside the
        # result/project savepoint and only run it for an accepted result.
        from model_hub.services.error_localizer_service import (
            error_localizer_enabled,
        )

        if (
            eval_log is not None
            and not eval_log.skipped_reason
            and error_localizer_enabled(custom_eval_config)
        ):
            from model_hub.tasks.user_evaluation import (
                trigger_error_localization_for_span,
            )

            # Primary: the localizer reads the result's span, which may have
            # been ingested moments ago, and the result's eval config, which
            # may have been created moments ago. The non-engine branch above
            # already loaded the span from the primary; the engine's entry
            # loads it lazily.
            with force_primary():
                trigger_error_localization_for_span(
                    eval_template=eval_model,
                    eval_logger=eval_log,
                    observation_span=observation_span,
                    mapping=raw_mapping,
                    eval_explanation=logger_kwargs.get("eval_explanation", ""),
                    value=value,
                    log_id=str(log_id),
                    eval_config=getattr(custom_eval_config, "config", None),
                )


def _create_error_eval_logger(
    observation_span: ObservationSpan,
    custom_eval_config: CustomEvalConfig,
    eval_task_id: str | None,
    error: Exception | str,
):
    """
    Persist the outcome when an eval could not run for an observation span.

    A missing required span attribute is a skip — the eval never ran because
    there was no input — so the row is written with ``skipped_reason`` set and
    ``error=False``. Read paths key off ``skipped_reason`` to render "Skipped"
    and exclude these rows from failure-rate metrics. Genuine failures keep the
    ``error=True`` / ``output_str="ERROR"`` shape.
    """
    if not _span_trace_belongs_to_span_org(observation_span):
        _log_span_trace_outside_organization(observation_span)
        return
    skipped_reason = getattr(error, "skipped_reason", None)
    # Never the run's own text, which can quote a judge's reply.
    message = error if isinstance(error, str) else _run_failure_text(error)
    _persist_eval_logger(
        {
            "trace": observation_span.trace,
            "observation_span": observation_span,
            "output_metadata": (
                None
                if skipped_reason
                else {
                    "error": message,
                    **_denial_metadata(error),
                    **_engine_failure_metadata(error),
                }
            ),
            "eval_explanation": (
                None if skipped_reason else f"Error during evaluation: {message}"
            ),
            "results_explanation": {} if skipped_reason else {"reason": message},
            "eval_task_id": eval_task_id,
            "custom_eval_config": custom_eval_config,
            "error": skipped_reason is None,
            "error_message": None
            if skipped_reason
            else f"Error during evaluation: {message}",
            "output_str": None if skipped_reason else "ERROR",
            "skipped_reason": skipped_reason,
        }
    )


@temporal_activity(
    # Retry transient worker / LLM / network failures. The activity is
    # idempotent — an ``EvalLogger.filter(…).exists()`` check early in
    # the body short-circuits re-runs that already succeeded — so a
    # retry never double-writes. ``max_retries=0`` (the prior default)
    # meant any activity in flight during a worker restart or upstream
    # blip was silently dropped with no DLQ; on a 769-span fan-out we
    # observed ~86% of activities vanish across a few worker recycles.
    max_retries=3,
    retry_delay=60,
    time_limit=3600,
    queue="tasks_s",
)
# Primary for the whole run: run_evaluation dispatches this for a config it has
# just found on the primary, which may be seconds old, and the result this run
# saves checks that config again (EvalLogger.save runs full_clean).
@primary_required
def evaluate_observation_span(
    observation_span_id=None,
    custom_eval_config_id=None,
    feedback_id=None,
    project_id=None,
):
    if not observation_span_id or not custom_eval_config_id:
        raise ValueError(
            "observation_span_id and custom_eval_config_id are required parameters"
        )

    try:
        if project_id is not None and project_id != "":
            custom_eval_config = CustomEvalConfig.objects.get(
                id=custom_eval_config_id, project_id=project_id
            )
        else:
            custom_eval_config = CustomEvalConfig.objects.get(id=custom_eval_config_id)
        from tracer.services.clickhouse.v2.eval_loader import get_observation_span

        observation_span = get_observation_span(
            observation_span_id,
            project_id=_legacy_eval_span_project_id(project_id, custom_eval_config),
        )
        if str(custom_eval_config.project_id) != str(observation_span.project_id):
            raise CustomEvalConfig.DoesNotExist()
    except CustomEvalConfig.DoesNotExist:
        raise ValueError(
            f"CustomEvalConfig with id {custom_eval_config_id} does not exist."
        ) from None
    except ObservationSpan.DoesNotExist:
        raise ValueError(
            f"ObservationSpan with id {observation_span_id} does not exist."
        ) from None

    if not _span_trace_belongs_to_span_org(observation_span):
        _log_span_trace_outside_organization(observation_span)
        return False

    # mark all previous eval_logger as deleted
    soft_delete_eval_results(
        EvalLogger.objects.filter(
            observation_span=observation_span, custom_eval_config=custom_eval_config
        )
    )

    try:
        run_params = _process_mapping(
            custom_eval_config.mapping,
            observation_span,
            _mapping_template_for(custom_eval_config),
        )

        _execute_evaluation(
            observation_span_id=observation_span_id,
            custom_eval_config_id=custom_eval_config_id,
            eval_task_id=None,
            run_params=run_params,
            type=EXPERIMENT,
            feedback_id=feedback_id,
            project_id=observation_span.project_id,
        )
        return True
    except ValueError as e:
        # Expected validation failure (e.g. missing required input for the eval).
        # Recorded as a failed-eval result below; logged at WARNING so it does
        # not page Sentry as a code bug. A missing span attribute is a skip.
        logger.warning(
            "evaluate_observation_span_input_error", error_type=type(e).__name__
        )
        _create_error_eval_logger(observation_span, custom_eval_config, None, e)
        return False

    except Exception as e:
        # Keep unexpected failures visible, just like validation failures.
        # Recording the result does not schedule an automatic retry.
        _log_failure_class("evaluate_observation_span_failed", e)
        _create_error_eval_logger(observation_span, custom_eval_config, None, e)
        return False


def _persist_eval_logger(logger_kwargs):
    """Persist an eval result. Under the eval-task engine the result updates the
    already-materialized entry; otherwise a new EvalLogger row is created."""
    from tracer.services.eval_tasks.entries import persist_eval_result

    return persist_eval_result(logger_kwargs)


def _write_eval_logger(
    logger_kwargs, observation_span, custom_eval_config, eval_task_id, *, strict=False
):
    """Write composite eval results to EvalLogger.

    Composite evals return a logger_kwargs dict from _execute_composite_on_span
    but don't persist it internally (single evals do this in _execute_evaluation).

    ``strict`` re-raises a failed write. The eval-task engine passes it: there
    the write lands on the entry it is running, and a swallowed failure would
    leave that entry looking like a completed run with no result.
    """
    if not _span_trace_belongs_to_span_org(observation_span):
        _log_span_trace_outside_organization(observation_span)
        if strict:
            raise CrossOrganizationSpanTraceError(
                "Span trace belongs to another organization"
            )
        return
    logger_kwargs.pop("value", None)
    logger_kwargs.pop("log_id", None)
    logger_kwargs.setdefault("trace", observation_span.trace)
    logger_kwargs.setdefault("observation_span", observation_span)
    logger_kwargs.setdefault("custom_eval_config", custom_eval_config)
    logger_kwargs.setdefault("eval_task_id", eval_task_id)
    try:
        _persist_eval_logger(logger_kwargs)
    except Exception as e:
        _log_failure_class("composite_eval_logger_write_failed", e)
        if strict:
            raise


def _legacy_eval_span_project_id(project_id, custom_eval_config) -> str:
    """The project a span-id-only eval activity reads its span in.

    A span id is not unique across tenants, so the span read needs a project.
    A direct caller passes the span's verified project; an activity queued
    with only the span and config ids (run-evaluation fan-out, or a message
    queued before ``project_id`` existed) reads in the config's project, the
    project whose spans the config evaluates."""
    if project_id:
        return str(project_id)
    return str(custom_eval_config.project_id)


def _parse_eval_config_uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _project_eval_config_ids(
    eval_tags: list[dict[str, object]],
    project_id: uuid.UUID | str | None,
) -> set[uuid.UUID]:
    """Active CustomEvalConfig UUIDs in ``eval_tags`` belonging to ``project_id``."""
    if not project_id:
        return set()
    candidate_ids: set[uuid.UUID] = set()
    for eval_tag in eval_tags:
        parsed = _parse_eval_config_uuid(eval_tag.get("custom_eval_config_id"))
        if parsed is not None:
            candidate_ids.add(parsed)
    if not candidate_ids:
        return set()
    return set(
        CustomEvalConfig.no_workspace_objects.using("default")
        .filter(id__in=candidate_ids, project_id=project_id)
        .values_list("id", flat=True)
    )


def _runner_span_project_id(observation_span_id) -> str | None:
    """The project ``eval_observation_span_runner`` reads its span in, or None.

    The scheduler (``run_evals_on_spans``) dispatches spans it found in the
    Postgres span table, whose row names the span's project. Only that row
    decides the project. When it cannot be read (the span was deleted after
    dispatch, or the read failed) this returns None and the runner treats the
    span as missing. The version's eval tags are never used to pick a project:
    the client sets them, and a config id in them can name another
    organization's project."""
    from django.db import DatabaseError

    try:
        project_id = (
            ObservationSpan.no_workspace_objects.using("default")
            .filter(id=observation_span_id)
            .values_list("project_id", flat=True)
            .first()
        )
    except DatabaseError:
        return None
    return str(project_id) if project_id else None


def _redirect_retired_eval_task_activity(eval_task_id) -> bool:
    """Fail closed for per-row activities queued by the retired dispatcher.

    The supported entry worker calls the internal execution helpers directly,
    so an activity wrapper carrying ``eval_task_id`` can only be legacy work.
    Ensure the per-task workflow and never evaluate the stale row payload.
    """

    if eval_task_id in (None, ""):
        return False
    try:
        eval_task = EvalTask.objects.get(id=eval_task_id)
    except EvalTask.DoesNotExist:
        logger.warning(
            "legacy_eval_activity_task_missing",
            eval_task_id=str(eval_task_id),
        )
        return True

    # Runtime import avoids the eval.py <-> eval_tasks.py module import cycle.
    from tracer.utils.eval_tasks import _bridge_retired_dispatcher

    _bridge_retired_dispatcher(eval_task)
    return True


@temporal_activity(
    # See the retry rationale on ``evaluate_observation_span`` above;
    # this is the per-span activity dispatched by the eval-task cron
    # for observe-mode projects and is the one most exposed to worker
    # recycles during large fan-outs.
    max_retries=3,
    retry_delay=60,
    time_limit=3600,
    queue="tasks_s",
)
def evaluate_observation_span_observe(
    observation_span_id=None,
    custom_eval_config_id=None,
    eval_task_id=None,
    feedback_id=None,
    project_id=None,
):
    if _redirect_retired_eval_task_activity(eval_task_id):
        return
    if not observation_span_id or not custom_eval_config_id:
        raise ValueError(
            "observation_span_id and custom_eval_config_id are required parameters"
        )
    try:
        if project_id is not None and project_id != "":
            custom_eval_config = CustomEvalConfig.objects.get(
                id=custom_eval_config_id, project_id=project_id
            )
        else:
            custom_eval_config = CustomEvalConfig.objects.get(id=custom_eval_config_id)
        from tracer.services.clickhouse.v2.eval_loader import get_observation_span

        observation_span = get_observation_span(
            observation_span_id,
            project_id=_legacy_eval_span_project_id(project_id, custom_eval_config),
        )
        if str(custom_eval_config.project_id) != str(observation_span.project_id):
            raise CustomEvalConfig.DoesNotExist()
    except CustomEvalConfig.DoesNotExist:
        raise ValueError(
            f"CustomEvalConfig with id {custom_eval_config_id} does not exist."
        ) from None
    except ObservationSpan.DoesNotExist:
        raise ValueError(
            f"ObservationSpan with id {observation_span_id} does not exist."
        ) from None

    if not _span_trace_belongs_to_span_org(observation_span):
        _log_span_trace_outside_organization(observation_span)
        return False

    # Primary: feedback re-evaluation retires the old result just before
    # calling this; the replica may still show it live.
    if (
        EvalLogger.objects.using("default")
        .filter(
            observation_span_id=observation_span_id,
            custom_eval_config_id=custom_eval_config_id,
            eval_task_id=eval_task_id,
        )
        .exists()
    ):
        # ``EvalLogger.objects`` is BaseModelManager — soft-deleted rows are
        # already excluded, so an explicit ``deleted=False`` would be a
        # tautology.
        logger.info(
            f"EvalLogger with observation_span_id {observation_span_id} and custom_eval_config_id {custom_eval_config_id} already exists for eval task {eval_task_id}."
        )
        return

    # mark all previous eval_logger as deleted
    soft_delete_eval_results(
        EvalLogger.objects.filter(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            eval_task_id=eval_task_id,
        )
    )

    try:
        run_params = _process_mapping(
            custom_eval_config.mapping,
            observation_span,
            _mapping_template_for(custom_eval_config),
        )

        result = _execute_evaluation(
            observation_span_id=observation_span_id,
            custom_eval_config_id=custom_eval_config_id,
            eval_task_id=eval_task_id,
            run_params=run_params,
            type=OBSERVE,
            feedback_id=feedback_id,
            project_id=observation_span.project_id,
        )

        # Composite evals return a logger_kwargs dict instead of writing
        # to EvalLogger internally (single evals do it in _execute_evaluation).
        # Persist the composite result here.
        if isinstance(result, dict) and "trace" in result:
            _write_eval_logger(
                result,
                observation_span,
                custom_eval_config,
                eval_task_id,
            )

        # Clustering is eval-task-only, so an inline eval (no task id) can never
        # match and doesn't need the RPC. Eval-task rows still reach this path
        # via feedback-driven re-evaluation, which binds the original entry's
        # eval_task_id and never goes through ``run_entry`` — so this stays the
        # only clustering trigger for those rows.
        if eval_task_id:
            from tracer.tasks.eval_clustering import dispatch_eval_clustering

            dispatch_eval_clustering(observation_span.project_id)

        return True
    except ValueError as e:
        # Expected validation failure (missing/invalid eval input). WARNING
        # keeps it out of the Sentry issue stream.
        logger.warning(
            "evaluate_observation_span_observe_input_error",
            error_type=type(e).__name__,
        )
        _create_error_eval_logger(observation_span, custom_eval_config, eval_task_id, e)

        return False
    except Exception as e:
        # Same gap as evaluate_observation_span (#2334): the sibling
        # ValueError branch above records a failed-eval row, this one didn't.
        _log_failure_class("evaluate_observation_span_observe_failed", e)
        _create_error_eval_logger(observation_span, custom_eval_config, eval_task_id, e)
        return False


def _save_eval_status(observation_span, eval_status) -> None:
    """Save the span's ``eval_status`` and mirror the change to ClickHouse
    ``spans`` after commit (span_writer). Only the status is written, so a
    span deleted or edited while its evals ran keeps that change. A span read
    from ClickHouse is not saved to Postgres (eval_loader), so its stored row
    does not change and is not sent again."""
    from tracer.services.clickhouse.v2 import span_writer

    mirror = span_writer.span_dual_write_enabled()
    before = span_writer.stored_span_rows([observation_span.id]) if mirror else []
    observation_span.eval_status = eval_status
    observation_span.save(update_fields=["eval_status", "updated_at"])
    if mirror:
        # The status never moves the span's key, so a pre-image that could
        # not be read only makes the row count as changed.
        rows = span_writer.changed_span_rows(
            span_writer.stored_span_rows([observation_span.id]) or [], before or []
        )
        if rows:
            transaction.on_commit(lambda: span_writer.mirror_spans_to_clickhouse(rows))


@temporal_activity(
    # Same rationale as the two activities above — tag-triggered rerun
    # also benefits from idempotent retries.
    max_retries=3,
    retry_delay=60,
    time_limit=3600,
    queue="tasks_s",
)
# Primary for the whole run: the scheduler (run_evals_on_spans) finds the span
# on the primary and dispatches it at once, so the span, its eval configs and
# the rows this run writes may not be on the replica yet.
@primary_required
# One context cache for every eval tag of this span, see eval_context_cache.
@_with_eval_context_cache
def eval_observation_span_runner(observation_span_id, eval_tags):
    observation_span = None
    try:
        # Goes via CH 25.3 when EVAL_SPAN_READ_SOURCE=clickhouse (CH 25.3
        # span point-read replaces the heavy JSONB select on tracer_observation_span);
        # falls back to PG ORM otherwise. Raises ObservationSpan.DoesNotExist
        # in both modes — downstream `except` blocks unchanged.
        from tracer.services.clickhouse.v2.eval_loader import get_observation_span

        span_project_id = _runner_span_project_id(observation_span_id)
        if span_project_id is None:
            # Same handling as a span the loader cannot find: nothing is read
            # or scored, and the error below is raised for the activity.
            raise ObservationSpan.DoesNotExist(
                f"No readable span row for {observation_span_id}; "
                "refusing to pick its project another way."
            )
        observation_span = get_observation_span(
            observation_span_id, project_id=span_project_id
        )
        if not observation_span or not eval_tags:
            return
        if not _span_trace_belongs_to_span_org(observation_span):
            _log_span_trace_outside_organization(observation_span)
            _save_eval_status(observation_span, StatusType.FAILED.value)
            return

        if isinstance(eval_tags, str):
            try:
                eval_tags = json.loads(eval_tags)
            except json.JSONDecodeError:
                eval_tags = {}
                logger.warning(
                    "eval_tags JSON decode failed, defaulting to empty dict."
                )

        span_tags = span_type_eval_tags(eval_tags)
        allowed_config_ids = _project_eval_config_ids(
            span_tags, observation_span.project_id
        )
        # Tags with an unset type or value are skipped; one of them used to
        # raise here and stop the remaining evals for the span.
        ran_config_ids = set()
        for eval_tag in span_tags:
            custom_eval_config_id = eval_tag.get("custom_eval_config_id")
            config_uuid = _parse_eval_config_uuid(custom_eval_config_id)
            if config_uuid is None or config_uuid not in allowed_config_ids:
                logger.warning(
                    "eval_observation_span_runner_skipped_out_of_project_config",
                    observation_span_id=str(observation_span.id),
                    project_id=str(observation_span.project_id),
                )
                continue

            if eval_tag["value"].lower() == observation_span.observation_type:
                # A version keeps every copy of a tag it was sent. Another run
                # of the same evaluation adds no result, so one is enough.
                if config_uuid in ran_config_ids:
                    continue
                ran_config_ids.add(config_uuid)
                try:
                    evaluate_observation_span(
                        observation_span.id,
                        custom_eval_config_id,
                        project_id=observation_span.project_id,
                    )
                except Exception as e:
                    reason = _failure_reason(
                        e, "eval_observation_span_runner_eval_failed"
                    )
                    if not _span_trace_belongs_to_span_org(observation_span):
                        continue
                    custom_eval_config = (
                        CustomEvalConfig.no_workspace_objects.using("default")
                        .filter(
                            id=config_uuid,
                            project_id=observation_span.project_id,
                        )
                        .first()
                    )
                    if custom_eval_config is None:
                        continue
                    EvalLogger.objects.create(
                        trace=observation_span.trace,
                        observation_span=observation_span,
                        output_metadata={
                            "error": reason,
                            "observation_type": observation_span.observation_type,
                        },
                        eval_explanation=f"Error during evaluation: {reason}",
                        results_explanation={"reason": reason},
                        output_str="ERROR",
                        error=True,
                        error_message=f"Error during evaluation: {reason}",
                        custom_eval_config=custom_eval_config,
                    )

        # TODO(tech-debt): Setting eval_status on the span is lossy — it collapses
        # N eval results into one flag. Should be derived from EvalLogger rows instead.
        _save_eval_status(observation_span, StatusType.COMPLETED.value)
    except Exception as e:
        _log_failure_class("eval_observation_span_runner_failed", e)
        if observation_span is None:
            # The span did not load, so there is nothing to mark failed. Raise
            # the load error so the activity retries it.
            raise
        _save_eval_status(observation_span, StatusType.FAILED.value)


def score_evals(evals: list):
    """
    Calculate average score for a list of EvalLogger entries.

    Args:
        evals: List of EvalLogger objects
    Returns:
        float: Average score (0-100) or 0 if no valid evaluations
    """
    if not evals:
        return {
            "avg_score": 0,
            "eval_response_data": {},
        }

    total_count = len(evals)
    valid_scores = []
    valid_scores_list = []
    eval_response_data = {}

    for eval_log in evals:
        # if eval_log.eval_id is None:
        #     continue

        custom_eval_config = eval_log.custom_eval_config

        if custom_eval_config and custom_eval_config.id not in eval_response_data:
            eval_response_data[str(custom_eval_config.id)] = {
                "passed_count": 0,
                "failed_count": 0,
                "count": 0,
                "failed_traces_count": 0,
                "failed_traces_ids": [],
                "name": "Low " + custom_eval_config.name,
            }

        eval_response_data[str(custom_eval_config.id)]["count"] += 1
        eval_response_data[str(custom_eval_config.id)]["name"] = (
            "Low " + custom_eval_config.name
        )

        # Handle boolean outputs (Pass/Fail)
        if eval_log.output_bool is not None:
            if eval_log.output_bool:
                valid_scores.append(100)
                eval_response_data[str(custom_eval_config.id)]["passed_count"] += 1
            else:
                valid_scores.append(0)
                eval_response_data[str(custom_eval_config.id)]["failed_count"] += 1
                if (
                    eval_log.trace.id
                    not in eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_ids"
                    ]
                ):
                    eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_count"
                    ] += 1
                    eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_ids"
                    ].append(eval_log.trace.id)
            continue

        # Handle float outputs (direct scores)
        if eval_log.output_float is not None:
            # Ensure score is between 0-100
            score = min(max(eval_log.output_float * 100, 0), 100)
            valid_scores.append(score)
            if score >= 30:
                eval_response_data[str(custom_eval_config.id)]["passed_count"] += 1
            else:
                eval_response_data[str(custom_eval_config.id)]["failed_count"] += 1
                if (
                    eval_log.trace.id
                    not in eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_ids"
                    ]
                ):
                    eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_count"
                    ] += 1
                    eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_ids"
                    ].append(eval_log.trace.id)
            continue

        # Handle string outputs ("Passed"/"Failed")
        if eval_log.output_str:
            if eval_log.output_str.lower() == "passed":
                valid_scores.append(100)
                eval_response_data[str(custom_eval_config.id)]["passed_count"] += 1
            elif (
                eval_log.output_str.lower() == "failed"
                or eval_log.output_str.lower() == "error"
            ):
                valid_scores.append(0)
                eval_response_data[str(custom_eval_config.id)]["failed_count"] += 1
                if (
                    eval_log.trace.id
                    not in eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_ids"
                    ]
                ):
                    eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_count"
                    ] += 1
                    eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_ids"
                    ].append(eval_log.trace.id)
            else:
                valid_scores.append(100)
                eval_response_data[str(custom_eval_config.id)]["passed_count"] += 1

            continue

        if eval_log.output_str_list:
            unique_values = set()
            if isinstance(eval_log.output_str_list, list):
                unique_values.update(eval_log.output_str_list)
                valid_scores_list.extend(list(unique_values))
                valid_scores_list = list(set(valid_scores_list))
                eval_response_data[str(custom_eval_config.id)]["passed_count"] += 1
            else:
                eval_response_data[str(custom_eval_config.id)]["failed_count"] += 1
                if (
                    eval_log.trace.id
                    not in eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_ids"
                    ]
                ):
                    eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_count"
                    ] += 1
                    eval_response_data[str(custom_eval_config.id)][
                        "failed_traces_ids"
                    ].append(eval_log.trace.id)

    # Calculate average score
    if len(valid_scores) > 0:
        return {
            "avg_score": round(sum(valid_scores) / total_count, 2),
            "eval_response_data": eval_response_data,
        }

    if len(valid_scores_list) > 0:
        return {
            "avg_score": valid_scores_list,
            "eval_response_data": eval_response_data,
        }

    return {"avg_score": 0, "eval_response_data": eval_response_data}


def avg_latency(evals: list):
    total_count = 0
    total_latency = 0

    for eval_log in evals:
        try:
            latency = eval_log.latency_ms
            total_latency += latency
            total_count += 1
        except Exception:
            logger.error("ERROR FETCHIHNG LATENCY")
            pass
    if total_count == 0:
        return 0
    return round(total_latency / total_count, 2)


def avg_cost(evals: list):
    total_count = 0
    total_cost = 0

    for eval_log in evals:
        try:
            # cost = eval_log.observation_span.prompt_tokens
            if eval_log.prompt_tokens is not None:
                total_cost += eval_log.prompt_tokens * 0.00000015
            if eval_log.completion_tokens is not None:
                total_cost += eval_log.completion_tokens * 0.0000006
            # total_cost += cost
            total_count += 1
        except Exception:
            logger.error("ERROR FETCHIHNG COST")
            pass
    if total_count == 0:
        return 0
    return round(total_cost / total_count, 2)


def avg_tokens(evals: list):
    total_count = 0
    total_tokens = 0

    for eval_log in evals:
        try:
            tokens = eval_log.total_tokens
            total_tokens += tokens
            total_count += 1
        except Exception:
            logger.error("ERROR FETCHIHNG COST")
            pass
    if total_count == 0:
        return 0
    return round(total_tokens / total_count, 2)


def score_categorical(evals: list, value):
    if not evals:
        return {
            "avg_score": 0,
        }
    passed_count = 0

    total_count = len(evals)

    for eval_log in evals:
        if eval_log.output_str_list:
            if value in eval_log.output_str_list:
                passed_count += 1

    return round(passed_count / total_count, 2) * 100 if total_count > 0 else 0


# ============================================================================
# Trace + session evaluator helpers
# ============================================================================
#
# The trace and session evaluators mirror evaluate_observation_span_observe
# but resolve their mapping variables from a different subject (a Trace or a
# TraceSession instead of an ObservationSpan), and write to EvalLogger with
# different target_type / FK shape:
#
#   target_type='trace'   -> observation_span = trace's root span,
#                            trace = the trace, trace_session = NULL
#   target_type='session' -> observation_span = NULL, trace = NULL,
#                            trace_session = the session
#
# Mapping resolvers walk dotted paths against the subject:
#
#   Trace fields:  ``input``, ``output``, ``name``, ``error``, ``tags``,
#                  ``metadata``, ``external_id``
#   Session fields: ``name``, ``bookmarked``
#   Hierarchy:      ``spans.<n>.<field>`` (n = 0-indexed integer or
#                   ``first``/``last``); for sessions also
#                   ``traces.<n>.spans.<m>.<field>``.
#
# Composite eval support spans all three row types: span, trace, and
# session evaluators each have a `_execute_composite_on_*` helper that
# fans out to `execute_composite_children_sync` and returns a
# `logger_kwargs` dict matching the target_type-specific FK shape.


# ── Anchor span resolution ──
#
# Trace-level eval rows MUST land with a non-NULL observation_span (per the
# EvalLogger check constraint). The "anchor" is the trace's root span — the one
# whose parent_span_id is NULL. If a trace has no explicit root (anomalous
# data), fall back to the earliest span by start_time. If a trace has zero
# spans, return None — the caller records failure on EvalTask.failed_spans
# and skips the EvalLogger write.


def _find_anchor_span(trace: Trace):
    # Root spans (parent_span_id empty) sort first; ties break on start_time
    # then id for determinism. Empty traces → None, matching the contract.
    from tracer.services.clickhouse.v2.eval_loader import (
        _read_source,
        filter_observation_spans_by_trace,
    )

    if _read_source() == "clickhouse":
        spans = filter_observation_spans_by_trace(
            str(trace.id), project_id=trace.project_id
        )
        if not spans:
            return None
        spans.sort(
            key=lambda s: (
                0 if not s.parent_span_id else 1,
                s.start_time is None,
                s.start_time,
                str(s.id),
            )
        )
        return spans[0]

    from django.db.models import Case, IntegerField, When

    return (
        trace.observation_spans.filter(project_id=trace.project_id)
        .annotate(
            _root_rank=Case(
                When(parent_span_id__isnull=True, then=0),
                default=1,
                output_field=IntegerField(),
            )
        )
        .order_by("_root_rank", "start_time", "id")
        .first()
    )


# ── Path resolution ──
#
# Recursive walker that handles the dot-notation grammar specified in the
# row_type plan: scalar fields, JSONField traversal, indexed/positional
# child collections (``spans.0`` / ``spans.first`` / ``traces.last``), and
# composed paths through children (``traces.0.spans.0.input``).


def _resolve_collection_path(items: list, path: str, item_resolver):
    """Walk into an ordered collection — supports indices and ``first``/``last``."""
    if not path:
        return items
    parts = path.split(".", 1)
    head = parts[0]
    rest = parts[1] if len(parts) > 1 else ""

    if head == "first":
        return item_resolver(items[0], rest) if items else _MISSING
    if head == "last":
        return item_resolver(items[-1], rest) if items else _MISSING

    try:
        idx = int(head)
    except ValueError:
        return _MISSING
    if idx < 0 or idx >= len(items):
        return _MISSING
    return item_resolver(items[idx], rest)


# Allow-list of model attributes the trace + session mapping resolvers
# expose. Prevents users from mapping eval inputs to internal Django state
# (``_state``, ``pk``, manager refs, methods, FK-Model objects) and keeps
# the mappable surface a deliberate API contract — not "whatever happens
# to be on the model". When a new field is added to one of these models,
# decide whether it belongs in the eval-mapping surface and update the
# set if so. Span resolution intentionally has no allow-list — it routes
# through the OTel ``span_attributes`` JSONField bag, which is the
# canonical surface the span mapping picker exposes today.
_TRACE_PUBLIC_FIELDS = frozenset(
    {"input", "output", "name", "error", "tags", "metadata", "external_id"}
)
_SESSION_PUBLIC_FIELDS = frozenset({"name", "bookmarked"})
# ``transcript``: the whole conversation as ordered "User:/Assistant:" turns,
# so one evaluator can read a session end to end. Clipped on turn boundaries
# (first turns and the latest kept) to stay inside judge input limits.
SESSION_TRANSCRIPT_FIELD = "transcript"
_TRANSCRIPT_MAX_CHARS = 60000
_TRANSCRIPT_TURN_CHARS = 4000


def _transcript_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        candidate = value
    else:
        text = str(value)
        stripped = text.strip()
        if stripped[:1] not in "[{":
            return text
        try:
            candidate = json.loads(stripped)
        except ValueError:
            return text
    if isinstance(candidate, dict):
        for key in ("content", "text", "message", "output", "input", "query"):
            if isinstance(candidate.get(key), str):
                return candidate[key]
        candidate = candidate.get("messages", candidate)
    if isinstance(candidate, list):
        for message in reversed(candidate):
            if isinstance(message, dict) and message.get("role") in ("user", "human"):
                content = message.get("content")
                return content if isinstance(content, str) else json.dumps(content)
    return json.dumps(candidate) if not isinstance(candidate, str) else candidate


# ``trace_tree``: every span of a trace in start order, indented under its
# parent, with its kind, name, model, latency, error and clipped input/output,
# so a judge can read tool calls, retrieval and intermediate LLM calls rather
# than only the root's input and output. ``transcript_full`` on a session is
# the same for each of its traces, turn by turn.
TRACE_TREE_FIELD = "trace_tree"
SESSION_FULL_TRANSCRIPT_FIELD = "transcript_full"
_TREE_MAX_CHARS = 60000
_TREE_FIELD_CHARS = 1500
_TREE_KEEP_ENDS = 12


def _span_text(value) -> str:
    text = _transcript_text(value)
    return " ".join(str(text or "").split())


def _clip_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _span_block(span, depth: int, number: int, field_chars: int) -> str:
    indent = "  " * depth
    kind = str(getattr(span, "observation_type", "") or "span").lower()
    head = f"{indent}[{number}] {kind} · {getattr(span, 'name', '') or 'unnamed'}"
    model = getattr(span, "model", None)
    if model:
        head += f" · {model}"
    latency = getattr(span, "latency_ms", None)
    if latency:
        head += f" · {int(latency)} ms"
    status = str(getattr(span, "status", "") or "").upper()
    if status == "ERROR":
        message = _clip_text(_span_text(getattr(span, "status_message", "")), 300)
        head += f" · ERROR{': ' + message if message else ''}"
    lines = [head]
    for label, attr in (("in", "input"), ("out", "output")):
        text = _span_text(getattr(span, attr, None))
        if text:
            lines.append(f"{indent}  {label}: {_clip_text(text, field_chars)}")
    return "\n".join(lines)


# Over budget, a tree's input and output shrink to these before any span is
# left out, and then the first and latest of these many spans stay.
_TREE_SHRUNK_FIELD_CHARS = (600, 300, 150)
_TREE_KEEP_ENDS_STEPS = (_TREE_KEEP_ENDS, 6, 3, 1)
# Where a text over budget is cut anyway, it says so.
_CUT_MARK = "\n[… cut to fit …]"


def _clip_marked(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(_CUT_MARK))] + _CUT_MARK


def render_trace_tree(spans, *, max_chars: int = _TREE_MAX_CHARS) -> str:
    """A trace's spans as an indented outline for a judge, within budget.

    Over budget, every span's input and output shrink first. If that isn't
    enough, spans in the middle are left out (the first and latest stay, and
    every errored one), each gap marked with how many went: nothing is left
    out without a mark."""
    if not spans:
        return ""
    by_id = {str(s.id): s for s in spans}

    def depth(span) -> int:
        seen, node, d = set(), span, 0
        while True:
            parent = str(getattr(node, "parent_span_id", "") or "")
            if not parent or parent not in by_id or parent in seen:
                return d
            seen.add(parent)
            node, d = by_id[parent], d + 1

    depths = [depth(span) for span in spans]

    def block(i: int, field_chars: int) -> str:
        return _span_block(spans[i], depths[i], i + 1, field_chars)

    for field_chars in (_TREE_FIELD_CHARS, *_TREE_SHRUNK_FIELD_CHARS):
        text = "\n".join(block(i, field_chars) for i in range(len(spans)))
        if len(text) <= max_chars:
            return text
    field_chars = _TREE_SHRUNK_FIELD_CHARS[-1]
    errored = {
        i
        for i, span in enumerate(spans)
        if str(getattr(span, "status", "") or "").upper() == "ERROR"
    }
    for ends in _TREE_KEEP_ENDS_STEPS:
        keep = errored | set(range(min(ends, len(spans))))
        keep |= set(range(max(0, len(spans) - ends), len(spans)))
        out, skipped = [], 0
        for i in range(len(spans)):
            if i in keep:
                if skipped:
                    out.append(f"[… {skipped} spans omitted …]")
                    skipped = 0
                out.append(block(i, field_chars))
            else:
                skipped += 1
        if skipped:
            out.append(f"[… {skipped} spans omitted …]")
        text = "\n".join(out)
        if len(text) <= max_chars:
            return text
    return _clip_marked(text, max_chars)


def _fit_turns(turns: list[str], max_chars: int) -> str:
    """A session's turns within budget: all of them, else the first two and
    as many of the latest as fit, the turns between marked as left out."""
    text = "\n\n".join(turns)
    if len(text) <= max_chars:
        return text
    head, tail, used = turns[:2], [], sum(len(t) for t in turns[:2])
    for turn in reversed(turns[2:]):
        if used + len(turn) > max_chars:
            break
        tail.insert(0, turn)
        used += len(turn)
    skipped = len(turns) - len(head) - len(tail)
    return "\n\n".join(head + [f"[… {skipped} turns omitted …]"] + tail)


# A turn of a long session keeps at least this much of its outline; past
# what fits at that, the turns in the middle are left out, marked.
_TURN_MIN_CHARS = 1500
# "[Turn 12]\n" and the blank line between turns.
_TURN_HEAD_CHARS = 16


def render_session_full_transcript(traces, spans_of) -> str:
    """Every turn of a session as its span outline, each within an equal
    share of the budget, so the latest turns are never cut off the end."""
    if not traces:
        return ""
    per_turn = max(_TURN_MIN_CHARS, _TREE_MAX_CHARS // len(traces) - _TURN_HEAD_CHARS)
    turns = [
        f"[Turn {i}]\n{render_trace_tree(spans_of(t), max_chars=per_turn)}"
        for i, t in enumerate(traces, start=1)
    ]
    return _fit_turns(turns, _TREE_MAX_CHARS)


def render_session_transcript(traces) -> str:
    """Ordered turns of a session's traces as plain text for a judge."""

    def clip(text):
        text = " ".join(str(text or "").split())
        return (
            text
            if len(text) <= _TRANSCRIPT_TURN_CHARS
            else text[: _TRANSCRIPT_TURN_CHARS - 1] + "…"
        )

    turns = [
        f"[Turn {i}] User: {clip(_transcript_text(getattr(t, 'input', None)))}\n"
        f"Assistant: {clip(_transcript_text(getattr(t, 'output', None)))}"
        for i, t in enumerate(traces, start=1)
    ]
    return _fit_turns(turns, _TRANSCRIPT_MAX_CHARS)


# Span model fields that are stored as dedicated DB columns (not inside
# ``span_attributes``).  The eval mapping picker can expose these via
# ``spans.<n>.<field>`` paths, but they won't be found by
# ``_resolve_attr(span_attrs, …)`` because they live on the Django model,
# not in the JSON bag.  This allow-list mirrors the pattern used by
# ``_TRACE_PUBLIC_FIELDS`` above.
_SPAN_PUBLIC_FIELDS = frozenset(
    {
        "latency_ms",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost",
        "response_time",
        "model",
        "name",
        "observation_type",
        "status",
        "status_message",
        "provider",
        "input",
        "output",
    }
)

_SAFE_FILTER_MAPPING_ERROR = (
    "Evaluation task filter mapping could not be resolved safely."
)
_task_filter_witnesses: ContextVar[tuple[dict, ...]] = ContextVar(
    "eval_task_filter_witnesses", default=()
)
_trace_span_memo: ContextVar[dict[str, list] | None] = ContextVar(
    "eval_trace_span_memo", default=None
)
# Set only by a read path that hands resolved values over (the eval
# playground's session mapping, through
# ``model_hub.utils.eval_playground_span_context.span_recordings_withheld``): a
# callable returning a span's attributes as that path may serve them. Default
# None = attributes are read as stored, as eval tasks always read them.
_span_attributes_gate: ContextVar = ContextVar(
    "eval_span_attributes_gate", default=None
)


def _gated_span_attributes(span) -> dict:
    """A span's attributes as the read path's gate serves them.

    The gate is handed the span's metadata column too, so a span linked to
    its call in the metadata only is gated as the span list and detail gate
    it, and its trace id, so a span of a trace another span of which links
    the call is gated as the trace detail gates it.
    """
    from tracer.services.simulation_recordings import recording_resource_marks
    from tracer.utils.attribute_accessor import get_span_attributes

    span_attrs = get_span_attributes(span)
    gate = _span_attributes_gate.get()
    if gate is None:
        return span_attrs
    served: dict = gate(
        span_attrs,
        getattr(span, "metadata", None),
        trace_id=getattr(span, "trace_id", None),
        span_resource=recording_resource_marks(
            getattr(span, "resource_attributes", None)
        ),
    )
    return served


def _resolve_span_path(span: ObservationSpan, path: str):
    """Walk a path against a span via the ``span_attributes`` bag.

    Routes through ``_resolve_attr(span_attrs, path)`` — same surface as the
    pre-existing ``_process_mapping`` resolver, so a saved span mapping that
    works at the span level also works when the path bottoms out at a span
    via ``spans.<n>.<field>`` from a trace or session resolver. The SDK
    mirrors model fields (``input``, ``output``, ``model``, etc.) into
    ``span_attributes`` during ingestion, so users don't lose access to
    them.

    The explicit ``span_attributes`` head case lets a path return the
    whole bag (``spans.0.span_attributes``) or walk into a nested key
    (``spans.0.span_attributes.foo.bar``) without going through the
    aliasing fallback in ``_resolve_attr``.

    Where a read path set ``_span_attributes_gate``, the attributes are read
    as it serves them.
    """
    if not path:
        return span

    parts = path.split(".", 1)
    head = parts[0]
    rest = parts[1] if len(parts) > 1 else ""

    if head == "span_attributes":
        span_attrs = _gated_span_attributes(span)
        if not rest:
            return span_attrs
        return _resolve_attr(span_attrs, rest)

    span_attrs = _gated_span_attributes(span)
    result = _resolve_attr(span_attrs, path)
    if result is not _MISSING:
        return result

    if head in _SPAN_PUBLIC_FIELDS and not rest:
        value = getattr(span, head, _MISSING)
        if value is not _MISSING:
            return value

    return _MISSING


def _ordered_trace_spans(trace: Trace) -> list:
    """Load one trace's spans once per mapping and preserve physical order."""

    memo = _trace_span_memo.get()
    memo_key = f"{trace.project_id}:{trace.id}"
    if memo is not None and memo_key in memo:
        return memo[memo_key]

    from tracer.services.clickhouse.v2.eval_loader import (
        _read_source,
        filter_observation_spans_by_trace,
    )

    if _read_source() == "clickhouse":
        # A read path that gates the attributes it serves reads every span
        # with its attributes_extra, so the gate reads every link a span holds
        # there (its eval attributes, a raw provider log held as an object)
        # before any of its attributes is served. Otherwise spans stay lean
        # but for the heavy ids a lean-first wrapper set.
        load_options: dict = (
            {"include_heavy": True}
            if _span_attributes_gate.get() is not None
            else {"heavy_span_ids": _heavy_span_ids.get()}
        )
        spans = sorted(
            filter_observation_spans_by_trace(
                str(trace.id), project_id=trace.project_id, **load_options
            ),
            key=lambda s: (s.start_time is None, s.start_time, str(s.id)),
        )
    else:
        # Pinned to the trace's project: spans of another project can name the
        # same trace id.
        spans = list(
            trace.observation_spans.filter(project_id=trace.project_id).order_by(
                "start_time", "id"
            )
        )
    limits = _session_mapping_limits.get()
    span_budget = _session_mapping_span_budget.get()
    if limits is not None and span_budget is not None:
        max_spans = limits[1]
        span_budget[0] += len(spans)
        if span_budget[0] > max_spans:
            raise SessionMappingLimitExceeded(
                "spans",
                limit=max_spans,
                observed=span_budget[0],
            )
    _prime_span_attributes_gate(spans, trace=trace)
    if memo is not None:
        memo[memo_key] = spans
    return spans


def _prime_span_attributes_gate(spans, trace=None) -> None:
    """Hand a trace's spans to the read path's gate before any is read.

    Only where a read path set ``_span_attributes_gate`` with a ``prime``
    hook (``span_recordings_withheld``), so it asks once for the trace's
    spans rather than once per span, their metadata columns and trace ids
    included. ``trace``, the trace row the spans were read for, gives the
    gate the trace's project and the row's own metadata, so it can decide
    the trace by every stored row of it too. Eval tasks set no gate and read
    nothing more here.
    """
    gate = _span_attributes_gate.get()
    prime = getattr(gate, "prime", None)
    if prime is None:
        return
    from tracer.services.simulation_recordings import recording_resource_marks
    from tracer.utils.attribute_accessor import get_span_attributes

    spans = list(spans)
    # The mark and run fields of each span's resource attributes, which the
    # gate reads and which are never served.
    prime(
        [get_span_attributes(span) for span in spans],
        [getattr(span, "metadata", None) for span in spans],
        [getattr(span, "trace_id", None) for span in spans],
        [
            recording_resource_marks(getattr(span, "resource_attributes", None))
            for span in spans
        ],
        trace=trace,
    )


def _utc_datetime(value) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _witness_span(trace: Trace, witness: dict):
    """Resolve one namespaced witness by its full physical CH identity."""

    if str(witness.get("project_id") or "") != str(trace.project_id) or str(
        witness.get("trace_id") or ""
    ) != str(trace.id):
        raise ValueError(_SAFE_FILTER_MAPPING_ERROR)
    witness_start = _utc_datetime(witness.get("start_time"))
    witness_id = str(witness.get("span_id") or "")
    if witness_start is None or not witness_id:
        raise ValueError(_SAFE_FILTER_MAPPING_ERROR)
    matches = [
        span
        for span in _ordered_trace_spans(trace)
        if str(getattr(span, "id", "")) == witness_id
        and _utc_datetime(getattr(span, "start_time", None)) == witness_start
    ]
    if len(matches) != 1:
        raise ValueError(_SAFE_FILTER_MAPPING_ERROR)
    return matches[0]


def _filter_bound_span_for_path(trace: Trace, path: str):
    """Resolve an explicit or unique-key filter-bound span mapping."""

    witnesses = _task_filter_witnesses.get()
    if not witnesses:
        return None

    if path.startswith("filter_spans."):
        remainder = path[len("filter_spans.") :]
        parts = remainder.split(".", 1)
        if len(parts) != 2:
            raise ValueError(_SAFE_FILTER_MAPPING_ERROR)
        try:
            ordinal = int(parts[0])
        except ValueError:
            raise ValueError(_SAFE_FILTER_MAPPING_ERROR) from None
        matches = [
            witness for witness in witnesses if witness.get("filter_ordinal") == ordinal
        ]
        if len(matches) != 1:
            raise ValueError(_SAFE_FILTER_MAPPING_ERROR)
        return _witness_span(trace, matches[0]), parts[1]

    if not path.startswith("spans."):
        return None
    remainder = path[len("spans.") :]
    parts = remainder.split(".", 1)
    if len(parts) != 2:
        return None
    tail = parts[1]
    key = (
        tail[len("span_attributes.") :] if tail.startswith("span_attributes.") else tail
    )
    matches = [witness for witness in witnesses if witness.get("column_id") == key]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError(_SAFE_FILTER_MAPPING_ERROR)
    return _witness_span(trace, matches[0]), tail


def _resolve_trace_path(trace: Trace, path: str):
    """Walk a path against a trace; supports ``spans.<n>.<field>`` recursion."""
    if not path:
        return trace

    filter_bound = _filter_bound_span_for_path(trace, path)
    if filter_bound is not None:
        span, span_path = filter_bound
        return _resolve_span_path(span, span_path)

    parts = path.split(".", 1)
    head = parts[0]
    rest = parts[1] if len(parts) > 1 else ""

    if head in _TRACE_PUBLIC_FIELDS:
        value = getattr(trace, head)
        if not rest:
            return value
        walked = _walk_dotted_path(value, rest)
        return walked if walked is not None else _MISSING

    if head == "spans":
        return _resolve_collection_path(
            _ordered_trace_spans(trace), rest, _resolve_span_path
        )

    if head == TRACE_TREE_FIELD and not rest:
        return render_trace_tree(_ordered_trace_spans(trace))

    return _MISSING


# Per-``resolve_session_mapping_lean_first`` memo for ``_session_traces_ch``:
# maps ``(project_id, session_id)`` → the ordered hydrated trace list so the
# session heavy path resolves the trace list once — reused by the up-front
# heavy-id computation and by every ``traces.*`` lookup in
# ``_resolve_session_path`` — instead of re-running ``session_trace_ids`` +
# ``per_trace_root_span_start_times`` + a ``get_trace`` per trace each time.
# Default None = no active scope → always recompute (behaviour outside the
# wrapper is unchanged).
# Reusable per-request caps for eval playground / session mapping reads so
# wide sessions cannot trigger unbounded ClickHouse/PG trace and span fan-out.
SESSION_MAPPING_MAX_TRACES: int = 1000
SESSION_MAPPING_MAX_SPANS: int = 20000


class SessionMappingLimitExceeded(ValueError):
    """Raised when a session mapping exceeds per-request trace or span caps."""

    def __init__(self, resource: str, *, limit: int, observed: int) -> None:
        self.resource = resource
        self.limit = limit
        self.observed = observed
        super().__init__(
            f"Session mapping exceeds the maximum of {limit} {resource} per request "
            f"(found {observed}). An evaluation task can still run on this session."
        )


_session_traces_memo: ContextVar[dict | None] = ContextVar(
    "eval_session_traces_memo", default=None
)
_session_mapping_limits: ContextVar[tuple[int, int] | None] = ContextVar(
    "eval_session_mapping_limits", default=None
)
_session_mapping_span_budget: ContextVar[list[int] | None] = ContextVar(
    "eval_session_mapping_span_budget", default=None
)


@contextmanager
def session_mapping_limits(
    *,
    max_traces: int = SESSION_MAPPING_MAX_TRACES,
    max_spans: int = SESSION_MAPPING_MAX_SPANS,
):
    """Bound traces and cumulative spans read during interactive session mapping.

    Background session evaluation tasks run without this context so large
    sessions continue to evaluate normally.
    """
    limits_token = _session_mapping_limits.set((max_traces, max_spans))
    budget_token = _session_mapping_span_budget.set([0])
    try:
        yield
    finally:
        _session_mapping_span_budget.reset(budget_token)
        _session_mapping_limits.reset(limits_token)


def _session_traces_ch(trace_session) -> list:
    """Return the session's CH traces ordered by earliest root-span start_time.

    Derives trace ids via ``session_trace_ids``, then loads and sorts the
    hydrated Trace objects by ``(root_start is None, root_start, str(id))``,
    matching the ordering ``list_traces_of_session`` and ``_resolve_session_path``
    produce in CH mode. Factored out so ``_heavy_span_ids_for_session_mapping``
    and ``_resolve_session_path`` share identical ordering without drift.

    Only valid in CH mode — callers are responsible for the ``_read_source()``
    guard.
    """
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.eval_loader import (
        EvalTelemetryReadError,
        get_trace,
    )

    _project_id = getattr(trace_session, "project_id", None)
    _session_id = getattr(trace_session, "id", None)
    if _project_id is None or _session_id is None:
        return []

    memo = _session_traces_memo.get()
    cache_key = (str(_project_id), str(_session_id))
    if memo is not None and cache_key in memo:
        return memo[cache_key]

    try:
        with get_reader() as reader:
            _trace_ids = reader.session_trace_ids(str(_project_id), str(_session_id))
    except EvalTelemetryReadError:
        raise
    except Exception as e:
        raise EvalTelemetryReadError(
            "Evaluation session traces could not be loaded from ClickHouse."
        ) from e

    limits = _session_mapping_limits.get()
    if limits is not None and len(_trace_ids) > limits[0]:
        raise SessionMappingLimitExceeded(
            "traces",
            limit=limits[0],
            observed=len(_trace_ids),
        )

    try:
        with get_reader() as reader:
            root_starts = reader.per_trace_root_span_start_times(
                [str(t) for t in _trace_ids],
                project_ids=[str(_project_id)],
            )
            traces = []
            for tid in _trace_ids:
                try:
                    traces.append(
                        get_trace(str(tid), reader=reader, project_id=_project_id)
                    )
                except Trace.DoesNotExist:
                    continue
    except EvalTelemetryReadError:
        raise
    except Exception as e:
        raise EvalTelemetryReadError(
            "Evaluation session trace ordering could not be loaded from ClickHouse."
        ) from e

    def _trace_order(t):
        key = root_starts.get(str(t.id)) or t.created_at
        return (key is None, key, str(t.id))

    traces.sort(key=_trace_order)

    if memo is not None:
        memo[cache_key] = traces
    return traces


def _render_session(field: str, traces) -> str:
    if field == SESSION_FULL_TRANSCRIPT_FIELD:
        return render_session_full_transcript(traces, _ordered_trace_spans)
    return render_session_transcript(traces)


def _resolve_session_path(trace_session: TraceSession, path: str):
    """Walk a path against a session; supports ``traces.<n>.spans.<m>.<field>``."""
    if not path:
        return trace_session

    parts = path.split(".", 1)
    head = parts[0]
    rest = parts[1] if len(parts) > 1 else ""

    if head in _SESSION_PUBLIC_FIELDS:
        value = getattr(trace_session, head)
        if not rest:
            return value
        walked = _walk_dotted_path(value, rest)
        return walked if walked is not None else _MISSING

    # Transcripts read the session's ordered traces; outside ClickHouse mode
    # they reuse the ``traces`` branch below to get the same ordering.
    transcript_requested = None
    if head in (SESSION_TRANSCRIPT_FIELD, SESSION_FULL_TRANSCRIPT_FIELD) and not rest:
        from tracer.services.clickhouse.v2.eval_loader import _read_source

        if _read_source() == "clickhouse":
            return _render_session(head, _session_traces_ch(trace_session))
        transcript_requested = head
        head, rest = "traces", ""

    if head == "traces":
        # Match the trace-listing UI's ordering (``list_traces_of_session``
        # in ``tracer/views/trace.py``): earliest root span's ``start_time``,
        # falling back to ``created_at`` when no root span has landed yet.
        # Without this, sessions whose traces share a ``created_at`` (the
        # SDK stamps every trace in a run with the same instant) tie-break
        # by id alphabetically -- picking a "trace 0" the user never sees
        # at the top of the trace list.
        from tracer.services.clickhouse.v2.eval_loader import _read_source

        if _read_source() == "clickhouse":
            # Delegate to the shared CH helper so the ordering here and in
            # ``_heavy_span_ids_for_session_mapping`` cannot drift.
            traces = _session_traces_ch(trace_session)
        else:
            from django.db.models import OuterRef, Subquery
            from django.db.models.functions import Coalesce

            from tracer.services.clickhouse.v2 import get_reader

            # Derive the session's trace ids from CH spans, NOT the
            # ``trace_session.traces`` reverse FK (Slice D, DESIGN §5 /
            # PG_ORM_READ_MIGRATION): post-flip the ``Trace.session`` FK is ``None``
            # for EVERY trace, so the reverse accessor returns EMPTY for ALL sessions
            # (and ``trace_session`` here is the UNSAVED vehicle
            # ``evaluate_trace_session_observe`` builds — it has no DB rows pointing at
            # it at all). ``session_trace_ids`` is remap-aware on the input id AND each
            # span's id, so a straddler yields its old∪new traces as one set and a
            # net-new session yields its real set. The vehicle carries ``.id`` and
            # its owning ``.project_id``. Trace stays PG → ``id__in``.
            _project_id = getattr(trace_session, "project_id", None)
            _session_id = getattr(trace_session, "id", None)
            if _project_id is None or _session_id is None:
                _trace_ids: list[str] = []
            else:
                with get_reader() as reader:
                    _trace_ids = reader.session_trace_ids(
                        str(_project_id), str(_session_id)
                    )

            limits = _session_mapping_limits.get()
            if limits is not None and len(_trace_ids) > limits[0]:
                raise SessionMappingLimitExceeded(
                    "traces",
                    limit=limits[0],
                    observed=len(_trace_ids),
                )

            root_start = (
                # Earliest-root-span ordering stays a PG correlated Subquery; the
                # trace SET is CH-derived above, the ORDERING remains PG.
                ObservationSpan.objects.filter(
                    project_id=OuterRef("project_id"),
                    trace_id=OuterRef("id"),
                    parent_span_id__isnull=True,
                )
                .order_by("start_time")
                .values("start_time")[:1]
            )
            # Pinned to the session's project: a trace id is chosen by the
            # client and can belong to another project's trace row.
            traces = (
                list(
                    Trace.objects.filter(
                        project_id=_project_id, id__in=_trace_ids, deleted=False
                    )
                    .annotate(_root_start=Coalesce(Subquery(root_start), "created_at"))
                    .order_by("_root_start", "id")
                )
                if _project_id is not None
                else []
            )
        if transcript_requested:
            return _render_session(transcript_requested, traces)
        return _resolve_collection_path(traces, rest, _resolve_trace_path)

    return _MISSING


def _public_fields(obj):
    """``json.dumps`` default for a mapped value: a bare model path
    ("traces", "spans", a trace or a span) becomes the public fields a mapping
    could name one by one, so every evaluator receives JSON rather than a
    Python object it cannot read."""
    from decimal import Decimal

    if isinstance(obj, (datetime, uuid.UUID)):
        return str(obj)
    if isinstance(obj, Decimal):
        return float(obj)
    fields = (
        _SPAN_PUBLIC_FIELDS
        if hasattr(obj, "observation_type")
        else _TRACE_PUBLIC_FIELDS
    )
    if not any(hasattr(obj, field) for field in fields):
        raise TypeError(f"{type(obj).__name__} is not a mappable value")
    out = {"id": str(getattr(obj, "id", ""))}
    out.update((field, getattr(obj, field, None)) for field in sorted(fields))
    return out


def _mapped_json(value) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, default=_public_fields)


def _process_trace_mapping(
    mapping: dict | None, trace: Trace, eval_template_id
) -> dict:
    """Resolve a saved mapping against a Trace.

    Mirrors ``_process_mapping`` (the span resolver) but walks the trace
    path grammar: trace fields, child-span aggregators, and dotted paths
    into ``spans.<n>.<field>``. Raises ``ValueError`` on a required-key
    miss so the caller writes an error EvalLogger row and continues.
    """
    if not mapping:
        return {}
    _require_mapping_paths(mapping, f"trace {trace.id}")

    parsed: dict = {}
    is_user_custom_eval = False

    try:
        given_eval_template = _mapping_template(eval_template_id)
        optional_keys = given_eval_template.config.get("optional_keys", []) or []
        is_user_custom_eval = bool(given_eval_template.config.get("custom_eval", False))
        for key in optional_keys:
            if key in mapping and (mapping[key] is None or mapping[key] == ""):
                mapping.pop(key)
    except EvalTemplate.DoesNotExist:
        # A missing EvalTemplate means we cannot determine which mapping
        # keys are optional, so treating every key as required would
        # produce misleading "Required attribute X not found" errors for
        # legitimately-optional keys. Fail fast — the caller writes a
        # failed EvalLogger row and continues, same as on a required-key
        # miss below.
        logger.error(
            f"EvalTemplate {eval_template_id} not found while processing "
            f"trace mapping for trace {trace.id}"
        )
        raise ValueError(f"EvalTemplate {eval_template_id} not found") from None

    for key, attribute in mapping.items():
        value = _resolve_trace_path(trace, attribute) if attribute else _MISSING
        if value is _MISSING:
            if is_user_custom_eval:
                # Custom eval: treat missing trace attribute as empty so
                # the shared validator can fail (all empty) or warn
                # (partial). Mirrors the span / dataset behaviour.
                parsed[key] = "" if attribute else NOT_GIVEN
                continue
            # Expected: the user's eval references an attribute absent on this
            # trace. Raw emitter before the ValueError that the outer
            # evaluate_trace_observe handler catches and persists as failed. Warning.
            logger.warning(
                f"Required attribute '{attribute}' for key '{key}' not found "
                f"on trace {trace.id}"
            )
            raise EvalInputError(
                f"Required attribute '{attribute}' for key '{key}' not found "
                f"on trace {trace.id}"
            )
        parsed[key] = _mapped_json(value)

    return parsed


# ── Lean-first trace-eval two-pass shim (A4: bound worker memory) ────────────────────────
# Per-execution set of span ids whose heavy columns (attributes_extra /
# span_events / resource_attrs) are needed for mapping resolution.  The
# default (None) means "load all spans lean"; the shim sets it to the
# minimal set on retry so only those spans pay the heavy fetch.
_heavy_span_ids: ContextVar[frozenset[str] | None] = ContextVar(
    "eval_trace_heavy_span_ids", default=None
)


def _is_heavy_span_tail(tail: str) -> bool:
    """True iff ``tail`` is NOT a bare public field — i.e. lives in the
    heavy JSON bag and won't be present in a lean span."""
    return tail not in _SPAN_PUBLIC_FIELDS


def _selector_index(sel: str, n: int) -> int | None:
    """Resolve a collection selector token to a list index.

    Returns None if the selector can't be resolved (empty list / out of
    range / non-integer token that isn't ``first``/``last``).
    """
    if n == 0:
        return None
    if sel == "first":
        return 0
    if sel == "last":
        return n - 1
    try:
        idx = int(sel)
    except ValueError:
        return None
    if idx < 0 or idx >= n:
        return None
    return idx


def _heavy_span_ids_for_trace_mapping(mapping: dict | None, trace) -> frozenset[str]:
    """Return the span ids referenced by heavy-tail ``spans.<sel>.<tail>``
    paths in *mapping*, resolved against *trace*'s lean spans.

    Scans the mapping values for ``spans.<sel>.<tail>`` paths where
    ``_is_heavy_span_tail(tail)`` and collects their selectors. If none
    reference a heavy tail, returns empty *without touching CH* — a mapping that
    only reads ``input``/``output``/scalar fields pays no span load here. When at
    least one does, loads the trace's sorted lean spans once (same sort key as
    ``_resolve_trace_path``) and resolves each selector to a span id.
    """
    if not mapping:
        return frozenset()

    selectors: list[str] = []
    for attribute in mapping.values():
        if not attribute or not attribute.startswith("spans."):
            continue
        # path: "spans.<sel>[.<tail>]"
        remainder = attribute[len("spans.") :]
        parts = remainder.split(".", 1)
        sel = parts[0]
        tail = parts[1] if len(parts) > 1 else ""
        if not tail or not _is_heavy_span_tail(tail):
            continue
        selectors.append(sel)
    if not selectors:
        return frozenset()

    from tracer.services.clickhouse.v2.eval_loader import (
        filter_observation_spans_by_trace,
    )

    # Load the sorted lean spans once (same sort key as _resolve_trace_path).
    spans = sorted(
        filter_observation_spans_by_trace(str(trace.id), project_id=trace.project_id),
        key=lambda s: (s.start_time is None, s.start_time, str(s.id)),
    )
    n = len(spans)

    heavy_ids: set[str] = set()
    for sel in selectors:
        idx = _selector_index(sel, n)
        if idx is None:
            continue
        heavy_ids.add(str(spans[idx].id))

    return frozenset(heavy_ids)


def resolve_trace_mapping_lean_first(
    mapping: dict | None,
    trace: Trace,
    template_id: int,
    *,
    filter_witnesses: list[dict] | tuple[dict, ...] | None = None,
) -> dict:
    """Lean-first wrapper around ``_process_trace_mapping`` for the CH eval path.

    Computes the span ids whose heavy columns (attributes_extra / span_events /
    resource_attrs) the mapping references *up front*, sets the contextvar so
    ``_resolve_trace_path`` fetches exactly those spans with full columns (all
    others stay lean), then resolves in a single pass. When the mapping
    references no heavy field (the common ``input``/``output`` case)
    ``_heavy_span_ids_for_trace_mapping`` short-circuits without a span load and
    every span loads lean — so the memory win is preserved.

    Computing the heavy set up front — rather than gating a heavy retry on a
    ``ValueError`` from a lean first pass — is required for correctness with
    custom evals: ``_process_trace_mapping`` resolves a missing attribute to
    ``""`` for a ``custom_eval`` template *without raising*, so a lean-only first
    pass would silently evaluate a heavy overflow field (e.g.
    ``spans.first.llm.messages.transcript``) as empty and never retry. It is also
    strictly cheaper on the heavy path (one lean + one heavy load, versus the
    old lean + lean + heavy).

    Falls through to plain ``_process_trace_mapping`` when not in CH mode
    (PG path already has full columns).
    """
    from tracer.services.clickhouse.v2.eval_loader import _read_source

    _require_mapping_paths(mapping, f"trace {trace.id}")

    if _read_source() != "clickhouse":
        return _process_trace_mapping(mapping, trace, template_id)

    normalized_witnesses: list[dict] = []
    for raw_witness in filter_witnesses or ():
        if not isinstance(raw_witness, dict):
            raise ValueError(_SAFE_FILTER_MAPPING_ERROR)
        try:
            ordinal = int(raw_witness.get("filter_ordinal"))
        except (TypeError, ValueError):
            raise ValueError(_SAFE_FILTER_MAPPING_ERROR) from None
        if ordinal < 0:
            raise ValueError(_SAFE_FILTER_MAPPING_ERROR)
        normalized_witnesses.append({**raw_witness, "filter_ordinal": ordinal})

    heavy_ids = set(_heavy_span_ids_for_trace_mapping(mapping, trace))
    heavy_ids.update(
        str(witness.get("span_id"))
        for witness in normalized_witnesses
        if witness.get("span_id")
    )
    witness_token = _task_filter_witnesses.set(tuple(normalized_witnesses))
    memo_token = _trace_span_memo.set({})
    token = _heavy_span_ids.set(frozenset(heavy_ids) or None)
    try:
        return _process_trace_mapping(mapping, trace, template_id)
    finally:
        _heavy_span_ids.reset(token)
        _trace_span_memo.reset(memo_token)
        _task_filter_witnesses.reset(witness_token)


def _heavy_span_ids_for_session_mapping(
    mapping: dict | None, trace_session
) -> frozenset[str]:
    """Return span ids referenced by heavy-tail ``traces.<sel_t>.spans.<sel_s>.<tail>``
    paths in *mapping*, resolved against *trace_session*'s ordered lean traces.

    Mirrors ``_heavy_span_ids_for_trace_mapping`` but one level up: iterates
    mapping values, parses ``traces.<sel_t>.spans.<sel_s>.<tail>`` paths where
    ``_is_heavy_span_tail(tail)`` is true, resolves ``<sel_t>`` against the
    session's CH-ordered trace list (via ``_session_traces_ch`` — same ordering
    as ``_resolve_session_path``), loads each selected trace's lean spans with
    the same sort key ``_resolve_trace_path`` uses, then resolves ``<sel_s>``
    via ``_selector_index`` to add that span's id. Returns the flat union across
    all paths (span ids are globally unique, so a flat set across traces is
    correct for the ``_heavy_span_ids`` contextvar).

    Loads each trace's spans lean (it never sets ``_heavy_span_ids``), and the
    outer ``resolve_session_mapping_lean_first`` calls it before setting that
    contextvar — so the id computation itself never triggers a heavy fetch.
    """
    if not mapping:
        return frozenset()

    # Parse the heavy-referencing paths first; only touch CH if at least one
    # ``traces.<sel_t>.spans.<sel_s>.<tail>`` value names a heavy span tail.
    pairs: list[tuple[str, str]] = []
    for attribute in mapping.values():
        if not attribute or not attribute.startswith("traces."):
            continue
        # path: "traces.<sel_t>.spans.<sel_s>.<tail>"
        remainder = attribute[len("traces.") :]
        parts = remainder.split(".", 1)
        sel_t = parts[0]
        rest_t = parts[1] if len(parts) > 1 else ""
        if not rest_t.startswith("spans."):
            continue
        spans_rest = rest_t[len("spans.") :]
        parts_s = spans_rest.split(".", 1)
        sel_s = parts_s[0]
        tail = parts_s[1] if len(parts_s) > 1 else ""
        if not tail or not _is_heavy_span_tail(tail):
            continue
        pairs.append((sel_t, sel_s))
    if not pairs:
        return frozenset()

    from tracer.services.clickhouse.v2.eval_loader import (
        filter_observation_spans_by_trace,
    )

    traces = _session_traces_ch(trace_session)
    n_traces = len(traces)

    # Cache lean spans per trace index — avoid re-loading for multiple paths
    # that reference different spans within the same trace.
    _spans_cache: dict[int, list] = {}

    heavy_ids: set[str] = set()
    for sel_t, sel_s in pairs:
        trace_idx = _selector_index(sel_t, n_traces)
        if trace_idx is None:
            continue
        trace = traces[trace_idx]

        if trace_idx not in _spans_cache:
            _spans_cache[trace_idx] = sorted(
                filter_observation_spans_by_trace(
                    str(trace.id), project_id=trace.project_id
                ),
                key=lambda s: (s.start_time is None, s.start_time, str(s.id)),
            )
        spans = _spans_cache[trace_idx]
        span_idx = _selector_index(sel_s, len(spans))
        if span_idx is None:
            continue
        heavy_ids.add(str(spans[span_idx].id))

    return frozenset(heavy_ids)


def resolve_session_mapping_lean_first(
    mapping: dict | None, trace_session, template_id
) -> dict:
    """Lean-first wrapper around ``_process_session_mapping`` for the CH eval path.

    Session twin of ``resolve_trace_mapping_lean_first``: computes the inner-span
    ids the mapping's ``traces.<sel_t>.spans.<sel_s>.<tail>`` paths reference *up
    front*, sets the contextvar so ``_resolve_trace_path`` heavy-fetches exactly
    those spans, then resolves in a single pass. Up-front (rather than a
    ``ValueError``-gated retry) is required for the same custom-eval reason as the
    trace path — a missing attribute resolves to ``""`` without raising, so a
    lean-only pass would silently evaluate a heavy overflow field as empty.

    Wraps the whole resolution in a ``_session_traces_memo`` scope so the
    session's ordered trace list is hydrated once and reused by both the
    heavy-id computation and every ``traces.*`` lookup in ``_resolve_session_path``
    — the session heavy branch previously re-ran ``session_trace_ids`` +
    ``per_trace_root_span_start_times`` + a ``get_trace`` per trace several times.

    Falls through to plain ``_process_session_mapping`` when not in CH mode
    (PG path already has full columns).
    """
    from tracer.services.clickhouse.v2.eval_loader import _read_source

    _require_mapping_paths(mapping, f"session {trace_session.id}")

    if _read_source() != "clickhouse":
        return _process_session_mapping(mapping, trace_session, template_id)

    memo_token = _session_traces_memo.set({})
    try:
        heavy_ids = _heavy_span_ids_for_session_mapping(mapping, trace_session)
        token = _heavy_span_ids.set(heavy_ids or None)
        try:
            return _process_session_mapping(mapping, trace_session, template_id)
        finally:
            _heavy_span_ids.reset(token)
    finally:
        _session_traces_memo.reset(memo_token)


def _process_session_mapping(
    mapping: dict | None, trace_session: TraceSession, eval_template_id
) -> dict:
    """Resolve a saved mapping against a TraceSession."""
    if not mapping:
        return {}
    _require_mapping_paths(mapping, f"session {trace_session.id}")

    parsed: dict = {}
    is_user_custom_eval = False

    try:
        given_eval_template = _mapping_template(eval_template_id)
        optional_keys = given_eval_template.config.get("optional_keys", []) or []
        is_user_custom_eval = bool(given_eval_template.config.get("custom_eval", False))
        for key in optional_keys:
            if key in mapping and (mapping[key] is None or mapping[key] == ""):
                mapping.pop(key)
    except EvalTemplate.DoesNotExist:
        # See ``_process_trace_mapping`` above for the rationale: silently
        # skipping optional-keys handling on a missing template produces
        # misleading "required attribute not found" errors. Fail fast.
        logger.error(
            f"EvalTemplate {eval_template_id} not found while processing "
            f"session mapping for session {trace_session.id}"
        )
        raise ValueError(f"EvalTemplate {eval_template_id} not found") from None

    for key, attribute in mapping.items():
        value = (
            _resolve_session_path(trace_session, attribute) if attribute else _MISSING
        )
        if value is _MISSING:
            if is_user_custom_eval:
                # Custom eval: treat missing session attribute as empty
                # so the shared validator can fail (all empty) or warn
                # (partial), matching dataset/span behaviour.
                parsed[key] = "" if attribute else NOT_GIVEN
                continue
            # Expected: the user's eval references an attribute absent on this
            # session. Raw emitter before the ValueError that the outer
            # evaluate_trace_session_observe handler catches and persists as failed. Warning.
            logger.warning(
                f"Required attribute '{attribute}' for key '{key}' not found "
                f"on session {trace_session.id}"
            )
            raise EvalInputError(
                f"Required attribute '{attribute}' for key '{key}' not found "
                f"on session {trace_session.id}"
            )
        parsed[key] = _mapped_json(value)

    return parsed


# ── Eval execution: trace ──


@restores_workspace_context
@_with_eval_context_cache
def _execute_evaluation_for_trace(
    *,
    trace: Trace,
    anchor_span: ObservationSpan,
    custom_eval_config: CustomEvalConfig,
    eval_task_id,
    run_params: dict,
    feedback_id=None,
):
    """Run the eval engine against a trace + persist the EvalLogger row.

    Twin of ``_execute_evaluation`` — same flow (cost log → run_eval → write
    logger), but resolves project/org/workspace off the trace and writes
    a target_type='trace' row anchored to ``anchor_span``. Composite
    templates fan out via ``_execute_composite_on_trace``; children log
    their own cost rows so the parent cost-log path is skipped.
    """
    from evaluations.constants import FUTUREAGI_EVAL_TYPES
    from evaluations.engine import EvalRequest, run_eval

    eval_template = custom_eval_config.eval_template
    if eval_template.template_type == "composite":
        logger_kwargs = _execute_composite_on_trace(
            trace=trace,
            anchor_span=anchor_span,
            custom_eval_config=custom_eval_config,
            eval_task_id=eval_task_id,
            run_params=run_params,
            feedback_id=feedback_id,
        )
        _persist_eval_logger(logger_kwargs)
        return
    # See _execute_evaluation: the run's version is resolved before its inputs
    # are checked, and without a pin the run takes the active version.
    run_version, run_template = _resolve_run_version(custom_eval_config, eval_template)
    if run_version is None:
        eval_template, resolved_version = _prepare_tracer_eval_template(
            eval_template,
            organization=getattr(trace.project, "organization", None),
        )
        run_template = eval_template
    else:
        resolved_version = run_version
    run_model = _run_model(custom_eval_config, run_version, run_template)
    eval_type_id = run_template.config.get("eval_type_id")
    futureagi_eval = eval_type_id in FUTUREAGI_EVAL_TYPES

    from tracer.services.tool_call_loop_input import (
        is_tool_call_loop_eval,
        trace_tool_call_input,
    )

    if is_tool_call_loop_eval(run_template):
        run_params = trace_tool_call_input(
            trace, run_template, custom_eval_config.config
        )

    # Apply the shared empty-input rules — see _execute_evaluation for
    # the rationale. Same partial_input warning gets attached to the
    # EvalLogger output_metadata so the trace-target row gets the badge.
    from model_hub.utils.eval_input_validation import validate_eval_inputs

    partial_input_warning, run_params = validate_eval_inputs(
        run_template, run_params, mapped_keys=(run_params or {}).keys()
    )

    org_id = str(trace.project.organization.id)
    workspace = trace.project.workspace
    if workspace is None:
        workspace = Workspace.objects.get(
            organization=trace.project.organization,
            is_default=True,
            is_active=True,
        )
    ws_id = str(workspace.id) if workspace else None

    gt_params = _inject_ground_truth(
        run_params,
        run_template,
        eval_type_id,
        organization_id=org_id,
        workspace_id=ws_id,
    )

    run_warnings = _collect_run_warnings(
        partial_input_warning,
        gt_params,
        run_template,
        organization_id=org_id,
        workspace_id=ws_id,
    )

    source_config = {
        "reference_id": str(trace.id),
        "is_futureagi_eval": futureagi_eval,
        "custom_eval_config_id": str(custom_eval_config.id),
        "project_id": str(trace.project_id),
        "mappings": run_params,
        "required_keys": list(run_params.keys()) if run_params else [],
        "trace_id": str(trace.id),
        "span_id": str(anchor_span.id),
        "target_type": EvalTargetType.TRACE.value,
        "source": "tracer",
    }
    if feedback_id:
        source_config["feedback_id"] = str(feedback_id)
    _stamp_eval_version(source_config, eval_template, resolved_version)

    api_call_type = _tracer_eval_api_call_type(
        run_model,
        template=run_template,
        runtime_config=custom_eval_config.config,
        mappings=run_params,
    )
    if (
        api_call_type == APICallTypeChoices.TURING_LARGE_EVALUATOR.value
        and run_model in _ROUTABLE_TURING_MODELS
    ):
        _enforce_tracer_routed_usage_limit(trace.project.organization, api_call_type)
    api_call_log_row = None
    if log_and_deduct_cost_for_api_request is not None:
        api_call_log_row = log_and_deduct_cost_for_api_request(
            organization=trace.project.organization,
            api_call_type=api_call_type,
            source="tracer" if not feedback_id else "feedback",
            source_id=eval_template.id,
            config=source_config,
            workspace=workspace,
        )
        if not api_call_log_row:
            raise ValueError("API call not allowed : Error validating the api call.")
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
            _enforce_tracer_routed_usage_limit(
                trace.project.organization,
                api_call_type,
                api_call_log_row=api_call_log_row,
            )

    # --- Set workspace context for tools that need org-scoping ---
    # See _execute_evaluation_for_session for rationale; same applies here.
    try:
        from tfc.middleware.workspace_context import set_workspace_context

        set_workspace_context(
            workspace=workspace,
            organization=trace.project.organization,
        )
    except Exception as _ctx_err:
        logger.warning("Failed to set workspace context for trace eval: %s", _ctx_err)

    try:
        # --- Build context for data_injection support (trace-scoped) ---
        # Mirrors the span-level _execute_evaluation block; see
        # trace_eval_contexts.
        _eval_inputs = dict(gt_params)
        _eval_inputs.update(
            trace_eval_contexts(
                trace, anchor_span, run_template, custom_eval_config.config
            )
        )

        with _judging(trace.project, workspace):
            result = _run_eval_with_task_cost(
                run_eval,
                EvalRequest(
                    eval_template=eval_template,
                    inputs=_eval_inputs,
                    model=custom_eval_config.model,
                    kb_id=(
                        getattr(
                            custom_eval_config.kb_id, "id", custom_eval_config.kb_id
                        )
                        if custom_eval_config.kb_id
                        else None
                    ),
                    runtime_config=custom_eval_config.config,
                    organization_id=org_id,
                    workspace_id=ws_id,
                    pinned_version=run_version,
                    agent_context_evidence=task_context_digest_enabled(),
                ),
                custom_eval_config=custom_eval_config,
            )
        run_warnings = _with_fit_warnings(run_warnings, result)

        if api_call_log_row is not None:
            config_dict = json.loads(api_call_log_row.config)
            config_dict.update(
                {
                    "input": result.data,
                    "output": _build_apicall_output(result, run_warnings),
                }
            )
            api_call_log_row.config = json.dumps(config_dict)
            api_call_log_row.status = APICallStatusChoices.SUCCESS.value
            api_call_log_row.save()

        # Dual-write: emit usage event for new billing system (cost-based)
        _emit_eval_billing(
            org_id=org_id,
            api_call_type=api_call_type,
            source_id=str(eval_template.id),
            target_type=EvalTargetType.TRACE.value,
            result=result,
            custom_eval_config=custom_eval_config,
            ws_id=ws_id,
            api_call_log_row=api_call_log_row,
            feedback_id=feedback_id,
            model=run_model,
            target_id=trace.id,
        )

        metadata = result.metadata
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except json.JSONDecodeError:
                metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}

        value = result.value
        response = {
            "data": result.data,
            "failure": result.failure,
            "reason": result.reason,
            "runtime": result.runtime,
            "model": result.model_used,
            "metrics": result.metrics,
            "metadata": result.metadata,
            "output": result.output_type,
            "start_time": result.start_time,
            "end_time": result.end_time,
            "duration": result.duration,
        }
        _output_metadata = {**metadata}
        _attach_warnings_to_metadata(response, _output_metadata, run_warnings)
        _attach_ran_on_model(_output_metadata, result)
        logger_kwargs = {
            "target_type": EvalTargetType.TRACE.value,
            "trace": trace,
            "observation_span": anchor_span,
            "trace_session": None,
            "output_metadata": _output_metadata,
            "eval_explanation": result.reason,
            "results_explanation": response,
            "eval_task_id": eval_task_id,
            "custom_eval_config": custom_eval_config,
            "eval_type_id": eval_type_id,
        }
    except Exception as e:  # noqa: BLE001 - recorded as a failed eval, text kept out
        _report_eval_failure(e)
        sandbox_cause = code_sandbox_cause(e)
        error_message = (
            sandbox_cause["reason"] if sandbox_cause else _run_failure_text(e)
        )
        record_eval_call_error(api_call_log_row, e, error_message)
        logger_kwargs = {
            "target_type": EvalTargetType.TRACE.value,
            "trace": trace,
            "observation_span": anchor_span,
            "trace_session": None,
            "output_metadata": {
                "error": error_message,
                **({"error_code": sandbox_cause["code"]} if sandbox_cause else {}),
                "custom_eval_config_name": custom_eval_config.name,
                "eval_template_name": eval_template.name,
                **_denial_metadata(e),
                **_engine_failure_metadata(e),
            },
            "eval_explanation": f"Error during evaluation: {error_message}",
            "results_explanation": {"reason": error_message},
            "output_str": "ERROR",
            "output_bool": None,
            "output_float": None,
            "output_str_list": [],
            "error": True,
            "error_message": f"Error during evaluation: {error_message}",
            "custom_eval_config": custom_eval_config,
            "eval_type_id": eval_type_id,
            "eval_task_id": eval_task_id,
        }
        value = "ERROR"

    if value != "ERROR":
        _dual_write_eval_value(
            value, _eval_config_output(custom_eval_config, run_template), logger_kwargs
        )

    _persist_eval_logger(logger_kwargs)


@restores_workspace_context
@_with_eval_context_cache
def _execute_evaluation_for_session(
    *,
    trace_session: TraceSession,
    custom_eval_config: CustomEvalConfig,
    eval_task_id,
    run_params: dict,
    feedback_id=None,
):
    """Twin of ``_execute_evaluation_for_trace`` but for sessions.

    Composite templates fan out via ``_execute_composite_on_session``;
    children log their own cost rows so the parent cost-log path is skipped.
    """
    from evaluations.constants import FUTUREAGI_EVAL_TYPES
    from evaluations.engine import EvalRequest, run_eval

    eval_template = custom_eval_config.eval_template
    if eval_template.template_type == "composite":
        logger_kwargs = _execute_composite_on_session(
            trace_session=trace_session,
            custom_eval_config=custom_eval_config,
            eval_task_id=eval_task_id,
            run_params=run_params,
            feedback_id=feedback_id,
        )
        _persist_eval_logger(logger_kwargs)
        return
    # See _execute_evaluation: the run's version is resolved before its inputs
    # are checked, and without a pin the run takes the active version.
    run_version, run_template = _resolve_run_version(custom_eval_config, eval_template)
    if run_version is None:
        eval_template, resolved_version = _prepare_tracer_eval_template(
            eval_template,
            organization=getattr(trace_session.project, "organization", None),
        )
        run_template = eval_template
    else:
        resolved_version = run_version
    run_model = _run_model(custom_eval_config, run_version, run_template)
    eval_type_id = run_template.config.get("eval_type_id")
    futureagi_eval = eval_type_id in FUTUREAGI_EVAL_TYPES

    # Shared empty-input rules — see _execute_evaluation for rationale.
    from model_hub.utils.eval_input_validation import validate_eval_inputs

    partial_input_warning, run_params = validate_eval_inputs(
        run_template, run_params, mapped_keys=(run_params or {}).keys()
    )

    org_id = str(trace_session.project.organization.id)
    workspace = trace_session.project.workspace
    if workspace is None:
        workspace = Workspace.objects.get(
            organization=trace_session.project.organization,
            is_default=True,
            is_active=True,
        )
    ws_id = str(workspace.id) if workspace else None

    gt_params = _inject_ground_truth(
        run_params,
        run_template,
        eval_type_id,
        organization_id=org_id,
        workspace_id=ws_id,
    )

    run_warnings = _collect_run_warnings(
        partial_input_warning,
        gt_params,
        run_template,
        organization_id=org_id,
        workspace_id=ws_id,
    )

    source_config = {
        "reference_id": str(trace_session.id),
        "is_futureagi_eval": futureagi_eval,
        "custom_eval_config_id": str(custom_eval_config.id),
        "project_id": str(trace_session.project_id),
        "mappings": run_params,
        "required_keys": list(run_params.keys()) if run_params else [],
        "session_id": str(trace_session.id),
        "target_type": EvalTargetType.SESSION.value,
        "source": "tracer",
    }
    if feedback_id:
        source_config["feedback_id"] = str(feedback_id)
    _stamp_eval_version(source_config, eval_template, resolved_version)

    api_call_type = _tracer_eval_api_call_type(
        run_model,
        template=run_template,
        runtime_config=custom_eval_config.config,
        mappings=run_params,
    )
    if (
        api_call_type == APICallTypeChoices.TURING_LARGE_EVALUATOR.value
        and run_model in _ROUTABLE_TURING_MODELS
    ):
        _enforce_tracer_routed_usage_limit(
            trace_session.project.organization, api_call_type
        )
    api_call_log_row = None
    if log_and_deduct_cost_for_api_request is not None:
        api_call_log_row = log_and_deduct_cost_for_api_request(
            organization=trace_session.project.organization,
            api_call_type=api_call_type,
            source="tracer" if not feedback_id else "feedback",
            source_id=eval_template.id,
            config=source_config,
            workspace=workspace,
        )
        if not api_call_log_row:
            raise ValueError("API call not allowed : Error validating the api call.")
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
            _enforce_tracer_routed_usage_limit(
                trace_session.project.organization,
                api_call_type,
                api_call_log_row=api_call_log_row,
            )

    # --- Set workspace context for tools that need org-scoping ---
    # The explore_trace tool's live DB actions (list_trace_spans, span_detail)
    # call get_current_organization() to enforce tenant isolation. The
    # ContextVar is request-bound and not set in Temporal worker contexts.
    # Set it here from the session's project so the agent can drill into
    # individual trace spans during exploration.
    try:
        from tfc.middleware.workspace_context import set_workspace_context

        set_workspace_context(
            workspace=workspace,
            organization=trace_session.project.organization,
        )
    except Exception as _ctx_err:
        logger.warning("Failed to set workspace context for session eval: %s", _ctx_err)

    try:
        # --- Build context for data_injection support (session-scoped) ---
        # Mirrors the span-level _execute_evaluation block; see
        # session_eval_contexts.
        _eval_inputs = dict(gt_params)
        _eval_inputs.update(
            session_eval_contexts(
                trace_session, run_template, custom_eval_config.config
            )
        )

        with _judging(trace_session.project, workspace):
            result = _run_eval_with_task_cost(
                run_eval,
                EvalRequest(
                    eval_template=eval_template,
                    inputs=_eval_inputs,
                    model=custom_eval_config.model,
                    kb_id=(
                        getattr(
                            custom_eval_config.kb_id, "id", custom_eval_config.kb_id
                        )
                        if custom_eval_config.kb_id
                        else None
                    ),
                    runtime_config=custom_eval_config.config,
                    organization_id=org_id,
                    workspace_id=ws_id,
                    pinned_version=run_version,
                    agent_context_evidence=task_context_digest_enabled(),
                ),
                custom_eval_config=custom_eval_config,
            )
        run_warnings = _with_fit_warnings(run_warnings, result)

        if api_call_log_row is not None:
            config_dict = json.loads(api_call_log_row.config)
            config_dict.update(
                {
                    "input": result.data,
                    "output": _build_apicall_output(result, run_warnings),
                }
            )
            api_call_log_row.config = json.dumps(config_dict)
            api_call_log_row.status = APICallStatusChoices.SUCCESS.value
            api_call_log_row.save()

        # Dual-write: emit usage event for new billing system (cost-based)
        _emit_eval_billing(
            org_id=org_id,
            api_call_type=api_call_type,
            source_id=str(eval_template.id),
            target_type=EvalTargetType.SESSION.value,
            result=result,
            custom_eval_config=custom_eval_config,
            ws_id=ws_id,
            api_call_log_row=api_call_log_row,
            feedback_id=feedback_id,
            model=run_model,
            target_id=trace_session.id,
        )

        metadata = result.metadata
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except json.JSONDecodeError:
                metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}

        value = result.value
        response = {
            "data": result.data,
            "failure": result.failure,
            "reason": result.reason,
            "runtime": result.runtime,
            "model": result.model_used,
            "metrics": result.metrics,
            "metadata": result.metadata,
            "output": result.output_type,
            "start_time": result.start_time,
            "end_time": result.end_time,
            "duration": result.duration,
        }
        _output_metadata = {**metadata}
        _attach_warnings_to_metadata(response, _output_metadata, run_warnings)
        _attach_ran_on_model(_output_metadata, result)
        logger_kwargs = {
            "target_type": EvalTargetType.SESSION.value,
            "trace": None,
            "observation_span": None,
            # Write the session FK by its id column (db_constraint=False) — the
            # ``trace_session`` here is an UNSAVED CH-sourced vehicle with no PG
            # row, so the relation can't be assigned, but the soft id is exactly
            # what the column needs (same pattern as the already-CH-only
            # trace/observation_span FKs on this row).
            "trace_session_id": str(trace_session.id),
            "output_metadata": _output_metadata,
            "eval_explanation": result.reason,
            "results_explanation": response,
            "eval_task_id": eval_task_id,
            "custom_eval_config": custom_eval_config,
            "eval_type_id": eval_type_id,
        }
    except Exception as e:  # noqa: BLE001 - recorded as a failed eval, text kept out
        _report_eval_failure(e)
        sandbox_cause = code_sandbox_cause(e)
        error_message = (
            sandbox_cause["reason"] if sandbox_cause else _run_failure_text(e)
        )
        record_eval_call_error(api_call_log_row, e, error_message)
        logger_kwargs = {
            "target_type": EvalTargetType.SESSION.value,
            "trace": None,
            "observation_span": None,
            # See success branch: id-column FK write for the unsaved CH vehicle.
            "trace_session_id": str(trace_session.id),
            "output_metadata": {
                "error": error_message,
                **({"error_code": sandbox_cause["code"]} if sandbox_cause else {}),
                "custom_eval_config_name": custom_eval_config.name,
                "eval_template_name": eval_template.name,
                **_denial_metadata(e),
                **_engine_failure_metadata(e),
            },
            "eval_explanation": f"Error during evaluation: {error_message}",
            "results_explanation": {"reason": error_message},
            "output_str": "ERROR",
            "output_bool": None,
            "output_float": None,
            "output_str_list": [],
            "error": True,
            "error_message": f"Error during evaluation: {error_message}",
            "custom_eval_config": custom_eval_config,
            "eval_type_id": eval_type_id,
            "eval_task_id": eval_task_id,
        }
        value = "ERROR"

    if value != "ERROR":
        _dual_write_eval_value(
            value, _eval_config_output(custom_eval_config, run_template), logger_kwargs
        )

    _persist_eval_logger(logger_kwargs)


# ── Error helpers ──


def _create_error_eval_logger_for_trace(
    trace: Trace,
    anchor_span: ObservationSpan,
    custom_eval_config: CustomEvalConfig,
    eval_task_id,
    error_message: str,
    *,
    error: BaseException,
):
    """Persist a target_type='trace' EvalLogger row with error=True."""
    _persist_eval_logger(
        {
            "target_type": EvalTargetType.TRACE.value,
            "trace": trace,
            "observation_span": anchor_span,
            "trace_session": None,
            "output_metadata": {
                "error": error_message,
                **_denial_metadata(error),
                **_engine_failure_metadata(error),
            },
            "eval_explanation": f"Error during evaluation: {error_message}",
            "results_explanation": {"reason": error_message},
            "eval_task_id": eval_task_id,
            "custom_eval_config": custom_eval_config,
            "error": True,
            "error_message": f"Error during evaluation: {error_message}",
            "output_str": "ERROR",
        }
    )


def _create_error_eval_logger_for_session(
    trace_session: TraceSession,
    custom_eval_config: CustomEvalConfig,
    eval_task_id,
    error_message: str,
    *,
    error: BaseException,
):
    """Persist a target_type='session' EvalLogger row with error=True."""
    _persist_eval_logger(
        {
            "target_type": EvalTargetType.SESSION.value,
            "trace": None,
            "observation_span": None,
            # ``trace_session`` is the unsaved CH-sourced vehicle (no PG row) —
            # write the FK by its id column (db_constraint=False), never the
            # relation. See ``_execute_evaluation_for_session``.
            "trace_session_id": str(trace_session.id),
            "output_metadata": {
                "error": error_message,
                **_denial_metadata(error),
                **_engine_failure_metadata(error),
            },
            "eval_explanation": f"Error during evaluation: {error_message}",
            "results_explanation": {"reason": error_message},
            "eval_task_id": eval_task_id,
            "custom_eval_config": custom_eval_config,
            "error": True,
            "error_message": f"Error during evaluation: {error_message}",
            "output_str": "ERROR",
        }
    )


# ── Temporal activities ──


@temporal_activity(
    max_retries=3,
    retry_delay=60,
    time_limit=3600,
    queue="tasks_s",
)
def evaluate_trace_observe(
    trace_id=None,
    custom_eval_config_id=None,
    eval_task_id=None,
    feedback_id=None,
):
    """Per-trace evaluator dispatched by ``process_eval_task`` for row_type=traces.

    Mirrors ``evaluate_observation_span_observe`` but scoped to a Trace:
    look up the trace + eval config, idempotency-check on
    ``(trace_id, target_type='trace', eval_config, eval_task)``, soft-delete
    any prior attempts for the same triple, resolve mapping variables off
    the trace via ``_process_trace_mapping``, run the engine, write a
    target_type='trace' EvalLogger row anchored to the trace's root span.
    """
    if _redirect_retired_eval_task_activity(eval_task_id):
        return
    if not trace_id or not custom_eval_config_id:
        raise ValueError("trace_id and custom_eval_config_id are required parameters")

    try:
        custom_eval_config = CustomEvalConfig.objects.get(id=custom_eval_config_id)
        trace = Trace.objects.select_related(
            "project", "project__organization", "project__workspace"
        ).get(id=trace_id)
    except CustomEvalConfig.DoesNotExist:
        raise ValueError(
            f"CustomEvalConfig with id {custom_eval_config_id} does not exist."
        ) from None
    except Trace.DoesNotExist:
        raise ValueError(f"Trace with id {trace_id} does not exist.") from None

    # Idempotency: the dispatcher writes one row per (trace, eval_config, task).
    # ``eval_task_id`` already scopes the check to this task's row_type — every
    # row sharing this eval_task_id is target_type='trace' by construction
    # (the dispatcher dispatched this activity because EvalTask.row_type='traces').
    if EvalLogger.objects.filter(
        trace_id=trace_id,
        custom_eval_config_id=custom_eval_config_id,
        eval_task_id=eval_task_id,
    ).exists():
        logger.info(
            f"EvalLogger (target_type=trace) for trace_id {trace_id} and "
            f"custom_eval_config_id {custom_eval_config_id} already exists "
            f"for eval task {eval_task_id}."
        )
        return

    anchor_span = _find_anchor_span(trace)
    if anchor_span is None:
        # Trace has zero spans — can't write a trace EvalLogger row (the
        # check constraint forbids target_type='trace' with NULL span).
        # Record the failure on EvalTask.failed_spans and bail.
        if eval_task_id:
            try:
                with transaction.atomic():
                    eval_task = EvalTask.objects.select_for_update().get(
                        id=eval_task_id
                    )
                    failed = list(eval_task.failed_spans or [])
                    failed.append(
                        {
                            "trace_id": str(trace_id),
                            "custom_eval_config_id": str(custom_eval_config_id),
                            "error": (
                                f"Trace {trace_id} has zero spans — "
                                "cannot anchor a trace-level eval result."
                            ),
                        }
                    )
                    eval_task.failed_spans = failed
                    eval_task.save(update_fields=["failed_spans", "updated_at"])
            except Exception as save_err:
                _log_failure_class("trace_eval_zero_span_record_failed", save_err)
        return False

    try:
        run_params = _process_trace_mapping(
            custom_eval_config.mapping,
            trace,
            _mapping_template_for(custom_eval_config),
        )
        _execute_evaluation_for_trace(
            trace=trace,
            anchor_span=anchor_span,
            custom_eval_config=custom_eval_config,
            eval_task_id=eval_task_id,
            run_params=run_params,
            feedback_id=feedback_id,
        )
        return True
    except ValueError as e:
        # Expected validation failure; persisted as a failed eval below.
        logger.warning(
            "evaluate_trace_observe_input_error", error_type=type(e).__name__
        )
        reason = _run_failure_text(e)
        if eval_task_id:
            try:
                with transaction.atomic():
                    eval_task = EvalTask.objects.select_for_update().get(
                        id=eval_task_id
                    )
                    failed = list(eval_task.failed_spans or [])
                    failed.append(
                        {
                            "trace_id": str(trace_id),
                            "custom_eval_config_id": str(custom_eval_config_id),
                            "error": reason,
                        }
                    )
                    eval_task.failed_spans = failed
                    eval_task.save(update_fields=["failed_spans", "updated_at"])
            except EvalTask.DoesNotExist:
                # Expected race: the EvalTask was deleted before this async task
                # ran. Nothing to update; downgrade to warning.
                logger.warning(f"EvalTask with id {eval_task_id} does not exist.")
            except Exception as save_err:
                _log_failure_class("trace_eval_failed_spans_update_failed", save_err)
        _create_error_eval_logger_for_trace(
            trace, anchor_span, custom_eval_config, eval_task_id, reason, error=e
        )
        return False
    except Exception as e:
        _log_failure_class("evaluate_trace_observe_failed", e)
        return False


@temporal_activity(
    max_retries=3,
    retry_delay=60,
    time_limit=3600,
    queue="tasks_s",
)
def evaluate_trace_session_observe(
    session_id=None,
    custom_eval_config_id=None,
    eval_task_id=None,
    feedback_id=None,
):
    """Per-session evaluator dispatched by ``process_eval_task`` for row_type=sessions.

    Mirrors ``evaluate_trace_observe`` but scoped to a TraceSession.
    Writes a target_type='session' EvalLogger row with NULL span/trace
    and the session FK populated.
    """
    if _redirect_retired_eval_task_activity(eval_task_id):
        return
    if not session_id or not custom_eval_config_id:
        raise ValueError("session_id and custom_eval_config_id are required parameters")

    try:
        # select_related the project chain: the session vehicle below borrows
        # the eval CONFIG's project/org/workspace (the eval's own org-scope,
        # used for cost-deduction + workspace-context). The session's PG
        # project FK no longer exists post-flip, so the config's project — not
        # the session's — is the anchor for org-scope, and it's always present.
        custom_eval_config = CustomEvalConfig.objects.select_related(
            "project", "project__organization", "project__workspace"
        ).get(id=custom_eval_config_id)
    except CustomEvalConfig.DoesNotExist:
        raise ValueError(
            f"CustomEvalConfig with id {custom_eval_config_id} does not exist."
        ) from None

    # Resolve the eval TARGET's identity from CH (DESIGN §5 / Slice C), NOT the
    # PG ``TraceSession`` table: a net-new session (first seen post-flip) has no
    # PG row, and a straddler queried by its NEW deterministic id would 404 the
    # old ``.get``. ``resolve_session_fields`` is remap-aware (straddler old|new
    # id → ONE survivor) and returns {external_session_id, first_seen,
    # bookmarked, display_name}. Lazy import keeps the eval.py↔eval_tasks.py
    # cycle (see module-top NOTE) and the CH client warm-up off this module's
    # import path, mirroring the existing ``get_reader`` lazy imports.
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
        resolve_session_fields,
    )

    _fields = resolve_session_fields(
        [session_id], project_id=str(custom_eval_config.project_id)
    ).get(str(session_id))
    if not _fields:
        # Parity with the old ``.get`` raising DoesNotExist: no live curated
        # session names this id (unknown / tombstoned / wrong project's id that
        # never landed in this island).
        raise ValueError(f"TraceSession with id {session_id} does not exist.")

    # Build an UNSAVED TraceSession vehicle so the unchanged downstream
    # (``_process_session_mapping`` / ``_execute_evaluation_for_session`` /
    # composite / ``build_session_context``) keeps reading session fields by
    # attribute — but every field is now sourced from CH + the PG overlay, not a
    # PG ``trace_session`` row that may not exist:
    #   • name      ← display_name override else external_session_id (DESIGN
    #                 §5.2 COALESCE); feeds ``_SESSION_PUBLIC_FIELDS`` mapping.
    #   • bookmarked← PG overlay (``_SESSION_PUBLIC_FIELDS`` + build_session_ctx).
    #   • created_at← first_seen (DESIGN §5.2: the session's creation IS its
    #                 first observed activity; build_session_context reads it).
    #   • project   ← the eval CONFIG's project (org/workspace org-scope anchor).
    # The instance is NEVER saved; the EvalLogger FK is written by id column
    # (db_constraint=False) so no PG ``trace_session`` row is required.
    trace_session = TraceSession(
        id=session_id,
        name=_fields["display_name"] or _fields["external_session_id"],
        bookmarked=bool(_fields["bookmarked"]),
        created_at=_fields["first_seen"],
        project=custom_eval_config.project,
    )

    # Same idempotency rationale as the trace evaluator: eval_task_id alone
    # scopes the check to this task's row_type (target_type='session'), so a
    # redundant target_type filter would be a tautology.
    if EvalLogger.objects.filter(
        trace_session_id=session_id,
        custom_eval_config_id=custom_eval_config_id,
        eval_task_id=eval_task_id,
    ).exists():
        logger.info(
            f"EvalLogger (target_type=session) for session_id {session_id} "
            f"and custom_eval_config_id {custom_eval_config_id} already "
            f"exists for eval task {eval_task_id}."
        )
        return

    try:
        run_params = _process_session_mapping(
            custom_eval_config.mapping,
            trace_session,
            _mapping_template_for(custom_eval_config),
        )
        _execute_evaluation_for_session(
            trace_session=trace_session,
            custom_eval_config=custom_eval_config,
            eval_task_id=eval_task_id,
            run_params=run_params,
            feedback_id=feedback_id,
        )
        return True
    except ValueError as e:
        # Expected validation failure; persisted as a failed eval below.
        logger.warning(
            "evaluate_trace_session_observe_input_error",
            error_type=type(e).__name__,
        )
        reason = _run_failure_text(e)
        if eval_task_id:
            try:
                with transaction.atomic():
                    eval_task = EvalTask.objects.select_for_update().get(
                        id=eval_task_id
                    )
                    failed = list(eval_task.failed_spans or [])
                    failed.append(
                        {
                            "session_id": str(session_id),
                            "custom_eval_config_id": str(custom_eval_config_id),
                            "error": reason,
                        }
                    )
                    eval_task.failed_spans = failed
                    eval_task.save(update_fields=["failed_spans", "updated_at"])
            except EvalTask.DoesNotExist:
                # Expected race: the EvalTask was deleted before this async task
                # ran. Nothing to update; downgrade to warning.
                logger.warning(f"EvalTask with id {eval_task_id} does not exist.")
            except Exception as save_err:
                _log_failure_class("session_eval_failed_spans_update_failed", save_err)
        _create_error_eval_logger_for_session(
            trace_session, custom_eval_config, eval_task_id, reason, error=e
        )
        return False
    except Exception as e:
        _log_failure_class("evaluate_trace_session_observe_failed", e)
        return False
