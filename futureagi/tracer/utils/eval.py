import hashlib
import json
import traceback
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog
from django.db import transaction

from accounts.models.workspace import Workspace

# NOTE: trigger_error_localization_for_span is imported lazily inside the
# function that uses it (see line ~1358). Eager import here re-enters
# model_hub.tasks.__init__ which imports tracer.utils.eval_tasks, which imports
# back from this module — a cycle that surfaces under settings where the
# ClickHouse client warms up at startup. Keep it lazy.
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_evals.grounded.wrapper import AnswerSimilarity
from agentic_eval.core_evals.fi_utils.custom_code_pause import (
    refuse_paused_custom_code_template,
)
from agentic_eval.core_evals.fi_utils.code_sandbox_cause import code_sandbox_cause
from agentic_eval.core_evals.fi_utils.exceptions import CustomCodeEvalPausedError
from common.utils.data_injection import normalize as _di_normalize
from evaluations.usage_step import (
    UsageStep,
    activity_workflow_run,
    log_unreadable_step,
    step_event_id,
)
from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_input_validation import is_empty_value
from model_hub.utils.eval_mapping import require_mapping_paths
from sdk.utils.helpers import (
    _emit_jev_usage,
    _get_api_call_type,
    _get_billing_event_type,
)
from tfc.constants.api_calls import APICallStatusChoices
from tfc.ee_gates import jev_error_message
from tfc.middleware.workspace_context import restores_workspace_context
from tfc.routers import force_primary, primary_required
from tfc.temporal import temporal_activity
from tfc.utils.case import to_camel_case, to_snake_case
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
from tracer.services.eval_tasks.entries import (
    engine_entry_run,
    soft_delete_eval_results,
)
from tracer.utils.attribute_accessor import span_raw_log
from tracer.utils.helper import (
    FieldConfig,
    get_default_project_version_config,
    get_default_trace_config,
)
from tracer.utils.late_span import SKIP_REASON, is_late
from tracer.utils.media_offload import resolve_media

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


def _stamp_eval_version(source_config, eval_template, resolved_version=_UNSET):
    """Record which template version produced this usage log.

    Reuses the caller's resolved version when supplied so stamping and execution
    read the same version.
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
        # type as a field, and leave the message to the traceback.
        logger.warning(
            "voice_call_log_unavailable",
            span_id=str(getattr(span, "id", "")),
            error_type=type(e).__name__,
            exc_info=True,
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
    """A refusal of an input too large to grade is the input's size, not a
    bug: one coded warning, no printed stack. Anything else prints as before."""
    if input_too_large_refusal(error) is not None:
        logger.warning(
            "eval_input_too_large_not_sent", error_code=INPUT_TOO_LARGE_NOT_SENT
        )
        return
    traceback.print_exc()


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
            error=str(exc),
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
            error=str(exc),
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


def build_span_context(span, *, anchor_span_id: str | None = None) -> dict:
    """Build the ``span_context`` payload that AgentEvaluator receives.

    Identical shape across span / trace / session handlers so the agent
    sees a consistent dict regardless of which surface triggered the eval.
    ``cost`` is float-coerced because the ORM returns a Decimal — JSON
    serialization would otherwise fail.
    """
    return {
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


def build_trace_context(trace, *, anchor_span_id: str | None = None) -> dict:
    """Build the ``trace_context`` payload that AgentEvaluator receives.

    Includes span aggregates (count, error count, tokens, latency) AND an
    inline list of span identifiers so the agent can drill into spans via
    ``span_detail`` directly — no preliminary ``list_trace_spans`` call
    required. Span list capped at 200 to bound payload size; aggregates
    cover the full trace.

    ``anchor_span_id`` is set by the span handler to pin the originating
    span — null for trace-level evals. Aggregate query failures fall back
    to empty values rather than raising; the eval continues without the
    optional context fields.
    """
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

        trace_id = getattr(trace, "id", None)
        project_id = getattr(trace, "project_id", None)
        if trace_id is None or not project_id:
            _agg, _spans = {}, []
        else:
            with get_reader() as reader:
                _ch_spans = reader.list_by_trace(
                    str(trace_id), project_id=str(project_id)
                )
            _span_count = len(_ch_spans)
            _error_count = sum(1 for s in _ch_spans if s.status == "ERROR")
            repeated_ids = repeated_usage_summary_ids([vars(s) for s in _ch_spans])
            _total_tokens = sum(
                s.total_tokens or 0
                for s in _ch_spans
                if (getattr(s, "attrs_string", None) or {}).get("fi.usage.contribution")
                != "none"
                and (s.observation_type == "llm" or s.id not in repeated_ids)
            )
            _total_latency = sum((s.latency_ms or 0) for s in _ch_spans)
            _agg = {
                "span_count": _span_count,
                "error_count": _error_count,
                "total_tokens": _total_tokens,
                "total_latency_ms": _total_latency,
            }
            _spans = [
                {
                    "id": s.id,
                    "name": s.name,
                    "observation_type": s.observation_type,
                    "status": s.status,
                    "parent_span_id": s.parent_span_id or None,
                }
                for s in _ch_spans[:200]
            ]
    except Exception:
        _agg, _spans = {}, []

    _created_at = getattr(trace, "created_at", None)
    payload = {
        "id": str(getattr(trace, "id", "") or ""),
        "name": getattr(trace, "name", None),
        "created_at": _created_at.isoformat() if _created_at else None,
        "span_count": _agg.get("span_count") or 0,
        "error_count": _agg.get("error_count") or 0,
        "total_tokens": _agg.get("total_tokens") or 0,
        "total_latency_ms": _agg.get("total_latency_ms") or 0,
        "has_error": bool(_agg.get("error_count") or 0),
        "spans": [
            {
                "id": str(s["id"]),
                "name": s.get("name"),
                "observation_type": s.get("observation_type"),
                "status": s.get("status"),
                "parent_span_id": (
                    str(s["parent_span_id"]) if s.get("parent_span_id") else None
                ),
            }
            for s in _spans
        ],
    }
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


def _context_cost_coverage(subtotal: float, known: int, unknown: int) -> "CostCoverage":
    return {
        "status": "complete" if not unknown else "partial" if known else "unknown",
        "known_subtotal": subtotal,
        "known_fact_count": known,
        "unknown_fact_count": unknown,
    }


def build_session_context(session) -> dict | None:
    """Build the ``session_context`` payload that AgentEvaluator receives.

    Same shape the playground produces (model_hub/views/separate_evals.py),
    so the agent gets a consistent payload regardless of which surface
    triggered the eval. Returns None on lookup/aggregation failure rather
    than raising — the eval continues without the optional context.
    """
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
        if session_id is None or project_id is None:
            _ch_spans = []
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
                    ),
                    "spans": spans_by_trace.get(t_id_key, []),
                }
            )

        start = sess_agg["start_time"]
        end = sess_agg["end_time"]
        duration = (end - start).total_seconds() if start and end else None

        return {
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
                _total_cost, _known_cost_facts, _unknown_cost_facts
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
    except Exception as e:
        logger.warning(
            "build_session_context_failed",
            session_id=str(getattr(session, "id", None)),
            error=str(e),
        )
        return None


class EvalSkippedLateSpan(ValueError):
    """The selected span ended after the trial deadline and is not assessed."""

    def __init__(self):
        self.skipped_reason = SKIP_REASON
        super().__init__(SKIP_REASON)


def _raise_late_span_skip():
    """Discard a reused entry's result before the worker records a late skip."""
    from tracer.services.eval_tasks.entries import in_engine_write_mode

    if in_engine_write_mode():
        # The shared result writer fences on RUNNING + the current claim epoch,
        # preserves _task_selection, and cannot overwrite identity/lifecycle
        # columns. Do not advance the epoch: run_entry still owns terminalizing
        # this same claim. A reaper/reclaim between these writes fences both out.
        # Outside engine mode, mapping/preview must never create a result row;
        # inline callers persist their own fresh skip row from the exception.
        _persist_eval_logger(
            {
                "output_str": None,
                "output_bool": None,
                "output_float": None,
                "output_str_list": [],
                "output_metadata": None,
                "results_tags": [],
                "eval_tags": [],
                "results_explanation": {},
                "eval_explanation": None,
                "error": False,
                "error_message": None,
                "skipped_reason": SKIP_REASON,
            }
        )
    raise EvalSkippedLateSpan()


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


