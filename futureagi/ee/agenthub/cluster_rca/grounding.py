"""Citation grounding and synthesis-time payload re-injection for Cluster RCA.

Prevents fabricated evidence from reaching findings or the terminal synthesis:

  1. Grounding pass: builds an ``EvidenceCorpus`` exclusively from non-error
     investigative tool results (never from assistant reasoning frames, prior
     ``submit_finding`` args, or compacted placeholders). Any quoted payload,
     JSON object, field assignment, tool argument, tool description claim,
     unobserved entity alias, SpO2/blood-oxygen misparse of a ``Sp02`` span
     alias, or ungrounded numeric citation is rejected before acceptance.
  2. Synthesis-time re-injection: retains compact verbatim snapshots of
     observed span/trace/eval/scan-issue payloads (preserving truncation flags)
     so they can be re-injected before synthesis or alongside a grounding
     rejection instead of relying on model recall after context compaction.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

ERROR_CODE_UNGROUNDED = "ungrounded_citation"
SYNTHESIS_REINJECT_CHAR_BUDGET = 24_000
# Rejection payloads are never compacted (submit_* results stay verbatim), so
# the evidence they carry is capped across rejections until the next
# compaction, and only the aliases the rejected text referenced are sent.
REJECTION_REINJECT_CHAR_BUDGET = 6_000
_REINJECT_FIELD_CHAR_CAP = 2048
REJECTION_REINJECT_FIELD_CHAR_CAP = 1024

# Harness tools and schema terms that legitimately appear in backticks without
# needing to come from customer telemetry.
_HARNESS_TOOLS: frozenset[str] = frozenset(
    {
        "list",
        "search",
        "read",
        "aggregate",
        "compare",
        "timeline",
        "submit_finding",
        "submit_synthesis",
    }
)

_HARNESS_EXEMPT_TOKENS: frozenset[str] = _HARNESS_TOOLS | frozenset(
    {
        "cluster",
        "trace",
        "traces",
        "span",
        "spans",
        "session",
        "sessions",
        "eval_result",
        "eval_results",
        "eval_config",
        "scan_issue",
        "scan_issues",
        "version",
        "versions",
        "prior_analysis",
        "prior_analyses",
        "summary",
        "full",
        "eval_explanation",
        "root.input",
        "root.output",
        "root.error",
        "span_tool_name",
        "span_status",
        "span_type",
        "trace_count",
        "span_count",
        "scan_issue_count",
        "cluster_id",
        "trace_id",
        "span_id",
        "session_id",
        "output_truncated",
        "input_truncated",
        "status_message",
        "error_messages",
        "tool_names",
        "attribute_keys",
        "fix_layers",
        "scan_issue_categories",
        "eval_metric",
        "h",
        "m",
        "l",
        "ok",
        "error",
        "true",
        "false",
        "null",
        "none",
    }
)

_META_EXEMPT_QUOTES: frozenset[str] = frozenset(
    {
        "not determinable from the telemetry",
        "cause not determinable",
        "cause not determinable from the telemetry",
    }
)

_KNOWN_KV_FIELDS: frozenset[str] = frozenset(
    {
        "status",
        "error",
        "output",
        "input",
        "model",
        "provider",
        "score",
        "metric",
        "reason",
        "priority",
        "version",
        "region",
        "code",
        "type",
        "name",
        "message",
        "role",
        "action",
        "category",
        "kind",
    }
)

_GENERIC_TOOL_DESC_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "this",
        "that",
        "its",
        "their",
        "each",
        "any",
        "every",
        "missing",
        "conflicting",
        "wrong",
        "broken",
        "claimed",
        "actual",
        "stated",
        "declared",
        "configured",
        "underlying",
        "associated",
        "corresponding",
    }
)

_SPO2_HALLUCINATION_RE = re.compile(
    r"\bSpO2\b"
    r"|\bblood[\s-]+oxygen\b"
    r"|\boxygen\s+saturation\b"
    r"|\bpulse\s+oximet(?:er|ry)\b"
    r"|\bphysiological\s+state\b"
    r"|\bpatient(?:'s)?\s+(?:current\s+)?(?:vital|oxygen|physiological)\b"
    r"|\bhypox(?:ia|emia)\b",
    re.IGNORECASE,
)

_ENTITY_ALIAS_RE = re.compile(
    r"(?<![A-Za-z0-9_:])(?:Sp|Sess|Ver|Cfg|An|T|V|I)\d{2,}(?![A-Za-z0-9_:])"
)

_BACKTICK_RE = re.compile(r"`([^`\n]{2,300})`")
_DOUBLE_QUOTE_RE = re.compile(r'"([^"\n]{3,300})"')
_SINGLE_QUOTE_RE = re.compile(
    r"(?<![A-Za-z0-9_])'([^\s'\n](?:[^'\n]{1,298}[^\s'\n])?)'(?![A-Za-z0-9_])"
)

_KV_ASSIGN_RE = re.compile(
    r"(?<![A-Za-z0-9_.?&/])([a-zA-Z_][a-zA-Z0-9_.]*)\s*=\s*"
    r'("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|[A-Za-z0-9_.:/-]+)'
)

_FUNC_CALL_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(([^()\n]{1,240})\)")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_PROTOCOL_NUM_RE = re.compile(
    r"\b(?:HTTP/\d(?:\.\d)?|UTF-(?:8|16|32)|ISO-8601|SHA-256|OAuth\s*2(?:\.0)?)\b",
    re.IGNORECASE,
)

_TOOL_DESC_BEFORE_RE = re.compile(
    r"(?:`|\b)([a-zA-Z_][a-zA-Z0-9_.-]{1,63})(?:`|\b)\s+"
    r"(?:tool(?:'s)?|function(?:'s)?)\s+(?:description|definition|schema|docstring)\b",
    re.IGNORECASE,
)
_TOOL_DESC_AFTER_RE = re.compile(
    r"\b(?:tool(?:'s)?|function(?:'s)?)\s+(?:description|definition|schema|docstring)"
    r'\s+(?:for|of)\s+`?["\']?([a-zA-Z_][a-zA-Z0-9_.-]{1,63})["\']?`?',
    re.IGNORECASE,
)
_TOOL_DESC_GENERIC_RE = re.compile(
    r"\b(?:tool(?:'s)?|function(?:'s)?)\s+"
    r"(?:description|definition|schema|docstring)\b",
    re.IGNORECASE,
)
_TOOL_DESC_EVIDENCE_RE = re.compile(
    r"\b(?:tool(?:'s)?|function(?:'s)?)\s+(?:description|definition|schema|docstring)\b"
    r"|\btools\s+available\b",
    re.IGNORECASE,
)

_PCT_RE = re.compile(r"(?<![A-Za-z0-9_.])(\d+(?:,\d{3})*(?:\.\d+)?)\s*%")
# Qualifier immediately before a percentage: approximations ("about 65%")
# and bounds ("over 60%") are checked against observed/derived percentages
# with a tolerance or the stated bound instead of an exact match.
_PCT_APPROX_RE = re.compile(
    r"(?:\b(?:about|around|roughly|approximately|approx\.?|nearly|almost|some)"
    r"|~|≈)\s*$",
    re.IGNORECASE,
)
_PCT_LOWER_BOUND_RE = re.compile(
    r"\b(?:over|above|more\s+than|greater\s+than|at\s+least|upwards\s+of)\s*$",
    re.IGNORECASE,
)
_PCT_UPPER_BOUND_RE = re.compile(
    r"\b(?:under|below|less\s+than|fewer\s+than|at\s+most|up\s+to)\s*$",
    re.IGNORECASE,
)
_PCT_APPROX_TOLERANCE = 5.0
_RATIO_RE = re.compile(
    r"(?<![A-Za-z0-9_./])(\d+(?:,\d{3})*)\s*/\s*(\d+(?:,\d{3})*)(?![A-Za-z0-9_./])"
)
_UNIT_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d+(?:,\d{3})*(?:\.\d+)?)\s*"
    r"(ms|msec|s|sec|secs|seconds|min|mins|minutes|kb|mb|bytes|chars|tokens)\b",
    re.IGNORECASE,
)
_BARE_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d+(?:,\d{3})*\.\d+|\d{2,}(?:,\d{3})*)(?![A-Za-z0-9_.])"
)
_ANY_NUM_TOKEN_RE = re.compile(r"(?<!\d)(\d+(?:,\d{3})*(?:\.\d+)?)(?!\d)")
_IDENT_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]{2,63})\b")

_SMART_QUOTES_TABLE = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
    }
)


def _norm(text: Any) -> str:
    """Whitespace-collapsed, quote-normalized, casefolded text for matching."""
    cleaned = str(text or "").translate(_SMART_QUOTES_TABLE)
    return re.sub(r"\s+", " ", cleaned).casefold().strip()


def _compact_json_norm(obj: Any) -> str:
    """Canonical compact JSON string (casefolded) for exact object matching."""
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return raw.casefold()


def _parse_float(raw: str) -> float | None:
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def _strip_quotes(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        return raw[1:-1]
    return raw


def _overlaps(start: int, end: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start < r_end and end > r_start for r_start, r_end in ranges)


def _trim_text(value: Any, cap: int = _REINJECT_FIELD_CHAR_CAP) -> Any:
    if isinstance(value, str) and len(value) > cap:
        return value[:cap] + f" ... [+{len(value) - cap} chars]"
    return value


def describe_tool_call_target(tool_name: str, args: Any) -> str:
    """Compact identifier of a tool call for compaction stubs."""
    if not isinstance(args, dict):
        return tool_name
    if tool_name == "read":
        entity = args.get("entity")
        entity_id = args.get("id")
        if entity and entity_id:
            return f"read(entity={entity!r}, id={entity_id!r})"
    if tool_name == "aggregate":
        metric = args.get("metric")
        group_by = args.get("group_by")
        if metric and group_by:
            return f"aggregate(metric={metric!r}, group_by={group_by!r})"
    if tool_name == "search":
        entity = args.get("entity")
        query = args.get("query")
        if entity and query is not None:
            return f"search(entity={entity!r}, query={str(query)[:40]!r})"
    if tool_name == "list":
        dimension = args.get("dimension")
        if dimension:
            return f"list(dimension={dimension!r})"
    return tool_name


def _shrink_payload(payload: dict[str, Any], cap: int) -> dict[str, Any]:
    """Copy of a cached snapshot with text fields trimmed to ``cap`` chars.

    Truncation flags and full-char counts stay as observed; the trim suffix
    marks the cut so the model never mistakes it for the whole value.
    """
    shrunk: dict[str, Any] = {}
    for k, v in payload.items():
        if isinstance(v, dict):
            shrunk[k] = {ik: _trim_text(iv, cap) for ik, iv in v.items()}
        else:
            shrunk[k] = _trim_text(v, cap)
    return shrunk


def _extract_json_objects(text: str) -> list[tuple[int, int, dict[str, Any]]]:
    """Find balanced ``{...}`` object literals in prose and parse them safely."""
    found: list[tuple[int, int, dict[str, Any]]] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth = 0
        in_str: str | None = None
        escaped = False
        end = -1
        for j in range(i, n):
            ch = text[j]
            if in_str is not None:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_str:
                    in_str = None
                continue
            if ch in ('"', "'"):
                in_str = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = j + 1
                    break
        if end == -1:
            i += 1
            continue
        candidate = text[i:end]
        if ":" in candidate:
            parsed = _try_parse_dict(candidate)
            if parsed is not None and len(parsed) >= 1:
                found.append((i, end, parsed))
                i = end
                continue
        i += 1
    return found


def _try_parse_dict(raw: str) -> dict[str, Any] | None:
    try:
        val = json.loads(raw)
        if isinstance(val, dict):
            return {str(k): v for k, v in val.items()}
    except (ValueError, TypeError):
        pass
    try:
        val = ast.literal_eval(raw)
        if isinstance(val, dict):
            return {str(k): v for k, v in val.items()}
    except (ValueError, SyntaxError):
        pass
    return None


@dataclass(frozen=True)
class GroundingViolation:
    """One ungrounded citation detected in a finding or synthesis."""

    kind: str
    text: str
    detail: str
    in_reasoning_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "detail": self.detail,
            "in_reasoning_only": self.in_reasoning_only,
        }


@dataclass
class GroundingCheckResult:
    """Outcome of grounding a finding or synthesis against prior tool results."""

    ok: bool
    violations: list[GroundingViolation] = field(default_factory=list)
    referenced_aliases: list[str] = field(default_factory=list)


class EvidenceCorpus:
    """Grounded telemetry index built ONLY from investigative tool results."""

    def __init__(self) -> None:
        self.has_results: bool = False
        self._text_chunks: list[str] = []
        self._compact_json_chunks: list[str] = []
        self._norm_corpus_cache: str | None = None
        self._compact_corpus_cache: str | None = None
        self.kv_pairs: dict[str, set[str]] = {}
        self.observed_numbers: set[float] = set()
        self.observed_num_strings: set[str] = set()
        self.observed_latency_ms: set[float] = set()
        self.derived_pcts: set[float] = set()
        # Percentages stated in tool results ("63.8%" text, *pct* fields).
        self.observed_pcts: set[float] = set()
        self.observed_aliases: set[str] = set()
        self.documented_tools: set[str] = set()
        self.has_any_tool_description_evidence: bool = False
        # (entity_type, alias) -> compact verbatim payload snapshot
        self.observed_payloads: dict[tuple[str, str], dict[str, Any]] = {}
        self._explicit_span_reads: set[str] = set()
        self._payload_order: list[tuple[str, str]] = []

    def add_schema_context(self, text: str) -> None:
        """Index preloaded project schema context (without setting has_results)."""
        if not text:
            return
        self._append_text(text)
        self._index_numbers_in_text(text)
        for m in re.finditer(r"\battr\.([a-zA-Z0-9_.-]+)", text):
            key = m.group(1).casefold()
            self.kv_pairs.setdefault(f"attr.{key}", set())
            self.kv_pairs.setdefault(key, set())

    def add_tool_result(
        self,
        tool_name: str,
        args: Any,
        result: Any,
    ) -> None:
        """Record one non-error investigative tool result into the corpus."""
        if not isinstance(result, dict) or result.get("is_error"):
            return
        self.has_results = True
        self._append_text(json.dumps(result, default=str))
        self._walk_value(result, parent_key=None, depth=0)
        self._index_aggregate_and_counts(tool_name, args, result)
        self._cache_entity_payloads(tool_name, args, result)

    @property
    def norm_corpus(self) -> str:
        if self._norm_corpus_cache is None:
            self._norm_corpus_cache = "\n".join(self._text_chunks)
        return self._norm_corpus_cache

    @property
    def compact_corpus(self) -> str:
        if self._compact_corpus_cache is None:
            self._compact_corpus_cache = "\n".join(self._compact_json_chunks)
        return self._compact_corpus_cache

    def _append_text(self, text: str) -> None:
        normed = _norm(text)
        if normed:
            self._text_chunks.append(normed)
            self._norm_corpus_cache = None

    def _index_numbers_in_text(self, text: str) -> None:
        for m in _ANY_NUM_TOKEN_RE.finditer(text):
            raw = m.group(1).replace(",", "")
            self.observed_num_strings.add(raw)
            val = _parse_float(raw)
            if val is not None:
                self.observed_numbers.add(val)
        for m in _PCT_RE.finditer(text):
            pct_val = _parse_float(m.group(1))
            if pct_val is not None:
                self.observed_pcts.add(pct_val)

    def _record_kv(self, key: str, value: Any) -> None:
        key_norm = _norm(key)
        if not key_norm:
            return
        if isinstance(value, bool):
            val_norm = "true" if value else "false"
        elif value is None:
            val_norm = "null"
        elif isinstance(value, (int, float)):
            val_norm = str(value).casefold()
        elif isinstance(value, str):
            val_norm = _norm(value)
        else:
            return
        self.kv_pairs.setdefault(key_norm, set()).add(val_norm)
        if (
            key_norm == "latency_ms"
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            self.observed_latency_ms.add(float(value))

    def _walk_value(self, value: Any, parent_key: str | None, depth: int) -> None:
        if depth > 12:
            return
        if isinstance(value, dict):
            self._compact_json_chunks.append(_compact_json_norm(value))
            self._compact_corpus_cache = None
            self._detect_tool_definitions_in_dict(value)
            for k, v in value.items():
                ks = str(k)
                self._append_text(ks)
                self._record_kv(ks, v)
                if parent_key == "notable_attributes":
                    self._record_kv(f"attr.{ks}", v)
                self._walk_value(v, parent_key=ks, depth=depth + 1)
            return
        if isinstance(value, list):
            if parent_key in {
                "items",
                "spans",
                "traces",
                "buckets",
                "eval_scores",
                "tags",
            }:
                self.observed_numbers.add(float(len(value)))
                self.observed_num_strings.add(str(len(value)))
            for item in value:
                self._walk_value(item, parent_key=parent_key, depth=depth + 1)
            return
        if isinstance(value, bool):
            return
        if isinstance(value, (int, float)):
            self.observed_numbers.add(float(value))
            self.observed_num_strings.add(str(value))
            if parent_key == "latency_ms":
                self.observed_latency_ms.add(float(value))
            pk = (parent_key or "").casefold()
            if "pct" in pk or "percent" in pk:
                self.observed_pcts.add(float(value))
            return
        if isinstance(value, str):
            self._append_text(value)
            self._index_numbers_in_text(value)
            for m in _ENTITY_ALIAS_RE.finditer(value):
                self.observed_aliases.add(m.group(0))
            if _TOOL_DESC_EVIDENCE_RE.search(value):
                self.has_any_tool_description_evidence = True
                for id_match in _IDENT_RE.finditer(value):
                    self.documented_tools.add(id_match.group(1).casefold())
            stripped = value.strip()
            if (
                depth < 8
                and 2 <= len(stripped) <= 200_000
                and stripped[0] in ("{", "[")
                and stripped[-1] in ("}", "]")
            ):
                try:
                    nested = json.loads(stripped)
                except (ValueError, TypeError):
                    nested = None
                if isinstance(nested, (dict, list)):
                    self._walk_value(nested, parent_key=parent_key, depth=depth + 1)

    def _detect_tool_definitions_in_dict(self, obj: dict[str, Any]) -> None:
        # OpenAI / Anthropic / generic tool-schema dicts inside LLM span inputs.
        name_val = obj.get("name")
        desc_val = obj.get("description")
        if (
            isinstance(name_val, str)
            and name_val.strip()
            and isinstance(desc_val, str)
            and desc_val.strip()
            and (
                "parameters" in obj
                or "input_schema" in obj
                or obj.get("type") in ("function", "tool")
            )
        ):
            self.has_any_tool_description_evidence = True
            self.documented_tools.add(name_val.strip().casefold())
        fn_block = obj.get("function")
        if isinstance(fn_block, dict):
            fn_name = fn_block.get("name")
            fn_desc = fn_block.get("description")
            if (
                isinstance(fn_name, str)
                and fn_name.strip()
                and isinstance(fn_desc, str)
                and fn_desc.strip()
            ):
                self.has_any_tool_description_evidence = True
                self.documented_tools.add(fn_name.strip().casefold())
        for tools_key in ("tools", "tool_definitions", "tool_schemas", "functions"):
            entries = obj.get(tools_key)
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        self._detect_tool_definitions_in_dict(entry)

    def _index_aggregate_and_counts(
        self,
        tool_name: str,
        args: Any,
        result: dict[str, Any],
    ) -> None:
        group_by = args.get("group_by") if isinstance(args, dict) else None
        buckets = result.get("buckets")
        total = result.get("total")
        if isinstance(buckets, list):
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    continue
                b_key = bucket.get("key")
                if group_by and b_key is not None:
                    self._record_kv(str(group_by), b_key)
                    if str(group_by).startswith("attr."):
                        self._record_kv(str(group_by)[5:], b_key)
                pct = bucket.get("pct")
                if isinstance(pct, (int, float)):
                    self.derived_pcts.add(float(pct))
                    self.derived_pcts.add(round(float(pct), 1))
                    self.derived_pcts.add(float(round(float(pct))))
                count = bucket.get("count")
                if (
                    isinstance(count, (int, float))
                    and isinstance(total, (int, float))
                    and total > 0
                ):
                    ratio_pct = 100.0 * float(count) / float(total)
                    self.derived_pcts.add(round(ratio_pct, 1))
                    self.derived_pcts.add(float(round(ratio_pct)))
        matched = result.get("matched_traces")
        searched = result.get("searched_traces")
        if (
            isinstance(matched, (int, float))
            and isinstance(searched, (int, float))
            and searched > 0
        ):
            ratio_pct = 100.0 * float(matched) / float(searched)
            self.derived_pcts.add(round(ratio_pct, 1))
            self.derived_pcts.add(float(round(ratio_pct)))
        if tool_name == "compare":
            for num_k, den_k in (
                ("intersection_count", "set_a_count"),
                ("intersection_count", "set_b_count"),
            ):
                num = result.get(num_k)
                den = result.get(den_k)
                if (
                    isinstance(num, (int, float))
                    and isinstance(den, (int, float))
                    and den > 0
                ):
                    ratio_pct = 100.0 * float(num) / float(den)
                    self.derived_pcts.add(round(ratio_pct, 1))
                    self.derived_pcts.add(float(round(ratio_pct)))

    def _put_payload(
        self,
        entity: str,
        alias: str,
        payload: dict[str, Any],
        *,
        overwrite: bool = True,
    ) -> None:
        key = (entity, alias)
        if key in self.observed_payloads and not overwrite:
            return
        if key not in self.observed_payloads:
            self._payload_order.append(key)
        self.observed_payloads[key] = payload

    def _cache_entity_payloads(
        self,
        tool_name: str,
        args: Any,
        result: dict[str, Any],
    ) -> None:
        if tool_name != "read" or not isinstance(args, dict):
            return
        entity = args.get("entity")
        if entity == "span":
            alias = str(result.get("span_id") or args.get("id") or "")
            if not alias:
                return
            snap: dict[str, Any] = {
                "entity": "span",
                "span_id": alias,
                "trace_id": result.get("trace_id"),
                "name": result.get("name"),
                "type": result.get("type"),
                "status": result.get("status"),
                "status_message": _trim_text(result.get("status_message")),
                "latency_ms": result.get("latency_ms"),
                "input": _trim_text(result.get("input")),
                "input_truncated": result.get("input_truncated"),
                "input_full_chars": result.get("input_full_chars"),
                "output": _trim_text(result.get("output")),
                "output_truncated": result.get("output_truncated"),
                "output_full_chars": result.get("output_full_chars"),
            }
            self._explicit_span_reads.add(alias)
            self._put_payload("span", alias, snap, overwrite=True)
            return

        if entity == "trace":
            trace_alias = str(result.get("trace_id") or args.get("id") or "")
            if trace_alias:
                root = result.get("root")
                root_snap: dict[str, Any] = {}
                if isinstance(root, dict):
                    for rk in (
                        "input",
                        "input_truncated",
                        "input_full_chars",
                        "output",
                        "output_truncated",
                        "output_full_chars",
                        "error",
                        "error_truncated",
                        "error_full_chars",
                    ):
                        if rk in root:
                            root_snap[rk] = _trim_text(root.get(rk))
                trace_snap: dict[str, Any] = {
                    "entity": "trace",
                    "trace_id": trace_alias,
                    "name": result.get("name"),
                    "root": root_snap,
                    "notable_attributes": result.get("notable_attributes") or {},
                }
                self._put_payload("trace", trace_alias, trace_snap, overwrite=True)
            spans = result.get("spans")
            if isinstance(spans, list):
                for sp in spans:
                    if not isinstance(sp, dict):
                        continue
                    sp_alias = str(sp.get("span") or "")
                    if not sp_alias:
                        continue
                    has_io = (
                        "input" in sp
                        or "output" in sp
                        or "error" in sp
                        or sp.get("status") == "ERROR"
                    )
                    if not has_io:
                        continue
                    sp_snap: dict[str, Any] = {
                        "entity": "span",
                        "span_id": sp_alias,
                        "trace_id": trace_alias or None,
                        "name": sp.get("name"),
                        "type": sp.get("type"),
                        "status": sp.get("status"),
                        "latency_ms": sp.get("latency_ms"),
                    }
                    for field_key in ("input", "output", "error"):
                        raw_f = sp.get(field_key)
                        if isinstance(raw_f, dict):
                            sp_snap[field_key] = _trim_text(raw_f.get("value"))
                            if "truncated" in raw_f:
                                sp_snap[f"{field_key}_truncated"] = raw_f["truncated"]
                            if "full_chars" in raw_f:
                                sp_snap[f"{field_key}_full_chars"] = raw_f["full_chars"]
                        elif raw_f is not None:
                            sp_snap[field_key] = _trim_text(raw_f)
                    # Do not downgrade a full read(span) snapshot.
                    overwrite = sp_alias not in self._explicit_span_reads
                    self._put_payload("span", sp_alias, sp_snap, overwrite=overwrite)
            return

        if entity in ("eval_result", "scan_issue", "eval_config"):
            ent_alias = str(result.get("id") or args.get("id") or "")
            if not ent_alias:
                return
            snap = {"entity": entity, "id": ent_alias}
            for k, v in result.items():
                if k == "_uuid":
                    continue
                snap[k] = _trim_text(v)
            self._put_payload(entity, ent_alias, snap, overwrite=True)

    def select_reinject_payloads(
        self,
        priority_aliases: Iterable[str] = (),
        max_chars: int = SYNTHESIS_REINJECT_CHAR_BUDGET,
    ) -> list[dict[str, Any]]:
        """Select verbatim cached payloads within budget for synthesis context."""
        return [
            payload
            for _key, payload in self.select_reinject_entries(
                priority_aliases, max_chars
            )
        ]

    def select_reinject_entries(
        self,
        priority_aliases: Iterable[str] = (),
        max_chars: int = SYNTHESIS_REINJECT_CHAR_BUDGET,
        *,
        only_priority: bool = False,
        exclude_keys: Iterable[tuple[str, str]] = (),
        shrink_field_cap: int | None = None,
    ) -> list[tuple[tuple[str, str], dict[str, Any]]]:
        """Select ``((entity, alias), payload)`` pairs within ``max_chars``.

        ``only_priority`` keeps the payloads of the given aliases (and spans of
        a given trace) only; ``exclude_keys`` skips payloads already sent;
        ``shrink_field_cap`` re-trims a payload's text fields when it does not
        fit as cached, so a cited span is not dropped for being large.
        """
        if not self.observed_payloads or max_chars <= 0:
            return []
        prio_set = {str(a) for a in priority_aliases if a}
        excluded = set(exclude_keys)

        def _rank(key: tuple[str, str]) -> tuple[int, int]:
            entity, alias = key
            payload = self.observed_payloads[key]
            idx = self._payload_order.index(key)
            if alias in prio_set:
                return (0, idx)
            if entity == "span" and payload.get("trace_id") in prio_set:
                return (1, idx)
            if entity == "span" and alias in self._explicit_span_reads:
                return (2, idx)
            if entity == "span" and payload.get("status") == "ERROR":
                return (3, idx)
            if entity in ("eval_result", "scan_issue", "eval_config"):
                return (4, idx)
            if entity == "trace":
                return (5, idx)
            return (6, idx)

        ordered = sorted(self.observed_payloads.keys(), key=_rank)
        selected: list[tuple[tuple[str, str], dict[str, Any]]] = []
        used = 0
        for key in ordered:
            if key in excluded:
                continue
            if only_priority and _rank(key)[0] > 1:
                continue
            payload = self.observed_payloads[key]
            serialized_len = len(json.dumps(payload, default=str))
            if used + serialized_len > max_chars and shrink_field_cap:
                payload = _shrink_payload(payload, shrink_field_cap)
                serialized_len = len(json.dumps(payload, default=str))
            if used + serialized_len > max_chars:
                continue
            selected.append((key, payload))
            used += serialized_len
            if used >= max_chars:
                break
        return selected


def _quote_is_grounded(raw_quote: str, corpus: EvidenceCorpus) -> bool:
    """Return True if a quoted/backticked string appears verbatim in tool results."""
    cleaned = raw_quote.strip().strip("\u2026")
    if cleaned.startswith("..."):
        cleaned = cleaned[3:].strip()
    if cleaned.endswith("..."):
        cleaned = cleaned[:-3].strip()
    normed = _norm(cleaned)
    if not normed:
        return True
    if normed in corpus.norm_corpus:
        return True
    if normed.startswith("attr."):
        bare = normed[5:]
        if bare and (bare in corpus.kv_pairs or bare in corpus.norm_corpus):
            return True
    return False


def _number_is_grounded(
    raw_num: str,
    corpus: EvidenceCorpus,
    *,
    unit: str | None = None,
    is_pct: bool = False,
) -> bool:
    cleaned = raw_num.replace(",", "")
    if cleaned in corpus.observed_num_strings:
        return True
    val = _parse_float(cleaned)
    if val is None:
        return True
    if val in corpus.observed_numbers:
        return True
    if is_pct:
        if val in corpus.derived_pcts:
            return True
        if any(
            round(obs, 1) == val or float(round(obs)) == val
            for obs in corpus.observed_numbers
        ):
            return True
    if unit:
        u = unit.casefold()
        if u in ("s", "sec", "secs", "seconds"):
            for ms in corpus.observed_latency_ms:
                secs = ms / 1000.0
                if (
                    round(secs, 0) == val
                    or round(secs, 1) == val
                    or round(secs, 2) == val
                    or abs(secs - val) <= max(0.05, 0.02 * val)
                ):
                    return True
        elif u in ("min", "mins", "minutes"):
            for ms in corpus.observed_latency_ms:
                mins = ms / 60_000.0
                if abs(mins - val) <= max(0.05, 0.02 * val):
                    return True
        elif u in ("ms", "msec"):
            for ms in corpus.observed_latency_ms:
                if round(ms, 0) == val or round(ms, 1) == val:
                    return True
        elif u == "kb":
            for obs in corpus.observed_numbers:
                if abs(obs / 1024.0 - val) <= 0.1 or abs(obs / 1000.0 - val) <= 0.1:
                    return True
    if re.search(rf"(?<!\d){re.escape(cleaned)}(?!\d)", corpus.norm_corpus):
        return True
    return False


def _qualified_pct_is_grounded(
    prefix: str, raw_num: str, corpus: EvidenceCorpus
) -> bool:
    """Ground "about 65%" / "over 60%" against observed or derived percentages.

    Only an explicit qualifier right before the number relaxes the exact
    match: approximations must be within ``_PCT_APPROX_TOLERANCE`` points of a
    percentage seen in tool results, bounds must hold for one of them. Raw
    counts and latencies are never treated as percentages here.
    """
    val = _parse_float(raw_num.replace(",", ""))
    if val is None:
        return False
    candidates = corpus.derived_pcts | corpus.observed_pcts
    if not candidates:
        return False
    if _PCT_APPROX_RE.search(prefix):
        return any(abs(p - val) <= _PCT_APPROX_TOLERANCE for p in candidates)
    if _PCT_LOWER_BOUND_RE.search(prefix):
        return any(p >= val for p in candidates)
    if _PCT_UPPER_BOUND_RE.search(prefix):
        return any(p <= val for p in candidates)
    return False


def _kv_is_grounded(key: str, val: Any, corpus: EvidenceCorpus) -> bool:
    key_norm = _norm(key)
    if isinstance(val, bool):
        val_norm = "true" if val else "false"
        is_exact_type = True
    elif val is None:
        val_norm = "null"
        is_exact_type = True
    elif isinstance(val, (int, float)):
        val_norm = str(val).casefold()
        is_exact_type = False
    else:
        val_norm = _norm(val)
        is_exact_type = val_norm in ("true", "false", "null", "none")

    if not key_norm:
        return True
    known_vals = corpus.kv_pairs.get(key_norm)
    if known_vals is None and key_norm.startswith("attr."):
        known_vals = corpus.kv_pairs.get(key_norm[5:])

    if known_vals:
        if val_norm in known_vals:
            return True
        if not is_exact_type and len(val_norm) >= 3:
            if any(val_norm in kv for kv in known_vals):
                return True
        num_val = (
            float(val)
            if isinstance(val, (int, float)) and not isinstance(val, bool)
            else _parse_float(val_norm)
        )
        if num_val is not None:
            for kv in known_vals:
                kv_num = _parse_float(kv)
                if kv_num is not None and kv_num == num_val:
                    return True
        return False

    if key_norm not in corpus.norm_corpus:
        return False
    if is_exact_type:
        return (
            f"{key_norm}={val_norm}" in corpus.norm_corpus
            or f"{key_norm}: {val_norm}" in corpus.norm_corpus
        )
    if len(val_norm) >= 2 and val_norm not in corpus.norm_corpus:
        return False
    return True


_ViolationAdder = Callable[[str, str, str, tuple[str, ...]], None]


def _check_json_dict(
    obj: dict[str, Any],
    corpus: EvidenceCorpus,
    add_violation: _ViolationAdder,
) -> None:
    if _compact_json_norm(obj) in corpus.compact_corpus:
        return
    for k, v in obj.items():
        ks = str(k)
        if isinstance(v, dict):
            if _norm(ks) not in corpus.norm_corpus and _norm(ks) not in corpus.kv_pairs:
                add_violation(
                    "ungrounded_json_payload",
                    ks,
                    f"quoted JSON key '{ks}' does not appear in any prior tool result",
                    (ks,),
                )
            _check_json_dict(v, corpus, add_violation)
            continue
        if isinstance(v, list):
            if _norm(ks) not in corpus.norm_corpus and _norm(ks) not in corpus.kv_pairs:
                add_violation(
                    "ungrounded_json_payload",
                    ks,
                    f"quoted JSON key '{ks}' does not appear in any prior tool result",
                    (ks,),
                )
            for item in v:
                if isinstance(item, dict):
                    _check_json_dict(item, corpus, add_violation)
                elif isinstance(item, (str, int, float)) and not isinstance(item, bool):
                    if not _quote_is_grounded(str(item), corpus):
                        add_violation(
                            "ungrounded_json_payload",
                            str(item),
                            f"quoted JSON value '{item}' does not appear in any prior "
                            "tool result",
                            (str(item),),
                        )
            continue
        if not _kv_is_grounded(ks, v, corpus):
            probes: tuple[str, ...] = (
                (ks, str(v))
                if not isinstance(v, bool) and v is not None
                else (f"{ks}={v!r}", ks)
            )
            add_violation(
                "ungrounded_json_payload",
                f"{ks}={v!r}",
                f"quoted JSON field {ks}={v!r} does not appear in any prior "
                "tool result",
                probes,
            )


def _looks_like_call(text: str, m: re.Match[str], corpus: EvidenceCorpus) -> bool:
    """True when ``name(...)`` reads as a tool/function call, not prose.

    ``name(`` with no space is always a call. With whitespace before the
    parenthesis the name must look like an identifier (snake_case, camelCase,
    digits) or be a name observed in telemetry (a documented tool or a span /
    tool name), so "failing traces (status=ERROR)" stays prose.
    """
    fn_name = m.group(1)
    paren_idx = text.index("(", m.start(1) + len(fn_name))
    if paren_idx == m.end(1):
        return True
    if "_" in fn_name or any(ch.isdigit() for ch in fn_name):
        return True
    if re.search(r"[a-z][A-Z]", fn_name):
        return True
    name_norm = fn_name.casefold()
    if name_norm in corpus.documented_tools:
        return True
    for key in ("name", "tool_name", "span_tool_name", "tool_names"):
        if name_norm in corpus.kv_pairs.get(key, ()):
            return True
    return False


def _harness_call_ranges(text: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for m in _FUNC_CALL_RE.finditer(text):
        if m.group(1).casefold() in _HARNESS_TOOLS:
            ranges.append((m.start(), m.end()))
    return ranges


def _url_ranges(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _URL_RE.finditer(text)]


def check_submission_grounding(
    *,
    primary_texts: Iterable[str],
    secondary_texts: Iterable[str] = (),
    cited_aliases: Iterable[str] = (),
    corpus: EvidenceCorpus,
    reasoning_corpus_norm: str = "",
    known_aliases: set[str] | None = None,
    cluster_id: str = "",
) -> GroundingCheckResult:
    """Verify every quoted field, argument, description, alias, and number."""
    primaries = [str(t) for t in primary_texts if t and str(t).strip()]
    secondaries = [str(t) for t in secondary_texts if t and str(t).strip()]
    all_texts = primaries + secondaries
    if not all_texts and not cited_aliases:
        return GroundingCheckResult(ok=True)

    aliases_set = set(known_aliases or ())
    if cluster_id:
        aliases_set.add(cluster_id)
    cluster_norm = _norm(cluster_id)

    violations: list[GroundingViolation] = []
    seen_keys: set[tuple[str, str]] = set()
    referenced_aliases: list[str] = []

    def _in_reasoning_only(
        snippet: str,
        probes: tuple[str, ...] = (),
        *,
        require_all: tuple[str, ...] = (),
    ) -> bool:
        if not reasoning_corpus_norm:
            return False
        if require_all and all(
            _norm(tok) in reasoning_corpus_norm for tok in require_all if tok
        ):
            return True
        for cand in (snippet, *probes):
            cand_norm = _norm(cand)
            if (
                len(cand_norm) >= 3
                and cand_norm in reasoning_corpus_norm
                and cand_norm not in corpus.norm_corpus
            ):
                return True
        return False

    def _add_violation(
        kind: str,
        snippet: str,
        detail: str,
        probes: tuple[str, ...] = (),
        *,
        require_all: tuple[str, ...] = (),
    ) -> None:
        key = (kind, _norm(snippet))
        if key in seen_keys:
            return
        seen_keys.add(key)
        in_reasoning = _in_reasoning_only(snippet, probes, require_all=require_all)
        if in_reasoning:
            full_detail = (
                f"{detail} (appeared only in prior reasoning/finding frames, "
                "never in a tool result)"
            )
        else:
            full_detail = detail
        violations.append(
            GroundingViolation(
                kind=kind,
                text=snippet,
                detail=full_detail,
                in_reasoning_only=in_reasoning,
            )
        )

    for alias in cited_aliases:
        s_alias = str(alias).strip()
        if s_alias and s_alias not in referenced_aliases:
            referenced_aliases.append(s_alias)
    for txt in all_texts:
        for m in _ENTITY_ALIAS_RE.finditer(txt):
            tok = m.group(0)
            if tok not in referenced_aliases:
                referenced_aliases.append(tok)

    # Check 1: SpO2 / blood-oxygen misparse of span alias "Sp02" (always active).
    for txt in all_texts:
        for m in _SPO2_HALLUCINATION_RE.finditer(txt):
            term = m.group(0)
            term_norm = _norm(term)
            if term_norm == "spo2":
                grounded = bool(re.search(r"\bspo2\b", corpus.norm_corpus))
            else:
                grounded = term_norm in corpus.norm_corpus
            if not grounded:
                _add_violation(
                    "span_alias_misread",
                    term,
                    f"ungrounded '{term}' reference — not present in any tool result "
                    "(note: 'Sp02' with digit zero is a harness span alias, not a "
                    "medical SpO2 reading)",
                )

    # Check 2: Unobserved entity aliases when aliases or tool results exist.
    has_non_cluster_aliases = any(a != cluster_id for a in aliases_set)
    if corpus.has_results or has_non_cluster_aliases:
        for alias in referenced_aliases:
            if not _ENTITY_ALIAS_RE.fullmatch(alias):
                continue
            if (
                alias not in aliases_set
                and alias not in corpus.observed_aliases
                and _norm(alias) not in corpus.norm_corpus
            ):
                _add_violation(
                    "unobserved_alias",
                    alias,
                    f"entity alias '{alias}' was never returned by any tool result",
                )

    # Checks 3-6 run on primary assertion texts (synthesis, finding title/desc).
    for txt in primaries:
        json_ranges: list[tuple[int, int]] = []
        harness_ranges = _harness_call_ranges(txt)
        url_ranges = _url_ranges(txt)

        # Check 3: Quoted JSON / dict payloads.
        for start, end, parsed_dict in _extract_json_objects(txt):
            json_ranges.append((start, end))
            _check_json_dict(parsed_dict, corpus, _add_violation)

        # Check 4a: Function-call / tool-argument citations.
        func_ranges: list[tuple[int, int]] = []
        for m in _FUNC_CALL_RE.finditer(txt):
            if _overlaps(m.start(), m.end(), json_ranges):
                continue
            fn_name = m.group(1)
            raw_args = m.group(2)
            if fn_name.casefold() in _HARNESS_TOOLS:
                continue
            if "=" not in raw_args and '"' not in raw_args and "'" not in raw_args:
                continue
            if not _looks_like_call(txt, m, corpus):
                # Prose aside such as "failing traces (status=ERROR)": the
                # key=value check below grounds the parenthesised fields.
                continue
            func_ranges.append((m.start(), m.end()))
            if _norm(fn_name) not in corpus.norm_corpus:
                _add_violation(
                    "ungrounded_tool_argument",
                    fn_name,
                    f"tool/function '{fn_name}' does not appear in any prior "
                    "tool result",
                )
            for kv in _KV_ASSIGN_RE.finditer(raw_args):
                arg_k = kv.group(1)
                arg_v = _strip_quotes(kv.group(2))
                if not _kv_is_grounded(arg_k, arg_v, corpus):
                    _add_violation(
                        "ungrounded_tool_argument",
                        f"{fn_name}({arg_k}={kv.group(2)})",
                        f"tool argument {arg_k}={kv.group(2)} for '{fn_name}' does "
                        "not appear in any prior tool result",
                        (arg_v, f"{arg_k}={arg_v}"),
                    )
            for qm in list(_DOUBLE_QUOTE_RE.finditer(raw_args)) + list(
                _SINGLE_QUOTE_RE.finditer(raw_args)
            ):
                val = qm.group(1)
                if not _quote_is_grounded(val, corpus):
                    _add_violation(
                        "ungrounded_tool_argument",
                        val,
                        f"tool argument value '{val}' for '{fn_name}' does not "
                        "appear in any prior tool result",
                    )

        # Check 4b: Key=value span field assertions outside JSON / harness / URLs.
        kv_ranges: list[tuple[int, int]] = []
        kv_skip = json_ranges + harness_ranges + url_ranges + func_ranges
        for m in _KV_ASSIGN_RE.finditer(txt):
            if _overlaps(m.start(), m.end(), kv_skip):
                continue
            k = m.group(1)
            raw_v = m.group(2)
            k_norm = _norm(k)
            if k_norm == "cluster_id" and _norm(_strip_quotes(raw_v)) == cluster_norm:
                continue
            is_field_like = (
                "_" in k
                or "." in k
                or k_norm in corpus.kv_pairs
                or k_norm in _KNOWN_KV_FIELDS
            )
            if not is_field_like:
                continue
            kv_ranges.append((m.start(), m.end()))
            val_unquoted = _strip_quotes(raw_v)
            val_typed: Any = val_unquoted
            if raw_v == val_unquoted:
                val_unquoted = val_unquoted.rstrip(".,;:)")
                val_typed = val_unquoted
                low = val_unquoted.casefold()
                if low == "true":
                    val_typed = True
                elif low == "false":
                    val_typed = False
                elif low in ("null", "none"):
                    val_typed = None
            if not _kv_is_grounded(k, val_typed, corpus):
                _add_violation(
                    "ungrounded_field_value",
                    m.group(0),
                    f"span/field assertion '{m.group(0)}' does not match any prior "
                    "tool result",
                    (val_unquoted,),
                )

        # Check 5a: Backticked literals.
        bt_skip = json_ranges + harness_ranges + func_ranges + kv_ranges
        for m in _BACKTICK_RE.finditer(txt):
            if _overlaps(m.start(), m.end(), bt_skip):
                continue
            lit = m.group(1).strip()
            lit_norm = _norm(lit)
            if (
                not lit_norm
                or lit_norm in _HARNESS_EXEMPT_TOKENS
                or (cluster_norm and lit_norm == cluster_norm)
                or _ENTITY_ALIAS_RE.fullmatch(lit)
                or _SPO2_HALLUCINATION_RE.search(lit)
            ):
                continue
            if not _quote_is_grounded(lit, corpus):
                _add_violation(
                    "ungrounded_quote",
                    lit,
                    f"backticked citation `{lit}` does not appear verbatim in any "
                    "prior tool result",
                )

        # Check 5b: Double-quoted and delimited single-quoted citations.
        quote_skip = json_ranges + harness_ranges + func_ranges + kv_ranges
        for q_re in (_DOUBLE_QUOTE_RE, _SINGLE_QUOTE_RE):
            for m in q_re.finditer(txt):
                if _overlaps(m.start(), m.end(), quote_skip):
                    continue
                q_text = m.group(1).strip()
                q_norm = _norm(q_text)
                if (
                    len(q_norm) < 3
                    or q_norm in _META_EXEMPT_QUOTES
                    or q_norm in _HARNESS_EXEMPT_TOKENS
                    or (cluster_norm and q_norm == cluster_norm)
                    or _ENTITY_ALIAS_RE.fullmatch(q_text)
                    or _SPO2_HALLUCINATION_RE.search(q_text)
                ):
                    continue
                if not _quote_is_grounded(q_text, corpus):
                    _add_violation(
                        "ungrounded_quote",
                        q_text,
                        f'quoted text "{q_text}" does not appear verbatim in any '
                        "prior tool result",
                    )

        # Check 5c: Explicit tool-description / tool-schema claims.
        named_desc_tools: list[str] = []
        for td_re in (_TOOL_DESC_BEFORE_RE, _TOOL_DESC_AFTER_RE):
            for m in td_re.finditer(txt):
                tool_tok = m.group(1).strip()
                if tool_tok.casefold() in _GENERIC_TOOL_DESC_WORDS:
                    continue
                if tool_tok.casefold() in _HARNESS_TOOLS:
                    continue
                named_desc_tools.append(tool_tok)
                if tool_tok.casefold() not in corpus.documented_tools:
                    _add_violation(
                        "ungrounded_tool_description",
                        f"{tool_tok} tool description",
                        f"tool description/schema for '{tool_tok}' does not appear "
                        "in any prior tool result",
                        (
                            f"{tool_tok} tool description",
                            f"description for {tool_tok}",
                            f"description of {tool_tok}",
                        ),
                        require_all=(tool_tok, "description"),
                    )
        if not named_desc_tools:
            for m in _TOOL_DESC_GENERIC_RE.finditer(txt):
                if not corpus.has_any_tool_description_evidence:
                    _add_violation(
                        "ungrounded_tool_description",
                        m.group(0),
                        f"'{m.group(0)}' claim has no tool description/schema in any "
                        "prior tool result",
                    )

        # Check 6: Numeric citations (active once investigative tool results exist).
        if corpus.has_results:
            num_text = txt
            if cluster_id:
                num_text = num_text.replace(cluster_id, " " * len(cluster_id))
            num_text = _PROTOCOL_NUM_RE.sub(lambda pm: " " * len(pm.group(0)), num_text)
            checked_num_ranges = (
                list(json_ranges)
                + list(harness_ranges)
                + list(url_ranges)
                + list(kv_ranges)
            )

            for m in _PCT_RE.finditer(num_text):
                if _overlaps(m.start(), m.end(), checked_num_ranges):
                    continue
                checked_num_ranges.append((m.start(), m.end()))
                if _number_is_grounded(m.group(1), corpus, is_pct=True):
                    continue
                if not _qualified_pct_is_grounded(
                    num_text[max(0, m.start() - 24) : m.start()],
                    m.group(1),
                    corpus,
                ):
                    _add_violation(
                        "ungrounded_number",
                        m.group(0),
                        f"percentage '{m.group(0)}' does not match any prior "
                        "tool result",
                    )

            for m in _RATIO_RE.finditer(num_text):
                if _overlaps(m.start(), m.end(), checked_num_ranges):
                    continue
                checked_num_ranges.append((m.start(), m.end()))
                if not (
                    _number_is_grounded(m.group(1), corpus)
                    and _number_is_grounded(m.group(2), corpus)
                ):
                    _add_violation(
                        "ungrounded_number",
                        m.group(0),
                        f"ratio '{m.group(0)}' does not appear in any prior "
                        "tool result",
                    )

            for m in _UNIT_NUM_RE.finditer(num_text):
                if _overlaps(m.start(), m.end(), checked_num_ranges):
                    continue
                checked_num_ranges.append((m.start(), m.end()))
                if not _number_is_grounded(m.group(1), corpus, unit=m.group(2)):
                    _add_violation(
                        "ungrounded_number",
                        m.group(0),
                        f"numeric value '{m.group(0)}' does not appear in any prior "
                        "tool result",
                    )

            for m in _BARE_NUM_RE.finditer(num_text):
                if _overlaps(m.start(), m.end(), checked_num_ranges):
                    continue
                checked_num_ranges.append((m.start(), m.end()))
                if not _number_is_grounded(m.group(1), corpus):
                    _add_violation(
                        "ungrounded_number",
                        m.group(0),
                        f"numeric value '{m.group(0)}' does not appear in any prior "
                        "tool result",
                    )

    return GroundingCheckResult(
        ok=len(violations) == 0,
        violations=violations,
        referenced_aliases=referenced_aliases,
    )


def format_grounding_error(
    check: GroundingCheckResult,
    reinjected_payloads: list[dict[str, Any]] | None = None,
    *,
    evidence_already_reinjected: bool = False,
) -> dict[str, Any]:
    """Build the structured tool_error payload for an ungrounded submission."""
    details = "; ".join(v.detail for v in check.violations[:6])
    if len(check.violations) > 6:
        details += f"; (+{len(check.violations) - 6} more)"
    message = (
        "Submission rejected by citation grounding check — every quoted "
        "span field, tool argument, tool description, entity alias, and "
        "numeric value must appear verbatim in a prior tool result (never "
        f"reconstructed from memory or reasoning frames): {details}. "
        "Re-submit using only values verified in tool results"
    )
    if reinjected_payloads:
        message += (
            " (verbatim payloads for the relevant spans/traces are "
            "re-injected in reinjected_evidence below)."
        )
    elif evidence_already_reinjected:
        message += (
            " (verbatim payloads for the relevant spans/traces were already "
            "re-injected earlier in this conversation; cite from those, or "
            "call read(...) to inspect the exact telemetry)."
        )
    else:
        message += ", or call read(...) to inspect the exact telemetry first."
    payload: dict[str, Any] = {
        "is_error": True,
        "code": ERROR_CODE_UNGROUNDED,
        "message": message,
        "ungrounded_claims": [v.to_dict() for v in check.violations],
    }
    if reinjected_payloads:
        payload["reinjected_evidence"] = reinjected_payloads
    return payload
