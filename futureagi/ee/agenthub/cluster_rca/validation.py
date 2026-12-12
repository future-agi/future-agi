"""Submit-time confidence rubric and fix-expressibility validation for cluster RCA.

Enforces two invariants at the ``submit_synthesis`` boundary:

1. **Confidence calibration:**
   - When the budget-exhaustion fallback (``max_turns`` or ``cost_ceiling``)
     forces a synthesis, confidence is unconditionally capped at ``L``.
   - High confidence (``H``) requires all three clauses:
       (a) ``>= min(5, ceil(0.20 * members))`` distinct traces read at depth,
       (b) those traces span ``>= 3`` distinct non-null conversations/sessions,
       (c) at least one tool call whose result could have falsified the stated
           mechanism (e.g. ``compare``, reading a passing/control trace,
           ``timeline``, ``search``, a narrowed filter probe, or reading
           ``eval_config`` for evaluator diagnoses).
     Otherwise ``H`` is capped at ``M``.

2. **Fix expressibility:**
   - When the proposed fix names an eval mapping change, proposed mapping paths
     are resolved against the live mapping grammar in ``tracer.utils.eval``
     (``_resolve_trace_path`` / ``_resolve_collection_path``) over the sampled
     traces, and sub-selection from plain-string trace fields is rejected.
   - When the proposed fix names a runtime value/field to propagate, that field
     must appear in at least one sampled span; fixes depending on session
     context are rejected when the cluster has zero sessions.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from ee.agenthub.cluster_rca.constants import Confidence

_ABSENT_SESSION_VALUES: frozenset[str] = frozenset(
    {
        "",
        "(none)",
        "(no session)",
        "(null)",
        "(empty)",
        "(unknown)",
        "none",
        "null",
    }
)

_EVAL_MECHANISM_RE = re.compile(
    r"\b(eval(?:uator|uation)?|eval_config|eval_metric|mapping|rubric|"
    r"criteria|threshold|judge|scorer|prompt\s+template)\b",
    re.IGNORECASE,
)

_EVAL_MAPPING_FIX_RE = re.compile(
    r"(?:\beval(?:uator)?\s+mapping\b|"
    r"\bmapping\s+(?:path|field|config|key|rule|expression|from|to)\b|"
    r"\b(?:update|change|set|point|remap|re-map|fix|adjust|switch|modify)"
    r"\s+[^.;]{0,60}?\bmapping\b|"
    r"\bcustom_eval_config\b[^.;]{0,50}?\bmapping\b|"
    r"\bremap\b|"
    r"\bmap\s+(?:the\s+)?(?:eval(?:uator)?\s+)?(?:input|output|context|"
    r"criteria|field|target)\s+(?:from\s+\S+\s+)?to\b)",
    re.IGNORECASE,
)

# Dotted / bracketed path candidate (e.g. output.messages.last, spans.0.output).
_PATH_TOKEN_RE = re.compile(
    r"(?:`([^`\s]+)`|\"([A-Za-z_][A-Za-z0-9_.\[\]-]*)\"|"
    r"'([A-Za-z_][A-Za-z0-9_.\[\]-]*)'|"
    r"\b([A-Za-z_][A-Za-z0-9_-]*(?:\[[A-Za-z0-9_=-]+\])?"
    r"(?:\.[A-Za-z0-9_-]+(?:\[[A-Za-z0-9_=-]+\])?)+)\b)"
)

# Backticked / quoted single-segment mapping path right after "to" / "=" / ":".
_SINGLE_TARGET_PATH_RE = re.compile(
    r"(?:\bto\b|(?:\bwith\b)|[=:])\s*(?:`([A-Za-z_][A-Za-z0-9_-]*)`|"
    r"\"([A-Za-z_][A-Za-z0-9_-]*)\"|'([A-Za-z_][A-Za-z0-9_-]*)')",
    re.IGNORECASE,
)

_OLD_PATH_PREFIX_RE = re.compile(
    r"(?:\bfrom|\binstead\s+of|\brather\s+than|\breplacing|\bcurrently)\s+$",
    re.IGNORECASE,
)

# Natural-language sub-selection out of a trace field (e.g. "select the final
# assistant message from trace.output").
_SCALAR_SUBSELECT_RE = re.compile(
    r"\b(?:select|extract|pick|slice|grab|pull|read|parse|take|index|map\s+to)"
    r"\s+(?:the\s+)?(?:final|last|first|latest|specific|only)?\s*"
    r"(?:assistant|user|system|model)?\s*"
    r"(?:message|messages|turn|turns|response|entry|item|element|field|key)"
    r"\b[^.;]{0,60}?\b(?:from|in|of|out\s+of)\s+"
    r"(?:the\s+)?(?:[`\"']?(?:trace\.|root\.)?(output|input)[`\"']?)",
    re.IGNORECASE,
)

# Propagation verbs that assume an identifier already exists in telemetry.
_PROPAGATE_DIRECT_RE = re.compile(
    r"\b(?:pass|propagate|forward|inject|carry|thread|relay|copy|supply)\s+"
    r"(?:the\s+)?(?:(?:active|current|existing|upstream|captured|stored|"
    r"observed|original|session|parent|trace|span)\s+)*"
    r"(?:`([^`\s]+)`|\"([A-Za-z_][A-Za-z0-9_.-]*)\"|"
    r"'([A-Za-z_][A-Za-z0-9_.-]*)'|([A-Za-z][A-Za-z0-9_.-]*))",
    re.IGNORECASE,
)

_PROPAGATE_FROM_SOURCE_RE = re.compile(
    r"\b(?:pull|read|extract|retrieve|fetch|grab|take|load|get|include)\s+"
    r"(?:the\s+)?(?:(?:active|current|existing|upstream|captured|stored|"
    r"observed|original|session|parent|trace|span)\s+)*"
    r"(?:`([^`\s]+)`|\"([A-Za-z_][A-Za-z0-9_.-]*)\"|"
    r"'([A-Za-z_][A-Za-z0-9_.-]*)'|([A-Za-z][A-Za-z0-9_.-]*))\s+"
    r"(?:from|out\s+of)\s+(?:the\s+)?"
    r"(?:(?:active|current|existing|upstream|prior|previous)\s+)*"
    r"(?:session|span|trace|context|state|payload|input|output|header|"
    r"metadata|parent|tool)",
    re.IGNORECASE,
)

_SESSION_CONTEXT_DEPENDENCY_RE = re.compile(
    r"\b(?:from|in|via|using|through|out\s+of)\s+(?:the\s+)?"
    r"(?:(?:active|current|existing|prior|previous)\s+)*"
    r"session\s+(?:context|state|history|metadata|turns?|memory|variables?)\b",
    re.IGNORECASE,
)

_GENERIC_PROSE_STOPWORDS: frozenset[str] = frozenset(
    {
        "all",
        "an",
        "and",
        "any",
        "arg",
        "args",
        "argument",
        "arguments",
        "attribute",
        "attributes",
        "body",
        "call",
        "calls",
        "config",
        "context",
        "criteria",
        "data",
        "default",
        "entry",
        "error",
        "errors",
        "eval",
        "evaluator",
        "false",
        "field",
        "fields",
        "fix",
        "flag",
        "header",
        "headers",
        "history",
        "id",
        "ids",
        "info",
        "input",
        "inputs",
        "item",
        "items",
        "json",
        "key",
        "keys",
        "limit",
        "list",
        "log",
        "logs",
        "mapping",
        "message",
        "messages",
        "metadata",
        "metric",
        "model",
        "name",
        "none",
        "null",
        "object",
        "output",
        "outputs",
        "param",
        "parameter",
        "parameters",
        "params",
        "path",
        "payload",
        "pool",
        "prompt",
        "prompts",
        "query",
        "record",
        "request",
        "response",
        "result",
        "results",
        "retries",
        "retry",
        "root",
        "schema",
        "score",
        "session",
        "span",
        "spans",
        "state",
        "status",
        "string",
        "text",
        "timeout",
        "tool",
        "tools",
        "trace",
        "traces",
        "true",
        "turn",
        "turns",
        "type",
        "value",
        "values",
        "version",
    }
)

_SPAN_MIRROR_FIELDS: tuple[str, ...] = (
    "name",
    "observation_type",
    "status",
    "status_message",
    "latency_ms",
    "model",
    "provider",
    "input",
    "output",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "response_time",
)

_MAPPING_ROOT_HINTS: frozenset[str] = frozenset(
    {
        "input",
        "output",
        "name",
        "error",
        "tags",
        "metadata",
        "external_id",
        "spans",
        "traces",
        "trace",
        "root",
        "messages",
        "filter_spans",
        "span_attributes",
        "trace_tree",
        "transcript",
    }
)


def _is_valid_session_id(value: Any) -> bool:
    if value is None:
        return False
    if not isinstance(value, str):
        return False
    return value.strip().lower() not in _ABSENT_SESSION_VALUES


def _has_narrowing_filter(filter_arg: Any) -> bool:
    if not isinstance(filter_arg, dict):
        return False
    return any(
        k != "cluster_id" and v is not None and v != "" and v != [] and v != {}
        for k, v in filter_arg.items()
    )


def _to_snake_case(name: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def _to_camel_case(name: str) -> str:
    parts = [p for p in name.split("_") if p]
    if not parts:
        return name
    return parts[0].lower() + "".join(p.capitalize() for p in parts[1:])


def _looks_like_identifier(token: str, *, quoted: bool) -> bool:
    cleaned = token.strip().rstrip(".,;:)")
    if not cleaned or len(cleaned) < 2:
        return False
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]*", cleaned):
        return False
    low = cleaned.lower()
    if low in _GENERIC_PROSE_STOPWORDS:
        return False
    if quoted:
        return True
    has_snake = "_" in cleaned
    has_camel = bool(re.search(r"[a-z][A-Z]", cleaned))
    has_dot = "." in cleaned and not cleaned.endswith(".")
    return has_snake or has_camel or has_dot


def _looks_like_mapping_path(candidate: str) -> bool:
    cleaned = candidate.strip().rstrip(".,;:)")
    if not cleaned:
        return False
    # Ignore URLs, version numbers, or filenames like eval.py / agent.py.
    if "://" in cleaned or cleaned.endswith((".py", ".ts", ".js", ".json", ".yaml")):
        return False
    head = cleaned.split(".", 1)[0].split("[", 1)[0]
    return head in _MAPPING_ROOT_HINTS


def _mentions_eval_mechanism(synthesis_text: str, fix_text: str) -> bool:
    combined = f"{synthesis_text}\n{fix_text}"
    return bool(_EVAL_MECHANISM_RE.search(combined))


def _decode_telemetry(value: Any) -> Any:
    """Match trace_from_ch_row for JSON columns, preserving opaque text."""
    if not isinstance(value, str):
        return value
    if not value:
        return None
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return value


def _coerce_span_dict(
    span_raw: dict[str, Any], *, wrapped_io: bool = False
) -> dict[str, Any]:
    """Normalize a ClickHouse span row or read(span) payload for validation."""
    out: dict[str, Any] = dict(span_raw)
    for key in ("input", "output", "metadata", "error", "status_message"):
        if key not in out:
            continue
        value = out[key]
        # Only the rendered trace skeleton wraps fields in a value envelope.
        if (
            wrapped_io
            and key in ("input", "output", "error")
            and isinstance(value, dict)
        ):
            value = value.get("value", value)
        out[key] = _decode_telemetry(value)
    if "observation_type" not in out and "type" in out:
        out["observation_type"] = out["type"]
    if "status_message" not in out and "error" in out:
        out["status_message"] = out["error"]
    return out


@dataclass
class SampledTrace:
    """Snapshot of a trace + its spans observed via read(trace)/read(span)."""

    trace_uuid: str
    trace_id: str | None = None
    name: str | None = None
    session_id: str | None = None
    input: Any = None
    output: Any = None
    error: Any = None
    tags: list[Any] = field(default_factory=list)
    metadata: Any = None
    external_id: Any = None
    spans: list[dict[str, Any]] = field(default_factory=list)
    notable_attributes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConfidenceCalibration:
    """Result of applying the submit-time confidence rubric."""

    requested: Confidence
    applied: Confidence
    reasons: tuple[str, ...] = ()

    @property
    def was_capped(self) -> bool:
        return self.applied != self.requested


class ValidationTracker:
    """Per-run evidence tracker powering submit-time confidence & fix checks."""

    def __init__(self) -> None:
        self.cluster_member_count: int | None = None
        self.members_with_session: int | None = None
        self.cluster_trace_uuids: set[str] = set()
        self.success_trace_ids: set[str] = set()
        self.deep_read_traces: set[str] = set()
        self.trace_sessions: dict[str, str] = {}
        self.sampled_traces: dict[str, SampledTrace] = {}
        self.sampled_spans: list[dict[str, Any]] = []
        self.falsifying_checks: set[str] = set()
        self.read_eval_config: bool = False
        self.budget_exhausted_forced: bool = False

    def set_cluster_trace_uuids(self, trace_uuids: list[str] | set[str]) -> None:
        if trace_uuids:
            self.cluster_trace_uuids = {str(t) for t in trace_uuids if t}
            if self.cluster_member_count is None:
                self.cluster_member_count = len(self.cluster_trace_uuids)

    def effective_member_count(self) -> int | None:
        counts = [
            c
            for c in (
                len(self.cluster_trace_uuids) if self.cluster_trace_uuids else None,
                self.cluster_member_count,
            )
            if c is not None and c > 0
        ]
        return max(counts) if counts else None

    def has_zero_sessions(self) -> bool:
        if self.members_with_session == 0:
            return True
        if self.sampled_traces and not any(
            _is_valid_session_id(st.session_id) for st in self.sampled_traces.values()
        ):
            return True
        return False

    def record_tool_result(
        self,
        tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
        *,
        raw_spans: list[dict[str, Any]] | None = None,
        resolved_trace_uuid: str | None = None,
        resolved_success_trace_uuid: str | None = None,
        cluster_trace_uuids: list[str] | None = None,
        alias_resolver: Any = None,
    ) -> None:
        """Observe one successful investigative tool call."""
        if result.get("is_error"):
            return
        if cluster_trace_uuids:
            self.set_cluster_trace_uuids(cluster_trace_uuids)

        if tool_name == "read":
            self._record_read(
                args,
                result,
                raw_spans=raw_spans,
                resolved_trace_uuid=resolved_trace_uuid,
                resolved_success_trace_uuid=resolved_success_trace_uuid,
                alias_resolver=alias_resolver,
            )
        elif tool_name == "compare":
            if args.get("set_a") != args.get("set_b"):
                self.falsifying_checks.add("compare")
        elif tool_name == "timeline":
            self.falsifying_checks.add("timeline")
        elif tool_name == "search":
            if str(args.get("query") or "").strip():
                self.falsifying_checks.add("search")
            if _has_narrowing_filter(args.get("filter")):
                self.falsifying_checks.add("filtered_search")
        elif tool_name == "list":
            if args.get("dimension") == "sessions":
                total = result.get("total_count")
                if isinstance(total, int):
                    self.members_with_session = total
            if _has_narrowing_filter(args.get("filter")):
                self.falsifying_checks.add("filtered_list")
        elif tool_name == "aggregate":
            if args.get("group_by") == "session_id":
                buckets = result.get("buckets") or []
                nonzero = [
                    b
                    for b in buckets
                    if isinstance(b, dict) and (b.get("count") or 0) > 0
                ]
                if nonzero and all(
                    not _is_valid_session_id(b.get("key")) for b in nonzero
                ):
                    self.members_with_session = 0
                elif any(_is_valid_session_id(b.get("key")) for b in nonzero):
                    self.members_with_session = max(self.members_with_session or 0, 1)
            if _has_narrowing_filter(args.get("filter")):
                self.falsifying_checks.add("filtered_aggregate")

    def _record_read(
        self,
        args: dict[str, Any],
        result: dict[str, Any],
        *,
        raw_spans: list[dict[str, Any]] | None,
        resolved_trace_uuid: str | None,
        resolved_success_trace_uuid: str | None,
        alias_resolver: Any,
    ) -> None:
        entity = args.get("entity")
        if entity == "cluster":
            telemetry = result.get("telemetry")
            if isinstance(telemetry, dict):
                t_count = telemetry.get("traces")
                if isinstance(t_count, int) and t_count > 0:
                    self.cluster_member_count = t_count
                s_count = telemetry.get("sessions")
                if isinstance(s_count, int) and s_count == 0:
                    self.members_with_session = 0
            for key in ("unique_traces", "size"):
                val = result.get(key)
                if (
                    self.cluster_member_count is None
                    and isinstance(val, int)
                    and val > 0
                ):
                    self.cluster_member_count = val
            succ = result.get("success_trace_id")
            if isinstance(succ, str) and succ:
                self.success_trace_ids.add(succ)
            if resolved_success_trace_uuid:
                self.success_trace_ids.add(str(resolved_success_trace_uuid))
            return

        if entity == "eval_config":
            self.read_eval_config = True
            return

        if entity == "session":
            sess_id = result.get("session_id")
            if _is_valid_session_id(sess_id):
                sess_str = str(sess_id)
                self.members_with_session = max(self.members_with_session or 0, 1)
                for tr in result.get("traces") or []:
                    if not isinstance(tr, dict):
                        continue
                    tid = tr.get("trace_id")
                    if not isinstance(tid, str) or not tid:
                        continue
                    resolved = (
                        alias_resolver(tid) if callable(alias_resolver) else None
                    ) or tid
                    self.trace_sessions[str(resolved)] = sess_str
                    if str(resolved) in self.sampled_traces:
                        self.sampled_traces[str(resolved)].session_id = sess_str
            return

        if entity == "trace":
            depth = str(args.get("depth") or "summary")
            tkey = str(
                resolved_trace_uuid
                or result.get("_uuid")
                or result.get("trace_id")
                or args.get("id")
                or ""
            )
            if not tkey:
                return
            if depth in ("summary", "full"):
                self.deep_read_traces.add(tkey)

            sess = result.get("session_id")
            if _is_valid_session_id(sess):
                self.trace_sessions[tkey] = str(sess)
                self.members_with_session = max(self.members_with_session or 0, 1)

            arg_id = str(args.get("id") or "")
            if (
                tkey in self.success_trace_ids
                or (arg_id and arg_id in self.success_trace_ids)
                or (self.cluster_trace_uuids and tkey not in self.cluster_trace_uuids)
            ):
                self.falsifying_checks.add("read_control_trace")

            root_block = result.get("root")
            root_dict = root_block if isinstance(root_block, dict) else {}
            spans_norm: list[dict[str, Any]] = []
            root_input = _decode_telemetry(root_dict.get("input"))
            root_output = _decode_telemetry(root_dict.get("output"))
            root_error = _decode_telemetry(root_dict.get("error"))
            metadata = _decode_telemetry(
                result.get("metadata", root_dict.get("metadata"))
            )
            if raw_spans:
                spans_norm = [_coerce_span_dict(s) for s in raw_spans]
                span_ids = {s.get("span_id") for s in spans_norm if s.get("span_id")}
                roots = [
                    s
                    for s in spans_norm
                    if not s.get("parent_span_id")
                    or s.get("parent_span_id") not in span_ids
                ]
                root_span = roots[0] if roots else spans_norm[0]
                root_input = root_span.get("input", root_input)
                root_output = root_span.get("output", root_output)
                if metadata is None:
                    metadata = root_span.get("metadata")
                if root_span.get("status") == "ERROR":
                    root_error = root_span.get("status_message", root_error)
            else:
                res_spans = result.get("spans")
                if isinstance(res_spans, list):
                    for sp in res_spans:
                        if not isinstance(sp, dict):
                            continue
                        spans_norm.append(_coerce_span_dict(sp, wrapped_io=True))

            notable = result.get("notable_attributes")
            notable_dict = notable if isinstance(notable, dict) else {}
            tags_raw = result.get("tags")
            tags_list = tags_raw if isinstance(tags_raw, list) else []

            self.sampled_traces[tkey] = SampledTrace(
                trace_uuid=tkey,
                trace_id=(
                    str(result["trace_id"])
                    if result.get("trace_id") is not None
                    else None
                ),
                name=str(result["name"]) if result.get("name") is not None else None,
                session_id=(
                    str(sess)
                    if _is_valid_session_id(sess)
                    else self.trace_sessions.get(tkey)
                ),
                input=root_input,
                output=root_output,
                error=root_error,
                tags=tags_list,
                metadata=metadata,
                external_id=result.get("external_id"),
                spans=spans_norm,
                notable_attributes=dict(notable_dict),
            )
            return

        if entity == "span":
            coerced_span = _coerce_span_dict(result)
            self.sampled_spans.append(coerced_span)
            tkey = str(resolved_trace_uuid or result.get("trace_id") or "")
            if tkey:
                self.deep_read_traces.add(tkey)
                existing = self.sampled_traces.get(tkey)
                if existing is not None:
                    existing.spans.append(coerced_span)
                else:
                    self.sampled_traces[tkey] = SampledTrace(
                        trace_uuid=tkey,
                        trace_id=(
                            str(result["trace_id"])
                            if result.get("trace_id") is not None
                            else None
                        ),
                        session_id=self.trace_sessions.get(tkey),
                        spans=[coerced_span],
                    )


# ---------------------------------------------------------------------------
# PART 1 — CONFIDENCE RUBRIC ENFORCEMENT
# ---------------------------------------------------------------------------


def calibrate_confidence(
    tracker: ValidationTracker,
    requested: Confidence,
    synthesis_text: str,
    fix_text: str,
    *,
    forced_fix_unverified: bool = False,
) -> ConfidenceCalibration:
    """Enforce the submit-time confidence rubric, returning the calibrated level."""
    if tracker.budget_exhausted_forced or forced_fix_unverified:
        reason = (
            "budget-exhaustion forced synthesis unconditionally caps confidence at L"
            if tracker.budget_exhausted_forced
            else "forced synthesis with an unverified fix caps confidence at L"
        )
        return ConfidenceCalibration(
            requested=requested,
            applied=Confidence.LOW,
            reasons=(reason,) if requested != Confidence.LOW else (),
        )

    if requested != Confidence.HIGH:
        return ConfidenceCalibration(requested=requested, applied=requested)

    reasons_list: list[str] = []

    # Clause (a): >= 5 distinct traces read at depth OR >= 20% of members,
    # whichever is smaller.
    member_count = tracker.effective_member_count()
    required_traces = (
        min(5, max(1, math.ceil(0.20 * member_count)))
        if member_count is not None
        else 5
    )
    traces_read = len(tracker.deep_read_traces)
    if traces_read < required_traces:
        reasons_list.append(
            f"read {traces_read} distinct trace(s) at depth "
            f"(High requires >= {required_traces})"
        )

    # Clause (b): those traces span >= 3 distinct conversations/sessions.
    distinct_sessions = {
        tracker.trace_sessions[t]
        for t in tracker.deep_read_traces
        if t in tracker.trace_sessions
    }
    if len(distinct_sessions) < 3:
        reasons_list.append(
            f"sampled traces span {len(distinct_sessions)} distinct session(s) "
            "(High requires >= 3)"
        )

    # Clause (c): at least one tool call whose result could have falsified the
    # stated mechanism.
    has_falsification = bool(tracker.falsifying_checks) or (
        tracker.read_eval_config and _mentions_eval_mechanism(synthesis_text, fix_text)
    )
    if not has_falsification:
        reasons_list.append(
            "no falsifying check was issued (High requires a contrast/control "
            "read, compare, timeline, search, or narrowed filter probe)"
        )

    if reasons_list:
        return ConfidenceCalibration(
            requested=requested,
            applied=Confidence.MEDIUM,
            reasons=tuple(reasons_list),
        )
    return ConfidenceCalibration(requested=requested, applied=Confidence.HIGH)


# ---------------------------------------------------------------------------
# PART 2 — FIX EXPRESSIBILITY VALIDATION
# ---------------------------------------------------------------------------


def _build_proxy_span(
    span_dict: dict[str, Any],
    *,
    trace_uuid: str,
    notable_attributes: dict[str, Any],
) -> SimpleNamespace:
    attrs: dict[str, Any] = {}
    if notable_attributes:
        attrs.update(notable_attributes)
    raw_attrs = span_dict.get("span_attributes") or span_dict.get("attributes")
    if isinstance(raw_attrs, dict):
        attrs.update(raw_attrs)
    fields: dict[str, Any] = {
        "id": str(span_dict.get("span_id") or span_dict.get("id") or "span-0"),
        "trace_id": trace_uuid,
        "metadata": span_dict.get("metadata"),
        "resource_attributes": span_dict.get("resource_attributes"),
        "eval_attributes": {},
    }
    for key in _SPAN_MIRROR_FIELDS:
        if key in span_dict and span_dict[key] is not None:
            fields[key] = span_dict[key]
            attrs.setdefault(key, span_dict[key])
    fields["span_attributes"] = attrs
    return SimpleNamespace(**fields)


def _build_proxy_trace(
    sampled: SampledTrace, *, project_id: str
) -> tuple[Any, list[Any]]:
    trace_obj: Any = SimpleNamespace(
        id=sampled.trace_uuid,
        project_id=project_id,
        input=sampled.input,
        output=sampled.output,
        name=sampled.name,
        error=sampled.error,
        tags=sampled.tags,
        metadata=sampled.metadata,
        external_id=sampled.external_id,
    )
    span_objs: list[Any] = [
        _build_proxy_span(
            sp,
            trace_uuid=sampled.trace_uuid,
            notable_attributes=sampled.notable_attributes,
        )
        for sp in sampled.spans
    ]
    return trace_obj, span_objs


def _extract_proposed_mapping_paths(fix_text: str) -> list[str]:
    """Extract target eval-mapping paths proposed by a fix (skipping old paths)."""
    found: list[str] = []
    seen: set[str] = set()

    for match in _PATH_TOKEN_RE.finditer(fix_text):
        raw = next((g for g in match.groups() if g is not None), "")
        cleaned = raw.strip().rstrip(".,;:)")
        if not _looks_like_mapping_path(cleaned):
            continue
        prefix = fix_text[max(0, match.start() - 25) : match.start()]
        if _OLD_PATH_PREFIX_RE.search(prefix):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)

    for match in _SINGLE_TARGET_PATH_RE.finditer(fix_text):
        raw = next((g for g in match.groups() if g is not None), "")
        cleaned = raw.strip()
        if not cleaned or cleaned in seen:
            continue
        # Avoid matching ordinary words unless they are known mapping roots or
        # explicitly backticked snake_case identifiers.
        if cleaned in _MAPPING_ROOT_HINTS or "_" in cleaned:
            seen.add(cleaned)
            found.append(cleaned)

    return found


def _resolve_mapping_path_against_evidence(
    path: str,
    tracker: ValidationTracker,
    *,
    project_id: str,
) -> tuple[bool, str | None]:
    """Resolve ``path`` with the live eval mapping grammar over sampled traces."""
    from tracer.utils.eval import (
        _MISSING,
        _TRACE_PUBLIC_FIELDS,
        _resolve_collection_path,
        _resolve_trace_path,
        _trace_span_memo,
    )

    if tracker.sampled_traces:
        proxy_pairs = [
            _build_proxy_trace(st, project_id=project_id)
            for st in tracker.sampled_traces.values()
        ]
    else:
        # Static grammar check when no trace has been sampled yet: give one
        # placeholder trace + span so valid grammar paths like spans.last.output
        # pass while invalid selectors like spans.assistant.output fail.
        placeholder = SampledTrace(
            trace_uuid="00000000-0000-0000-0000-000000000000",
            input="",
            output="",
            name="",
            spans=[{"span_id": "s0", "input": "", "output": "", "name": ""}],
        )
        proxy_pairs = [_build_proxy_trace(placeholder, project_id=project_id)]

    memo: dict[str, list[Any]] = {
        f"{project_id}:{trace_obj.id}": span_objs
        for trace_obj, span_objs in proxy_pairs
    }
    tok = _trace_span_memo.set(memo)
    try:
        candidates = [path]
        if path.startswith("trace.") and "." in path[6:]:
            candidates.append(path[6:])

        for cand in candidates:
            if cand.startswith("traces."):
                rest = cand[len("traces.") :]
                traces_only = [t for t, _ in proxy_pairs]
                try:
                    val = _resolve_collection_path(
                        traces_only, rest, _resolve_trace_path
                    )
                except (ValueError, TypeError, KeyError, AttributeError):
                    val = _MISSING
                if val is not _MISSING:
                    return True, None
                continue

            for trace_obj, _ in proxy_pairs:
                try:
                    val = _resolve_trace_path(trace_obj, cand)
                except (ValueError, TypeError, KeyError, AttributeError):
                    val = _MISSING
                if val is not _MISSING:
                    return True, None
    finally:
        _trace_span_memo.reset(tok)

    # Build a specific diagnostic reason explaining why the path returned _MISSING.
    stripped = path[6:] if path.startswith("trace.") else path
    parts = stripped.split(".", 1)
    head = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    if head in _TRACE_PUBLIC_FIELDS and rest and tracker.sampled_traces:
        sample_vals = [
            getattr(st, head, None) for st in tracker.sampled_traces.values()
        ]
        if all(not isinstance(v, (dict, list)) for v in sample_vals):
            val_types = sorted({type(v).__name__ for v in sample_vals})
            return (
                False,
                f"mapping path '{path}' cannot resolve because trace.{head} is "
                f"{'/'.join(val_types)} (not a dict/list), so _resolve_trace_path "
                "returns _MISSING",
            )
    return (
        False,
        f"mapping path '{path}' resolved to _MISSING under the live eval mapping "
        "grammar (_resolve_trace_path / _resolve_collection_path) across all "
        "sampled traces",
    )


def _validate_eval_mapping_fix(
    tracker: ValidationTracker,
    fix_text: str,
    *,
    project_id: str,
) -> str | None:
    if not _EVAL_MAPPING_FIX_RE.search(fix_text):
        # Still catch explicit natural-language sub-selection from trace.output
        # even if the word "mapping" was omitted (e.g. "select the final
        # assistant message from trace.output").
        sub_match = _SCALAR_SUBSELECT_RE.search(fix_text)
        if sub_match is None:
            return None
        sub_err = _check_scalar_subselect(tracker, sub_match.group(1).lower())
        if sub_err:
            return (
                "Unsatisfiable eval mapping fix: "
                + sub_err
                + ". Propose a mapping path that resolves cleanly on the sampled "
                "traces (for example 'spans.last.output' or 'output') or report "
                "the telemetry/instrumentation change required."
            )
        return None

    proposed_paths = _extract_proposed_mapping_paths(fix_text)
    failures: list[str] = []
    for path in proposed_paths:
        ok, reason = _resolve_mapping_path_against_evidence(
            path, tracker, project_id=project_id
        )
        if not ok and reason:
            failures.append(reason)

    sub_match = _SCALAR_SUBSELECT_RE.search(fix_text)
    if sub_match is not None:
        sub_err = _check_scalar_subselect(tracker, sub_match.group(1).lower())
        if sub_err:
            failures.append(sub_err)

    if failures:
        return (
            "Unsatisfiable eval mapping fix: "
            + "; ".join(failures)
            + ". Propose a mapping path that resolves cleanly on the sampled "
            "traces (for example 'spans.last.output' or 'output') or report the "
            "telemetry/instrumentation change required."
        )
    return None


def _check_scalar_subselect(tracker: ValidationTracker, trace_field: str) -> str | None:
    if not tracker.sampled_traces:
        return None
    observed = [
        getattr(st, trace_field, None) for st in tracker.sampled_traces.values()
    ]
    if all(not isinstance(v, (dict, list)) for v in observed):
        val_types = sorted({type(v).__name__ for v in observed})
        return (
            f"cannot select a sub-message/field from trace.{trace_field}: observed "
            f"trace.{trace_field} is {'/'.join(val_types)} (not a structured "
            "dict/list), so any dotted path returns _MISSING in _resolve_trace_path"
        )
    return None


def _extract_propagated_identifiers(fix_text: str) -> list[str]:
    """Extract concrete field identifiers a fix proposes to propagate."""
    found: list[str] = []
    seen: set[str] = set()
    for pattern in (_PROPAGATE_DIRECT_RE, _PROPAGATE_FROM_SOURCE_RE):
        for match in pattern.finditer(fix_text):
            g1, g2, g3, g4 = match.groups()
            quoted = g1 is not None or g2 is not None or g3 is not None
            raw = g1 or g2 or g3 or g4 or ""
            cleaned = raw.strip().rstrip(".,;:)")
            if not _looks_like_identifier(cleaned, quoted=quoted):
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                found.append(cleaned)
    return found


def _collect_sampled_span_corpus(tracker: ValidationTracker) -> str:
    """Serialize all sampled span payloads and attributes for token lookup."""
    chunks: list[str] = []
    for st in tracker.sampled_traces.values():
        for sp in st.spans:
            chunks.append(json.dumps(sp, default=str, ensure_ascii=False))
        if st.notable_attributes:
            chunks.append(
                json.dumps(st.notable_attributes, default=str, ensure_ascii=False)
            )
        for root_val in (st.input, st.output, st.metadata, st.tags):
            if root_val is not None:
                chunks.append(
                    root_val
                    if isinstance(root_val, str)
                    else json.dumps(root_val, default=str, ensure_ascii=False)
                )
    for sp in tracker.sampled_spans:
        chunks.append(json.dumps(sp, default=str, ensure_ascii=False))
    return "\n".join(chunks)


def _identifier_present_in_corpus(identifier: str, corpus: str) -> bool:
    if not corpus:
        return False
    leaf = identifier.rsplit(".", 1)[-1]
    variants = {
        identifier,
        leaf,
        _to_snake_case(leaf),
        _to_camel_case(leaf),
    }
    for variant in variants:
        if not variant:
            continue
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(variant)}(?![A-Za-z0-9_])",
            re.IGNORECASE,
        )
        if pattern.search(corpus):
            return True
    return False


def _validate_propagated_value_fix(
    tracker: ValidationTracker, fix_text: str
) -> str | None:
    issues: list[str] = []

    needs_session = bool(_SESSION_CONTEXT_DEPENDENCY_RE.search(fix_text))
    if needs_session and tracker.has_zero_sessions():
        issues.append(
            "fix relies on session context, but this cluster has no session "
            "context on sampled traces (members_with_session=0)"
        )

    identifiers = _extract_propagated_identifiers(fix_text)
    if identifiers:
        corpus = _collect_sampled_span_corpus(tracker)
        missing = [
            ident
            for ident in identifiers
            if not _identifier_present_in_corpus(ident, corpus)
        ]
        if missing:
            missing_str = ", ".join(f"'{m}'" for m in missing)
            issues.append(
                f"fix proposes propagating {missing_str}, which does not appear "
                "in any span of the sampled evidence"
            )

    if issues:
        return (
            "Unsatisfiable fix: "
            + "; ".join(issues)
            + ". Only propagate fields observed in sampled spans, or recommend "
            "collecting/emitting the missing value first."
        )
    return None


def validate_fix_expressibility(
    tracker: ValidationTracker,
    fix_text: str,
    *,
    project_id: str,
) -> str | None:
    """Validate that a proposed fix is expressible against live grammar & spans."""
    text = (fix_text or "").strip()
    if not text:
        return None
    mapping_err = _validate_eval_mapping_fix(tracker, text, project_id=project_id)
    if mapping_err is not None:
        return mapping_err
    return _validate_propagated_value_fix(tracker, text)