def _and_list(items: list[str]) -> str:
    """Join words the way a sentence does: "a", "a and b", "a, b and c"."""
    if len(items) < 2:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


class EvalSkippedEmptyTraceInput(ValueError):
    """The trace has no value for an input the evaluator needs, so it is skipped.

    Raised before the cost log and the evaluator call, so nothing is charged.
    The message stays the resolver's or validator's own text, so ``except
    ValueError`` handlers read what they read before; ``skipped_reason`` is the
    one sentence the task logs show, naming the trace field and the input.
    """

    def __init__(self, message: str, empty_inputs: list[tuple[str, str]]):
        fields = list(dict.fromkeys(field for _, field in empty_inputs))
        keys = [f"'{key}'" for key, _ in empty_inputs]
        self.skipped_reason = (
            f"This trace has {_and_list([f'no {field}' for field in fields])}, "
            f"which the evaluator needs as {_and_list(keys)}."
        )
        super().__init__(message)


def _empty_trace_inputs(eval_template, run_params, mapping) -> list[tuple[str, str]]:
    """``(input, trace field)`` for each declared input the trace left empty.

    Same scope as the shared validator: declared inputs that the mapping wires
    to a trace field. Empty when the failure is not about the trace's data, as
    when no declared input is wired at all.
    """
    from model_hub.utils.eval_input_validation import _declared_keys

    declared = _declared_keys(getattr(eval_template, "config", None) or {})
    mapping = mapping or {}
    return [
        (key, mapping[key])
        for key in sorted(run_params or {})
        if key in declared and mapping.get(key) and is_empty_value(run_params[key])
    ]


def _require_mapping_paths(mapping, target):
    """Guard the mapping before any walker touches it.

    The heavy-id scan reads the raw values first, so a per-value check inside
    the resolve loop never sees them.
    """
    require_mapping_paths(mapping, target)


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
        eval_template_id: The eval template ID for optional key handling

    Returns:
        dict: Parsed mapping with values from span attributes
    """
    from tracer.utils.attribute_accessor import get_span_attributes

    # Only the canonical carrier is authoritative, even for an empty mapping.
    if is_late(span):
        _raise_late_span_skip()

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
        given_eval_template = EvalTemplate.no_workspace_objects.get(id=eval_template_id)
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
            # what dataset/playground do when a column cell is empty.
            parsed_mapping[key] = ""
        else:
            # Expected: the user's eval references an attribute absent on this
            # span. Raw emitter before the ValueError that the outer
            # evaluate_*_observe handler catches and persists as failed. Warning.
            logger.warning(
                f"Required attribute '{attribute}' for key '{key}' not found for span {span.id}"
            )
            raise EvalSkippedMissingAttribute(attribute, key, span.id)

    return parsed_mapping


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
    if isinstance(value, bool):
        logger_kwargs["output_bool"] = value
        return
    if value in ("Passed", "Failed"):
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


def _paused_custom_code_refusal(eval_template):
    """The CustomCodeEvalPausedError for a custom code template the deployment
    pauses, or None when the template may run.

    Callers check it before logging the run's cost and raise it where run_eval
    is called, so a refused run is stored as a failed eval and is not charged.
    """
    try:
        refuse_paused_custom_code_template(eval_template)
    except CustomCodeEvalPausedError as refusal:
        return refusal
    return None


# The span the legacy span evaluation activity is evaluating and the activity's
# workflow run, while it runs. That span's usage events are keyed to them.
_legacy_span_run: ContextVar[tuple[str, str] | None] = ContextVar(
    "legacy_span_evaluation_run", default=None
)


@contextmanager
def _keyed_to_activity_run(observation_span_id):
    """Within this block, the usage events of the legacy span evaluation of
    ``observation_span_id`` are keyed to the span and the activity's workflow
    run: a retry of the activity is billed once, a new dispatch again. Outside
    an activity nothing is keyed."""
    run = activity_workflow_run()
    token = _legacy_span_run.set((str(observation_span_id), run) if run else None)
    try:
        yield
    finally:
        _legacy_span_run.reset(token)


def _legacy_span_step(
    target_type: str, target_id: str | None, custom_eval_config: CustomEvalConfig
) -> UsageStep | None:
    """The step the legacy span evaluation activity is running, for the span
    it evaluates: the span, the activity's workflow run, and the eval with its
    config hash. None for any other target or outside that activity."""
    legacy_run = _legacy_span_run.get()
    if (
        legacy_run is None
        or target_type != EvalTargetType.SPAN.value
        or target_id != legacy_run[0]
    ):
        return None
    from tracer.services.eval_tasks.config_hash import resolved_config_hash

    return {
        "evaluated": (target_type, target_id),
        "run": legacy_run[1],
        "evaluator": (
            getattr(custom_eval_config, "id", None),
            resolved_config_hash(custom_eval_config),
        ),
    }


def _engine_usage_step(
    target_type: str, target_id: str | None, custom_eval_config: CustomEvalConfig
) -> UsageStep | None:
    """The evaluation step the eval task engine is running, as its usage
    events are keyed: the span, trace or session, the task entry, and the eval
    with the config the entry runs under. Outside the engine, the step of the
    legacy span evaluation activity for the span it evaluates. None otherwise,
    or when the step cannot be read."""
    try:
        entry_run = engine_entry_run()
        if entry_run is None:
            return _legacy_span_step(target_type, target_id, custom_eval_config)
        entry_id, config_hash = entry_run
        return {
            "evaluated": (target_type, target_id),
            "run": entry_id,
            "evaluator": (getattr(custom_eval_config, "id", None), config_hash),
        }
    except Exception:
        log_unreadable_step()
        return None


def _run_eval_with_cost(
    run_eval, request, *, target_type, target_id, custom_eval_config
):
    """Account for an attempted execution before processing its result.

    Setup failures do not incur spend. After model dispatch, a failure without
    a result leaves an unknown amount; a returned failure verdict is priced.
    """
    from evaluations.charge_boundary import on_paid_call_failure
    from tracer.services.eval_tasks.costs import (
        billable_eval_cost, ledger_fallback_id, record_eval_cost,
    )

    # Derive the step identity once; billing reuses it (see _emit_eval_billing).
    step = _engine_usage_step(target_type, target_id, custom_eval_config)
    step_id = step_event_id(step)
    event_id = step_id or ledger_fallback_id(step) or str(uuid.uuid4())
    with on_paid_call_failure(lambda: record_eval_cost(None, billable_run_id=event_id)):
        result = run_eval(request)
    evaluator = getattr(result, "evaluator", None)
    # All AnswerSimilarity comparators run locally. This is a known zero
    # provider charge, unlike an omitted amount from a paid evaluator.
    if isinstance(evaluator, AnswerSimilarity) and getattr(result, "cost", None) is None:
        result.cost = {"total_cost": 0}
    record_eval_cost(
        billable_eval_cost(getattr(result, "cost", None), evaluator),
        billable_run_id=event_id,
    )
    return result, event_id, step_id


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
    target_id: str | None = None,
    billable_run_id: str | None = None,
    billable_step_id: str | None = None,
):
    """Emit a UsageEvent for the new billing pipeline after a successful eval.

    Centralizes the dual-write block used by span/trace/session eval paths.
    The execution boundary already recorded task cost. Reusing its identity
    makes this compatibility write idempotent before best-effort EE billing.

    An evaluation the eval task engine runs is keyed to the span, trace or
    session (``target_id``), the task entry and the eval with the config the
    entry runs under: an entry run again after a lost worker or a retry emits
    the events it emitted before and is billed once. A Delete & rerun is a new
    entry and an edited eval a new config, so both are billed. Outside the
    engine every evaluation is its own event.
    """
    from tracer.services.eval_tasks.costs import (
        billable_eval_cost, ledger_fallback_id, record_eval_cost,
    )

    if billable_run_id:
        # The execution boundary already derived the step identity.
        step_id = billable_step_id
        event_id = billable_run_id
    else:
        step = _engine_usage_step(target_type, target_id, custom_eval_config)
        step_id = step_event_id(step)
        event_id = step_id or ledger_fallback_id(step) or str(uuid.uuid4())
    billable_cost = billable_eval_cost(
        getattr(result, "cost", None), getattr(result, "evaluator", None)
    )
    record_eval_cost(billable_cost, billable_run_id=event_id)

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
        if _emit_jev_usage(
            getattr(result, "evaluator", None),
            org_id=org_id,
            run_id=step_id
            or (
                str(api_call_log_row.log_id) if api_call_log_row else str(uuid.uuid4())
            ),
        ):
            return
        billing_config = BillingConfig.get()
        # A missing provider price leaves the ledger total unknown, but the
        # completed run still earns its independently priced platform fee.
        _actual_cost = (
            billable_cost["total_cost"] if billable_cost is not None
            else billing_config.get_eval_per_run_fee()
        )
        _token_usage = result.token_usage or {}
        credits = billing_config.calculate_ai_credits(_actual_cost)

        emit(
            UsageEvent(
                event_id=event_id,
                org_id=org_id,
                event_type=_get_billing_event_type(
                    api_call_type,
                    getattr(result, "model_used", None),
                    getattr(custom_eval_config, "model", None),
                ),
                amount=credits,
                properties={
                    "source": "tracer" if not feedback_id else "feedback",
                    "source_id": source_id,
                    "model": custom_eval_config.model or "",
                    "workspace_id": ws_id or "",
                    "log_id": str(api_call_log_row.log_id) if api_call_log_row else "",
                    "raw_cost_usd": str(_actual_cost),
                    "target_type": target_type,
                    **token_usage_properties(_token_usage),
                },
            )
        )
    except Exception:
        pass  # Metering failure must not break eval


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
    from model_hub.utils.composite_execution import execute_composite_children_sync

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
        custom_eval_config = CustomEvalConfig.objects.using("default").get(
            id=custom_eval_config_id, deleted=False
        )
    except EvalTelemetryReadError:
        raise
    except (ObservationSpan.DoesNotExist, CustomEvalConfig.DoesNotExist) as e:
        raise ValueError(f"Span composite eval load failed: {e}") from e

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
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=child_links,
            # Offloaded media reaches the evaluators as bytes, never as a token.
            mapping=resolve_media(run_params or {}, observation_span.project_id),
            config=custom_eval_config.config or {},
            org=org,
            workspace=workspace,
            model=custom_eval_config.model,
            source="tracer_composite",
            usage_step=_engine_usage_step(
                EvalTargetType.SPAN.value,
                str(observation_span.id),
                custom_eval_config,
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
    except Exception as e:
        traceback.print_exc()
        logger_kwargs = {
            "trace": observation_span.trace,
            "observation_span": observation_span,
            "output_metadata": {
                "error": str(e),
                "composite_id": str(parent.id),
            },
            "eval_explanation": f"Composite eval failed: {e}",
            "results_explanation": {"reason": str(e)},
            "output_str": "ERROR",
            "error": True,
            "error_message": f"Composite eval failed: {e}",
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
    from model_hub.utils.composite_execution import execute_composite_children_sync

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
            error=str(_ctx_err),
        )

    try:
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=child_links,
            # Offloaded media reaches the evaluators as bytes, never as a token.
            mapping=resolve_media(run_params or {}, trace.project_id),
            config=custom_eval_config.config or {},
            org=org,
            workspace=workspace,
            model=custom_eval_config.model,
            trace_context={
                "trace_id": str(trace.id),
                "anchor_span_id": str(anchor_span.id),
            },
            source="tracer_composite",
            usage_step=_engine_usage_step(
                EvalTargetType.TRACE.value, str(trace.id), custom_eval_config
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
    except Exception as e:
        traceback.print_exc()
        logger_kwargs = {
            "target_type": EvalTargetType.TRACE.value,
            "trace": trace,
            "observation_span": anchor_span,
            "trace_session": None,
            "output_metadata": {
                "error": str(e),
                "composite_id": str(parent.id),
            },
            "eval_explanation": f"Composite eval failed: {e}",
            "results_explanation": {"reason": str(e)},
            "output_str": "ERROR",
            "error": True,
            "error_message": f"Composite eval failed: {e}",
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
    from model_hub.utils.composite_execution import execute_composite_children_sync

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
            error=str(_ctx_err),
        )

    try:
        outcome = execute_composite_children_sync(
            parent=parent,
            child_links=child_links,
            # Offloaded media reaches the evaluators as bytes, never as a token.
            mapping=resolve_media(run_params or {}, trace_session.project_id),
            config=custom_eval_config.config or {},
            org=org,
            workspace=workspace,
            model=custom_eval_config.model,
            session_context={"session_id": str(trace_session.id)},
            source="tracer_composite",
            usage_step=_engine_usage_step(
                EvalTargetType.SESSION.value,
                str(trace_session.id),
                custom_eval_config,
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
    except Exception as e:
        traceback.print_exc()
        logger_kwargs = {
            "target_type": EvalTargetType.SESSION.value,
            "trace": None,
            "observation_span": None,
            # Unsaved CH vehicle → id-column FK write (see success branch).
            "trace_session_id": str(trace_session.id),
            "output_metadata": {
                "error": str(e),
                "composite_id": str(parent.id),
            },
            "eval_explanation": f"Composite eval failed: {e}",
            "results_explanation": {"reason": str(e)},
            "output_str": "ERROR",
            "error": True,
            "error_message": f"Composite eval failed: {e}",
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
        custom_eval_config = CustomEvalConfig.objects.using("default").get(
            id=custom_eval_config_id, deleted=False
        )
    except EvalTelemetryReadError:
        raise
    except ObservationSpan.DoesNotExist:
        raise ValueError("Observation span not found")  # noqa: B904
    except CustomEvalConfig.DoesNotExist:
        raise ValueError("Custom eval config not found")  # noqa: B904
    except Exception:
        raise Exception("Error in _execute_evaluation")  # noqa: B904

    # Keep the typed skip outside the acquisition handler and before fanout.
    if is_late(observation_span):
        _raise_late_span_skip()

    eval_type_id = custom_eval_config.eval_template.config.get("eval_type_id")
    futureagi_eval = eval_type_id in FUTUREAGI_EVAL_TYPES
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

    paused_refusal = _paused_custom_code_refusal(eval_model)

    # Apply the shared empty-input rules so eval tasks behave the same as
    # the dataset / playground / SDK paths. The validator raises when all
    # mapped inputs are empty (for custom evals) and otherwise returns a
    # partial_input warning we attach to the EvalLogger output_metadata.
    from model_hub.utils.eval_input_validation import validate_eval_inputs

    partial_input_warning, run_params = validate_eval_inputs(
        eval_model, run_params, mapped_keys=(run_params or {}).keys()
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
        eval_model,
        eval_type_id,
        organization_id=org_id,
        workspace_id=gt_workspace_id,
    )

    run_warnings = _collect_run_warnings(
        partial_input_warning,
        gt_params,
        eval_model,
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

    api_call_type = _get_api_call_type(
        custom_eval_config.model,
        template=eval_model,
        runtime_config=custom_eval_config.config,
    )

    api_call_log_row = None
    if paused_refusal is None and log_and_deduct_cost_for_api_request is not None:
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

    # --- Build context for data_injection support ---
    # Offloaded media reaches the engine as bytes (a data URI), never as a
    # token; the cost log above keeps the short token mappings.
    _eval_inputs = resolve_media(dict(gt_params), observation_span.project_id)
    _di = _di_normalize(
        (custom_eval_config.config or {})
        .get("run_config", {})
        .get("data_injection", {})
    )
    if _di["span_context"]:
        _eval_inputs["span_context"] = build_span_context(observation_span)
    if _di["trace_context"]:
        # Span-handler trace_context stays minimal — the agent already has
        # span_context for the originating span; trace-level aggregates are
        # only built when the eval is at trace/session level.
        _eval_inputs["trace_context"] = {
            "id": str(observation_span.trace_id),
            "span_id": str(observation_span.id),
        }
    if _di["session_context"]:
        # Trace.session is nullable (orphan traces aren't bound to a
        # session) — when missing, skip the kwarg entirely so the agent
        # sees no session_context at all rather than partial / null data.
        _session = getattr(getattr(observation_span, "trace", None), "session", None)
        _session_ctx = build_session_context(_session) if _session else None
        if _session_ctx is not None:
            _eval_inputs["session_context"] = _session_ctx

    # --- Run eval via unified engine ---
    try:
        if paused_refusal is not None:
            raise paused_refusal
        result, billable_run_id, billable_step_id = _run_eval_with_cost(
            run_eval,
            EvalRequest(
                eval_template=eval_model,
                inputs=_eval_inputs,
                model=custom_eval_config.model,
                kb_id=(
                    getattr(custom_eval_config.kb_id, "id", custom_eval_config.kb_id)
                    if custom_eval_config.kb_id
                    else None
                ),
                runtime_config=custom_eval_config.config,
                organization_id=org_id,
                workspace_id=ws_id,
            ),
            target_type=EvalTargetType.SPAN.value,
            target_id=str(observation_span.id),
            custom_eval_config=custom_eval_config,
        )

        # Settle billing right after the ledger write, before the log
        # write, so a failing log save cannot skip the usage event.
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
            target_id=str(observation_span.id),
            billable_run_id=billable_run_id,
            billable_step_id=billable_step_id,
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

    except Exception as e:
        traceback.print_exc()
        # The code sandbox could not run the eval: keep its own sentence and
        # code, whatever error carried it here.
        sandbox_cause = code_sandbox_cause(e)
        error_message = (
            sandbox_cause["reason"]
            if sandbox_cause
            else jev_error_message(e) or str(e)
        )
        try:
            if api_call_log_row is not None:
                api_call_log_row.status = APICallStatusChoices.ERROR.value
                current_config = json.loads(api_call_log_row.config)
                current_config.update(
                    {"output": {"output": None, "reason": error_message}}
                )
                api_call_log_row.config = json.dumps(current_config)
                api_call_log_row.save()
        except Exception:
            pass
        logger_kwargs = {
            "trace": observation_span.trace,
            "observation_span": observation_span,
            "output_metadata": {
                "error": error_message,
                **({"error_code": sandbox_cause["code"]} if sandbox_cause else {}),
                "custom_eval_config_name": custom_eval_config.name,
                "eval_template_name": eval_model.name,
            },
            "eval_explanation": f"Error during evaluation: {error_message}",
            "results_explanation": {"reason": error_message},
            "output_str": "ERROR",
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
            value, _eval_config_output(custom_eval_config, eval_model), logger_kwargs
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

                choices = eval_model.choices if eval_model.choices else None
                eval_template_config = eval_model.config or {}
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

        if eval_log is not None and error_localizer_enabled(custom_eval_config):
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
                    # The localizer sees the media the eval saw, not tokens.
                    mapping=resolve_media(raw_mapping, observation_span.project_id),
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
    skipped_reason = getattr(error, "skipped_reason", None)
    message = str(error)
    _persist_eval_logger(
        {
            "trace": observation_span.trace,
            "observation_span": observation_span,
            "output_metadata": None if skipped_reason else {"error": message},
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


def _span_usage_refusal(custom_eval_config, observation_span):
    """The sentence a span evaluation outside an evaluation task is refused
    with, or None when it may run.

    The check ``run_entry`` makes before a task entry's evaluation, for the
    organization of the span's project, which ``_execute_evaluation`` logs
    the cost to and charges, under the call type it charges. Callers make it
    before they retire the span's earlier result, so a refused organization
    keeps that result and gets no evaluator call, no cost log and no usage
    event. Without the billing module nothing is checked.
    """
    # Runtime import: run_entry imports the ClickHouse eval loader when it
    # loads, which this module imports only inside functions.
    from tracer.services.eval_tasks.run_entry import _usage_refusal

    refusal = _usage_refusal(custom_eval_config, observation_span.project)
    if refusal is not None:
        logger.warning(
            "span_evaluation_refused_by_usage_check",
            observation_span_id=str(observation_span.id),
            custom_eval_config_id=str(custom_eval_config.id),
            reason=refusal,
        )
    return refusal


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
        custom_eval_config = CustomEvalConfig.objects.get(id=custom_eval_config_id)
        from tracer.services.clickhouse.v2.eval_loader import get_observation_span

        observation_span = get_observation_span(
            observation_span_id,
            project_id=_legacy_eval_span_project_id(project_id, custom_eval_config),
        )
    except CustomEvalConfig.DoesNotExist:
        raise ValueError(
            f"CustomEvalConfig with id {custom_eval_config_id} does not exist."
        ) from None
    except ObservationSpan.DoesNotExist:
        raise ValueError(
            f"ObservationSpan with id {observation_span_id} does not exist."
        ) from None

    # Check usage before the earlier results are retired. A refusal is
    # recorded the way an evaluation error is recorded below, unless the span
    # still shows a result for this evaluation: that result stays as it is
    # and nothing is written beside it.
    refusal = _span_usage_refusal(custom_eval_config, observation_span)
    if refusal is not None:
        if not EvalLogger.objects.filter(
            observation_span=observation_span, custom_eval_config=custom_eval_config
        ).exists():
            _create_error_eval_logger(
                observation_span, custom_eval_config, None, refusal
            )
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
            custom_eval_config.eval_template.id,
        )

        with _keyed_to_activity_run(observation_span.id):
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
        # Preserve structured skips as non-error outcomes; ordinary validation
        # failures remain errors. WARNING keeps both out of the Sentry issue stream.
        logger.warning(f"Error during evaluation in evaluate_observation_span: {e}")
        _create_error_eval_logger(observation_span, custom_eval_config, None, e)
        return False

    except Exception as e:
        # Keep unexpected failures visible, just like validation failures.
        # Recording the result does not schedule an automatic retry.
        logger.exception(
            f"Exception during evaluation in evaluate_observation_span: {e}"
        )
        _create_error_eval_logger(observation_span, custom_eval_config, None, str(e))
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
    logger_kwargs.pop("value", None)
    logger_kwargs.pop("log_id", None)
    logger_kwargs.setdefault("trace", observation_span.trace)
    logger_kwargs.setdefault("observation_span", observation_span)
    logger_kwargs.setdefault("custom_eval_config", custom_eval_config)
    logger_kwargs.setdefault("eval_task_id", eval_task_id)
    try:
        _persist_eval_logger(logger_kwargs)
    except Exception as e:
        logger.error(f"Failed to write composite eval logger: {e}")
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
        custom_eval_config = CustomEvalConfig.objects.get(id=custom_eval_config_id)
        from tracer.services.clickhouse.v2.eval_loader import get_observation_span

        observation_span = get_observation_span(
            observation_span_id,
            project_id=_legacy_eval_span_project_id(project_id, custom_eval_config),
        )
    except CustomEvalConfig.DoesNotExist:
        raise ValueError(
            f"CustomEvalConfig with id {custom_eval_config_id} does not exist."
        ) from None
    except ObservationSpan.DoesNotExist:
        raise ValueError(
            f"ObservationSpan with id {observation_span_id} does not exist."
        ) from None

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

    # Check usage before the earlier results are retired. A span that still
    # shows a result has returned above, so a refusal is recorded the way an
    # evaluation error is recorded below.
    refusal = _span_usage_refusal(custom_eval_config, observation_span)
    if refusal is not None:
        _create_error_eval_logger(
            observation_span, custom_eval_config, eval_task_id, refusal
        )
        return False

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
            custom_eval_config.eval_template.id,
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
            f"Error during evaluation in evaluate_observation_span_observe: {e}"
        )
        _create_error_eval_logger(observation_span, custom_eval_config, eval_task_id, e)

        return False
    except Exception as e:
        # Same gap as evaluate_observation_span (#2334): the sibling
        # ValueError branch above records a failed-eval row, this one didn't.
        logger.exception(
            f"Exception during evaluation in evaluate_observation_span_observe: {e}"
        )
        _create_error_eval_logger(observation_span, custom_eval_config, eval_task_id, e)
        return False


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

        if isinstance(eval_tags, str):
            try:
                eval_tags = json.loads(eval_tags)
            except json.JSONDecodeError:
                eval_tags = {}
                logger.warning(
                    "eval_tags JSON decode failed, defaulting to empty dict."
                )

        for eval_tag in eval_tags:
            type = eval_tag.get("type")

            custom_eval_config_id = eval_tag.get("custom_eval_config_id")

            if (
                type == "OBSERVATION_SPAN_TYPE"
                and eval_tag.get("value").lower() == observation_span.observation_type
            ):
                try:
                    evaluate_observation_span(
                        observation_span.id,
                        custom_eval_config_id,
                        project_id=observation_span.project_id,
                    )
                except Exception as e:
                    custom_eval_config = CustomEvalConfig.objects.get(
                        id=custom_eval_config_id
                    )
                    EvalLogger.objects.create(
                        trace=observation_span.trace,
                        observation_span=observation_span,
                        output_metadata={
                            "error": str(e),
                            "observation_type": observation_span.observation_type,
                        },
                        eval_explanation=f"Error during evaluation: {str(e)}",
                        results_explanation={"reason": str(e)},
                        output_str="ERROR",
                        error=True,
                        error_message=f"Error during evaluation: {str(e)}",
                        custom_eval_config=custom_eval_config,
                    )

        # TODO(tech-debt): Setting eval_status on the span is lossy — it collapses
        # N eval results into one flag. Should be derived from EvalLogger rows instead.
        observation_span.eval_status = StatusType.COMPLETED.value
        observation_span.save()
    except Exception as e:
        traceback.print_exc()
        logger.error(f"Error during evaluation in eval_observation_span_runner: {e}")
        if observation_span is None:
            # The span did not load, so there is nothing to mark failed. Raise
            # the load error so the activity retries it.
            raise
        observation_span.eval_status = StatusType.FAILED.value
        observation_span.save()


def eval_result_state(eval_log):
    """Classify lifecycle before inspecting any retained quality output."""
    status = str(getattr(eval_log, "status", "") or "").strip().lower()
    if (
        getattr(eval_log, "error", False)
        or str(getattr(eval_log, "output_str", "") or "").strip().lower() == "error"
        or status
        in {"errored", "error", "failed", "rate_limited", "insufficient_credits"}
    ):
        return "error"
    if getattr(eval_log, "skipped_reason", None) or status == "skipped":
        return "skipped"
    if status in {"pending", "running"}:
        return status
    return "completed" if status == "completed" else "unknown"


def eval_quality_value(eval_log, output_type=None):
    """Return a valid completed result, preserving zero/False; otherwise None.

    Numeric scores use the existing 0..100 scale. Arbitrary text is not a
    score; only the historic Passed/Failed spellings are numeric results.
    An empty choices list is the model default, not evidence of a result.
    """
    from math import isfinite
    from numbers import Real

    if eval_result_state(eval_log) != "completed":
        return None
    boolean = getattr(eval_log, "output_bool", None)
    number = getattr(eval_log, "output_float", None)
    choices = getattr(eval_log, "output_str_list", None)
    if output_type in (None, "bool") and isinstance(boolean, bool):
        return 100 if boolean else 0
    if (
        output_type in (None, "float")
        and isinstance(number, Real)
        and not isinstance(number, bool)
        and isfinite(number)
    ):
        return min(max(number * 100, 0), 100) if output_type is None else number * 100
    if (
        output_type in (None, "str_list")
        and isinstance(choices, list)
        and choices
        and all(isinstance(choice, str) for choice in choices)
    ):
        return choices
    if output_type is None:
        text = str(getattr(eval_log, "output_str", "") or "").strip().lower()
        if text in {"passed", "failed"}:
            return 100 if text == "passed" else 0
    return None


def eval_quality_counts(evals, output_type=None):
    """Execution errors / terminal attempts, independent of quality failures.

    unscored_count includes every attempt without a valid quality result.
    completed_count includes completed non-numeric results; pending, running,
    skipped and unknown states are excluded from the execution error rate.
    """
    counts = {
        "count": len(evals),
        "scored_count": 0,
        "unscored_count": 0,
        "completed_count": 0,
        "error_count": 0,
        "pending_count": 0,
        "running_count": 0,
        "skipped_count": 0,
        "failed_count": 0,
    }
    for log in evals:
        state = eval_result_state(log)
        if state != "unknown":
            counts[state + "_count"] += 1
        value = eval_quality_value(log, output_type)
        if value is not None:
            counts["scored_count"] += 1
            if not isinstance(value, list) and value < 30:
                counts["failed_count"] += 1
        else:
            counts["unscored_count"] += 1
    terminal = counts["error_count"] + counts["completed_count"]
    counts["error_rate"] = (
        round(counts["error_count"] * 100 / terminal, 2) if terminal else None
    )
    return counts


def score_evals(evals: list):
    """Quality-only average (or choices); no valid results is unscored/null."""
    evals = list(evals)
    scores, choices, grouped = [], [], {}
    for log in evals:
        config = log.custom_eval_config
        key = str(config.id) if config else None
        grouped.setdefault(key, []).append(log)
        value = eval_quality_value(log)
        if isinstance(value, list):
            choices.extend(choice for choice in value if choice not in choices)
        elif value is not None:
            scores.append(value)

    response = {}
    for key, logs in grouped.items():
        config = logs[0].custom_eval_config
        current = {
            **eval_quality_counts(logs),
            "passed_count": 0,
            "failed_count": 0,
            "failed_traces_count": 0,
            "failed_traces_ids": [],
            "name": "Low " + (config.name if config else "Unknown"),
        }
        for log in logs:
            value = eval_quality_value(log)
            if value is None or isinstance(value, list):
                continue
            if value >= 30:
                current["passed_count"] += 1
            else:
                current["failed_count"] += 1
                trace_id = getattr(getattr(log, "trace", None), "id", None)
                if (
                    trace_id is not None
                    and trace_id not in current["failed_traces_ids"]
                ):
                    current["failed_traces_ids"].append(trace_id)
        current["failed_traces_count"] = len(current["failed_traces_ids"])
        response[key] = current
    return {
        "avg_score": round(sum(scores) / len(scores), 2) if scores else choices or None,
        "eval_response_data": response,
        **eval_quality_counts(evals),
    }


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
    """Percentage within valid completed choice results, or None if unscored."""
    choices = [eval_quality_value(log, "str_list") for log in evals]
    choices = [choice for choice in choices if choice is not None]
    return (
        round(sum(value in choice for choice in choices) * 100 / len(choices), 2)
        if choices
        else None
    )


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
SESSION_COMPLETE_CONVERSATION_FIELD = "conversation_complete"
SESSION_CONVERSATION_REVISION_KEY = "_session_conversation_revision"
_TRANSCRIPT_MAX_CHARS = 60000
_TRANSCRIPT_TURN_CHARS = 4000


def _transcript_text(value, *, role: str = "user") -> str:
    """Extract the requested side of a conversation, not the opposite speaker."""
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
        roles = ("assistant", "ai") if role == "assistant" else ("user", "human")
        for message in reversed(candidate):
            if isinstance(message, dict) and message.get("role") in roles:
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


def _span_text(value, *, role: str = "user") -> str:
    text = _transcript_text(value, role=role)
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
        text = _span_text(
            getattr(span, attr, None), role="assistant" if attr == "output" else "user"
        )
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


def render_session_complete_conversation(traces) -> str:
    """All ordered trace inputs/outputs, with no clipping or message extraction.

    Preserve nested message roles, tool payloads and whitespace verbatim instead
    of choosing only the last user/assistant message. A provider may refuse an
    oversized input; never silently turn that into a score for fewer turns.
    """
    return json.dumps(
        [
            {
                "trace_id": str(trace.id),
                "input": getattr(trace, "input", None),
                "output": getattr(trace, "output", None),
            }
            for trace in traces
        ],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_public_fields,
    )


def session_mapping_uses_conversation_revision(mapping) -> bool:
    """Only trace-input/output transcripts are covered by this source hash.

    Span trees, indexed paths and session metadata can change without changing
    the conversation payload. Mixed mappings must retain the legacy row-change
    retry and usage identity rather than treating this hash as source proof.
    """
    return (
        isinstance(mapping, dict)
        and bool(mapping)
        and all(
            path in (SESSION_COMPLETE_CONVERSATION_FIELD, SESSION_TRANSCRIPT_FIELD)
            for path in mapping.values()
        )
    )


def session_conversation_revision(trace_session) -> str:
    """Content identity of the CH snapshot, independent of evaluator results.

    The session mapping memo, when active, pins this to exactly the trace list
    used for mapping, even when another turn arrives during the model call.
    """
    payload = render_session_complete_conversation(_session_traces_ch(trace_session))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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
        f"Assistant: {clip(_transcript_text(getattr(t, 'output', None), role='assistant'))}"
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
    from tracer.utils.attribute_accessor import get_span_attributes

    span_attrs = get_span_attributes(span)
    gate = _span_attributes_gate.get()
    if gate is None:
        return span_attrs
    served: dict = gate(
        span_attrs,
        getattr(span, "metadata", None),
        trace_id=getattr(span, "trace_id", None),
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
    # Reject the already-selected child without changing collection order or
    # consulting deprecated attribute fallbacks for the deadline marker.
    if is_late(span):
        _raise_late_span_skip()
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
    _prime_span_attributes_gate(spans)
    if memo is not None:
        memo[memo_key] = spans
    return spans


def _prime_span_attributes_gate(spans) -> None:
    """Hand a trace's spans to the read path's gate before any is read.

    Only where a read path set ``_span_attributes_gate`` with a ``prime``
    hook (``span_recordings_withheld``), so it asks once for the trace's
    spans rather than once per span, their metadata columns and trace ids
    included. Eval tasks set no gate and read nothing more here.
    """
    gate = _span_attributes_gate.get()
    prime = getattr(gate, "prime", None)
    if prime is None:
        return
    from tracer.utils.attribute_accessor import get_span_attributes

    spans = list(spans)
    prime(
        [get_span_attributes(span) for span in spans],
        [getattr(span, "metadata", None) for span in spans],
        [getattr(span, "trace_id", None) for span in spans],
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
_session_traces_memo: ContextVar[dict | None] = ContextVar(
    "eval_session_traces_memo", default=None
)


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
                except Trace.DoesNotExist as exc:
                    # Membership arrived before the trace payload. Retry the
                    # read rather than scoring an incomplete conversation.
                    raise EvalTelemetryReadError(
                        "A session turn has not finished arriving in ClickHouse."
                    ) from exc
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
    if field == SESSION_COMPLETE_CONVERSATION_FIELD:
        return render_session_complete_conversation(traces)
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
    if (
        head
        in (
            SESSION_TRANSCRIPT_FIELD,
            SESSION_FULL_TRANSCRIPT_FIELD,
            SESSION_COMPLETE_CONVERSATION_FIELD,
        )
        and not rest
    ):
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

            root_start = (
                # Earliest-root-span ordering stays a PG correlated Subquery; the
                # trace SET is CH-derived above, the ORDERING remains PG.
                ObservationSpan.objects.filter(
                    trace_id=OuterRef("id"), parent_span_id__isnull=True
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
    into ``spans.<n>.<field>``. A required key whose field the trace lacks
    raises ``EvalSkippedEmptyTraceInput`` (a ``ValueError``): the eval-task
    runner records the trace as skipped, and ``evaluate_trace_observe`` still
    writes its error EvalLogger row and continues.
    """
    if not mapping:
        return {}
    _require_mapping_paths(mapping, f"trace {trace.id}")

    parsed: dict = {}
    is_user_custom_eval = False

    try:
        given_eval_template = EvalTemplate.no_workspace_objects.get(id=eval_template_id)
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
                parsed[key] = ""
                continue
            # Expected: the user's eval references an attribute absent on this
            # trace. Warning, then the skip that the eval-task runner records as
            # skipped. A key mapped to nothing is a configuration error and
            # stays a plain ValueError.
            message = (
                f"Required attribute '{attribute}' for key '{key}' not found "
                f"on trace {trace.id}"
            )
            logger.warning(message)
            if attribute:
                raise EvalSkippedEmptyTraceInput(message, [(key, attribute)])
            raise ValueError(message)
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
    mapping: dict | None,
    trace_session,
    template_id,
    *,
    source_metadata: dict | None = None,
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
            # Check the saved paths before optional-key resolution mutates them,
            # so billing and the reconciler use the same coverage decision.
            revision_covered = session_mapping_uses_conversation_revision(mapping)
            params = _process_session_mapping(mapping, trace_session, template_id)
            if source_metadata is not None:
                if revision_covered:
                    source_metadata[SESSION_CONVERSATION_REVISION_KEY] = (
                        session_conversation_revision(trace_session)
                    )
                else:
                    # Drop revisions written before this guard (or before a
                    # mapping edit), including from the nested billing context.
                    source_metadata.pop(SESSION_CONVERSATION_REVISION_KEY, None)
            return params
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
        given_eval_template = EvalTemplate.no_workspace_objects.get(id=eval_template_id)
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
                parsed[key] = ""
                continue
            # Expected: the user's eval references an attribute absent on this
            # session. Raw emitter before the ValueError that the outer
            # evaluate_trace_session_observe handler catches and persists as failed. Warning.
            logger.warning(
                f"Required attribute '{attribute}' for key '{key}' not found "
                f"on session {trace_session.id}"
            )
            raise ValueError(
                f"Required attribute '{attribute}' for key '{key}' not found "
                f"on session {trace_session.id}"
            )
        parsed[key] = _mapped_json(value)

    return parsed


# ── Eval execution: trace ──


@restores_workspace_context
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
    paused_refusal = _paused_custom_code_refusal(eval_template)
    eval_type_id = eval_template.config.get("eval_type_id")
    futureagi_eval = eval_type_id in FUTUREAGI_EVAL_TYPES

    # Apply the shared empty-input rules — see _execute_evaluation for
    # the rationale. Same partial_input warning gets attached to the
    # EvalLogger output_metadata so the trace-target row gets the badge.
    from model_hub.utils.eval_input_validation import validate_eval_inputs

    try:
        partial_input_warning, run_params = validate_eval_inputs(
            eval_template, run_params, mapped_keys=(run_params or {}).keys()
        )
    except ValueError as exc:
        # The trace has no value for an input the evaluator needs: a skip,
        # raised before the cost log and the evaluator call below.
        empty_inputs = _empty_trace_inputs(
            eval_template, run_params, custom_eval_config.mapping
        )
        if not empty_inputs:
            raise
        raise EvalSkippedEmptyTraceInput(str(exc), empty_inputs) from exc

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
        eval_template,
        eval_type_id,
        organization_id=org_id,
        workspace_id=ws_id,
    )

    run_warnings = _collect_run_warnings(
        partial_input_warning,
        gt_params,
        eval_template,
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

    api_call_type = _get_api_call_type(
        custom_eval_config.model,
        template=eval_template,
        runtime_config=custom_eval_config.config,
    )
    api_call_log_row = None
    if paused_refusal is None and log_and_deduct_cost_for_api_request is not None:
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

    # --- Build context for data_injection support (trace-scoped) ---
    # Mirrors the span-level _execute_evaluation block. At trace level, the
    # entity being evaluated is the Trace itself (anchored on a span):
    #   trace_context   → trace identity + name. Agents drill into spans
    #                     via the explore_trace tool using these IDs.
    #   session_context → walk trace.session (nullable for orphan traces);
    #                     build full session aggregate when present.
    #   span_context    → the anchor_span data, same shape as the span-level
    #                     handler. Useful when the eval is conceptually
    #                     trace-scoped but the anchor span has rich detail.
    # Offloaded media reaches the engine as bytes (a data URI), never as a
    # token; the cost log above keeps the short token mappings.
    _eval_inputs = resolve_media(dict(gt_params), trace.project_id)
    _di = _di_normalize(
        (custom_eval_config.config or {})
        .get("run_config", {})
        .get("data_injection", {})
    )
    if _di["trace_context"]:
        _eval_inputs["trace_context"] = build_trace_context(trace)
    if _di["session_context"]:
        _session = getattr(trace, "session", None)
        _session_ctx = build_session_context(_session) if _session else None
        if _session_ctx is not None:
            _eval_inputs["session_context"] = _session_ctx
    if _di["span_context"]:
        _eval_inputs["span_context"] = build_span_context(anchor_span)

    try:
        if paused_refusal is not None:
            raise paused_refusal
        result, billable_run_id, billable_step_id = _run_eval_with_cost(
            run_eval,
            EvalRequest(
                eval_template=eval_template,
                inputs=_eval_inputs,
                model=custom_eval_config.model,
                kb_id=(
                    getattr(custom_eval_config.kb_id, "id", custom_eval_config.kb_id)
                    if custom_eval_config.kb_id
                    else None
                ),
                runtime_config=custom_eval_config.config,
                organization_id=org_id,
                workspace_id=ws_id,
                # Feedback must not inherit the provider's default workspace.
                feedback_workspace_id=(
                    str(trace.project.workspace_id)
                    if trace.project.workspace_id is not None
                    else None
                ),
            ),
            target_type=EvalTargetType.TRACE.value,
            target_id=str(trace.id),
            custom_eval_config=custom_eval_config,
        )

        # Settle billing right after the ledger write, before the log
        # write, so a failing log save cannot skip the usage event.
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
            target_id=str(trace.id),
            billable_run_id=billable_run_id,
            billable_step_id=billable_step_id,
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
    except Exception as e:
        traceback.print_exc()
        # The code sandbox could not run the eval: keep its own sentence and
        # code, whatever error carried it here.
        sandbox_cause = code_sandbox_cause(e)
        error_message = (
            sandbox_cause["reason"]
            if sandbox_cause
            else jev_error_message(e) or str(e)
        )
        try:
            if api_call_log_row is not None:
                api_call_log_row.status = APICallStatusChoices.ERROR.value
                current_config = json.loads(api_call_log_row.config)
                current_config.update(
                    {"output": {"output": None, "reason": error_message}}
                )
                api_call_log_row.config = json.dumps(current_config)
                api_call_log_row.save()
        except Exception:
            pass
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
            },
            "eval_explanation": f"Error during evaluation: {error_message}",
            "results_explanation": {"reason": error_message},
            "output_str": "ERROR",
            "error": True,
            "error_message": f"Error during evaluation: {error_message}",
            "custom_eval_config": custom_eval_config,
            "eval_type_id": eval_type_id,
            "eval_task_id": eval_task_id,
        }
        value = "ERROR"

    if value != "ERROR":
        _dual_write_eval_value(
            value, _eval_config_output(custom_eval_config, eval_template), logger_kwargs
        )

    _persist_eval_logger(logger_kwargs)


@restores_workspace_context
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
    paused_refusal = _paused_custom_code_refusal(eval_template)
    eval_type_id = eval_template.config.get("eval_type_id")
    futureagi_eval = eval_type_id in FUTUREAGI_EVAL_TYPES

    # Shared empty-input rules — see _execute_evaluation for rationale.
    from model_hub.utils.eval_input_validation import validate_eval_inputs

    partial_input_warning, run_params = validate_eval_inputs(
        eval_template, run_params, mapped_keys=(run_params or {}).keys()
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
        eval_template,
        eval_type_id,
        organization_id=org_id,
        workspace_id=ws_id,
    )

    run_warnings = _collect_run_warnings(
        partial_input_warning,
        gt_params,
        eval_template,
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

    api_call_type = _get_api_call_type(
        custom_eval_config.model,
        template=eval_template,
        runtime_config=custom_eval_config.config,
    )
    api_call_log_row = None
    if paused_refusal is None and log_and_deduct_cost_for_api_request is not None:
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

    # --- Build context for data_injection support (session-scoped) ---
    # Mirrors the span-level _execute_evaluation block. At session level, the
    # entity being evaluated is the TraceSession, so:
    #   session_context → full session aggregate (traces, span/error counts,
    #                     tokens, cost, time range — via build_session_context)
    #   trace_context   → not applicable at session-level (no single focal
    #                     trace; the session has many). We omit to avoid
    #                     committing to an ambiguous "first trace" semantic.
    #                     Agents can drill into individual traces via the
    #                     session_context.traces[] summaries + explore_trace.
    #   span_context    → not applicable at session-level.
    # Offloaded media reaches the engine as bytes (a data URI), never as a
    # token; the cost log above keeps the short token mappings.
    _eval_inputs = resolve_media(dict(gt_params), trace_session.project_id)
    _di = _di_normalize(
        (custom_eval_config.config or {})
        .get("run_config", {})
        .get("data_injection", {})
    )
    if _di["session_context"]:
        _session_ctx = build_session_context(trace_session)
        if _session_ctx is not None:
            _eval_inputs["session_context"] = _session_ctx

    try:
        if paused_refusal is not None:
            raise paused_refusal
        result, billable_run_id, billable_step_id = _run_eval_with_cost(
            run_eval,
            EvalRequest(
                eval_template=eval_template,
                inputs=_eval_inputs,
                model=custom_eval_config.model,
                kb_id=(
                    getattr(custom_eval_config.kb_id, "id", custom_eval_config.kb_id)
                    if custom_eval_config.kb_id
                    else None
                ),
                runtime_config=custom_eval_config.config,
                organization_id=org_id,
                workspace_id=ws_id,
                # Feedback must not inherit the provider's default workspace.
                feedback_workspace_id=(
                    str(trace_session.project.workspace_id)
                    if trace_session.project.workspace_id is not None
                    else None
                ),
            ),
            target_type=EvalTargetType.SESSION.value,
            target_id=str(trace_session.id),
            custom_eval_config=custom_eval_config,
        )
        # A boolean failure is a negative verdict on a completed answer (Jev,
        # similarity thresholds, etc.). Error strings still take the failure path.
        if result.failure and result.failure is not True:
            raise ValueError(result.failure)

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
            target_id=str(trace_session.id),
            billable_run_id=billable_run_id,
            billable_step_id=billable_step_id,
        )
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
    except Exception as e:
        traceback.print_exc()
        # The code sandbox could not run the eval: keep its own sentence and
        # code, whatever error carried it here.
        sandbox_cause = code_sandbox_cause(e)
        error_message = (
            sandbox_cause["reason"]
            if sandbox_cause
            else jev_error_message(e) or str(e)
        )
        try:
            if api_call_log_row is not None:
                api_call_log_row.status = APICallStatusChoices.ERROR.value
                current_config = json.loads(api_call_log_row.config)
                current_config.update(
                    {"output": {"output": None, "reason": error_message}}
                )
                api_call_log_row.config = json.dumps(current_config)
                api_call_log_row.save()
        except Exception:
            pass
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
            },
            "eval_explanation": f"Error during evaluation: {error_message}",
            "results_explanation": {"reason": error_message},
            "output_str": "ERROR",
            "error": True,
            "error_message": f"Error during evaluation: {error_message}",
            "custom_eval_config": custom_eval_config,
            "eval_type_id": eval_type_id,
            "eval_task_id": eval_task_id,
        }
        value = "ERROR"

    if value != "ERROR":
        _dual_write_eval_value(
            value, _eval_config_output(custom_eval_config, eval_template), logger_kwargs
        )

    _persist_eval_logger(logger_kwargs)


# ── Error helpers ──


def _create_error_eval_logger_for_trace(
    trace: Trace,
    anchor_span: ObservationSpan,
    custom_eval_config: CustomEvalConfig,
    eval_task_id,
    error_message: str | Exception,
):
    """Persist a trace outcome, preserving structured skips as non-errors."""
    skipped_reason = getattr(error_message, "skipped_reason", None)
    message = str(error_message)
    _persist_eval_logger(
        {
            "target_type": EvalTargetType.TRACE.value,
            "trace": trace,
            "observation_span": anchor_span,
            "trace_session": None,
            "output_metadata": None if skipped_reason else {"error": message},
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


def _create_error_eval_logger_for_session(
    trace_session: TraceSession,
    custom_eval_config: CustomEvalConfig,
    eval_task_id,
    error_message: str | Exception,
):
    """Persist a session outcome, preserving structured skips as non-errors."""
    skipped_reason = getattr(error_message, "skipped_reason", None)
    message = str(error_message)
    _persist_eval_logger(
        {
            "target_type": EvalTargetType.SESSION.value,
            "trace": None,
            "observation_span": None,
            # ``trace_session`` is the unsaved CH-sourced vehicle (no PG row) —
            # write the FK by its id column (db_constraint=False), never the
            # relation. See ``_execute_evaluation_for_session``.
            "trace_session_id": str(trace_session.id),
            "output_metadata": None if skipped_reason else {"error": message},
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
                logger.error(
                    f"Failed to record zero-span trace failure on eval task: {save_err}"
                )
        return False

    try:
        run_params = _process_trace_mapping(
            custom_eval_config.mapping,
            trace,
            custom_eval_config.eval_template.id,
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
        # Structured skips are not failed evaluations.
        logger.warning(f"Error during evaluation in evaluate_trace_observe: {e}")
        if eval_task_id and getattr(e, "skipped_reason", None) is None:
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
                            "error": str(e),
                        }
                    )
                    eval_task.failed_spans = failed
                    eval_task.save(update_fields=["failed_spans", "updated_at"])
            except EvalTask.DoesNotExist:
                # Expected race: the EvalTask was deleted before this async task
                # ran. Nothing to update; downgrade to warning.
                logger.warning(f"EvalTask with id {eval_task_id} does not exist.")
            except Exception as save_err:
                logger.error(
                    f"Error updating failed_spans during trace eval error: {save_err}"
                )
        _create_error_eval_logger_for_trace(
            trace, anchor_span, custom_eval_config, eval_task_id, e
        )
        return False
    except Exception as e:
        logger.exception(f"Exception during evaluation in evaluate_trace_observe: {e}")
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
            custom_eval_config.eval_template.id,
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
        # Structured skips are not failed evaluations.
        logger.warning(
            f"Error during evaluation in evaluate_trace_session_observe: {e}"
        )
        if eval_task_id and getattr(e, "skipped_reason", None) is None:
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
                            "error": str(e),
                        }
                    )
                    eval_task.failed_spans = failed
                    eval_task.save(update_fields=["failed_spans", "updated_at"])
            except EvalTask.DoesNotExist:
                # Expected race: the EvalTask was deleted before this async task
                # ran. Nothing to update; downgrade to warning.
                logger.warning(f"EvalTask with id {eval_task_id} does not exist.")
            except Exception as save_err:
                logger.error(
                    f"Error updating failed_spans during session eval error: {save_err}"
                )
        _create_error_eval_logger_for_session(
            trace_session, custom_eval_config, eval_task_id, e
        )
        return False
    except Exception as e:
        logger.exception(
            f"Exception during evaluation in evaluate_trace_session_observe: {e}"
        )
        return False
