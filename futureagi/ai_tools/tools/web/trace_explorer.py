"""
Eval-context Explorer tool for AI eval agents.

Instead of dumping entire trace / session / span / call / row data into
the prompt, this tool lets the agent navigate and search through large
structured data on demand. Data is keyed by (eval_id, root) where `root`
is one of: row, span, trace, session, call.

The agent can:
- List top-level keys with type + size hints (`keys`)
- Drill into a nested path with `get` (e.g. `transcript[0].content`)
- Substring-search across the entire payload (`search`)
- For trace-shaped data: tree/summary/errors/slow_spans actions
"""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import structlog
from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import register_tool
from common.utils.data_injection import is_hosted_call_context

logger = structlog.get_logger(__name__)

# In-memory store for eval context data during an eval run.
# Keyed by (eval_id, root) so each auto-context root (row/span/trace/
# session/call) has its own slot. Cleared per eval run in the evaluator
# finally block.
_context_store: dict[tuple[str, str], object] = {}


def load_context_data(eval_id: str, root: str, data) -> None:
    """Load auto-context data into the store for an eval run.

    `root` is one of: row, span, trace, session, call. Each eval_id can
    hold one blob per root, so an eval that references both `{{span}}`
    and `{{trace}}` gets both loaded under the same eval_id.
    """
    _context_store[(eval_id, root)] = data


def clear_context_data(eval_id: str) -> None:
    """Clear every context entry for a given eval_id."""
    for key in [k for k in _context_store if k[0] == eval_id]:
        _context_store.pop(key, None)


# Backward-compat wrappers — older call sites used (eval_id) only and
# implicitly assumed trace/row data. They now route to the "row" root.
def load_trace_data(eval_id: str, data) -> None:
    """Legacy alias — stores under root="row"."""
    load_context_data(eval_id, "row", data)


def clear_trace_data(eval_id: str) -> None:
    """Legacy alias — clears all roots for this eval_id."""
    clear_context_data(eval_id)


@dataclass(frozen=True)
class JudgedProject:
    """The project that what is being judged belongs to."""

    id: str
    organization: Any
    workspace: Any = None


# Named by the code that runs an evaluation, for as long as that run takes. It is
# never read from the evaluated data or from what a model asks for.
_judged_project: ContextVar[JudgedProject | None] = ContextVar(
    "judged_project", default=None
)


@contextmanager
def judging_project(project, workspace=None) -> Iterator[None]:
    """Everything evaluated in here belongs to ``project``."""
    token = _judged_project.set(
        JudgedProject(
            id=str(project.id),
            organization=project.organization,
            workspace=workspace or project.workspace,
        )
    )
    try:
        yield
    finally:
        _judged_project.reset(token)


def current_judged_project() -> JudgedProject | None:
    return _judged_project.get()


@dataclass
class _JudgedProjectContext(ToolContext):
    """Reads the stored spans of one project and of nothing else."""

    judged_project_id: str = field(default="", kw_only=True)


# One `get` returns at most this many characters; a hosted call's long values are read in slices.
GET_MAX_CHARS = 4000
# `span_detail` shows at most this many characters of one field of a span.
SPAN_FIELD_MAX_CHARS = 1000


def _nothing_loaded(eval_id: str) -> ToolResult:
    return ToolResult.error(
        f"No context data loaded for eval {eval_id}. "
        "This tool is only available when the eval prompt references "
        "{{row}} / {{span}} / {{trace}} / {{session}} / {{call}}.",
        error_code="NO_CONTEXT_DATA",
    )


def _hosted_call(root: str, data) -> bool:
    """A hosted harness call's context: the only data the slice, quoted-key and read-on features apply to."""
    return root == "call" and is_hosted_call_context(data)


class TraceExploreInput(PydanticBaseModel):
    eval_id: str = Field(
        description="The evaluation run ID (provided in the eval context)"
    )
    root: str = Field(
        default="row",
        description=(
            "Which context blob to explore. One of: row, span, trace, "
            "session, call. Pick the root that matches what the prompt "
            "refers to with {{root}} or {{root.X}}. Default: row."
        ),
    )
    action: str = Field(
        description=(
            "Action to perform. Works on any root: "
            "'keys' (list fields), 'get' (read path, query=field.path), "
            "'search' (find text, query=substring). "
            "Trace-only (root=trace): "
            "'summary' (overview), 'span_tree' (hierarchy), "
            "'filter_spans' (query=field=value, e.g. observation_type=llm), "
            "'span_detail' (query=span_id, fetches full input/output), "
            "'errors', 'slow_spans'. "
            "Session-only (root=session): "
            "'list_trace_spans' (query=trace_id, fetches spans for a trace)."
        )
    )
    query: str | None = Field(
        default=None,
        description=(
            "For 'get': a dot/bracket path like `transcript[0].content` or "
            "`metrics.user_wpm`. For 'search': a substring to find. For "
            "'span_detail': the span ID or name."
        ),
    )
    limit: int = Field(default=5, ge=1, le=20, description="Max results to return")


@register_tool
class TraceExplorerTool(BaseTool):
    name = "explore_trace"
    description = (
        "Explore eval context data. Use the `root` parameter to select which "
        "context to explore (trace/session/span/call/row). "
        "See the 'Additional Context Available' or 'Eval Context' section in "
        "your prompt for which roots are loaded and recommended actions. "
        "Common workflows:\n"
        "- Trace: summary → filter_spans query='observation_type=llm' → span_detail query='<id>'\n"
        "- Session: keys → get query='traces[0]' → list_trace_spans query='<trace_id>' → span_detail\n"
        "- Span/Call: keys → get query='input' or get query='transcript'\n"
        "- Row: keys → get query='<column_name>'"
    )
    category = "web"  # Same category as web_search so it loads together
    input_model = TraceExploreInput
    # The most characters one read shows; None shows the value whole.
    get_max_chars: int | None = GET_MAX_CHARS
    span_field_max_chars: int | None = SPAN_FIELD_MAX_CHARS

    def execute(self, params: TraceExploreInput, context: ToolContext) -> ToolResult:
        data = _context_store.get((params.eval_id, params.root))
        if data is None and "root" not in params.model_fields_set:
            # Left out, and only one is there: it can only mean that one.
            loaded = [r for (eid, r) in _context_store if eid == params.eval_id]
            if len(loaded) == 1:
                params = params.model_copy(update={"root": loaded[0]})
                data = _context_store.get((params.eval_id, params.root))
        if data is None:
            # Legacy fallback: older call sites that predate the `root` param
            # stored data keyed only by eval_id. We translate that to
            # root="row" in the store, so this is an explicit user error.
            available = sorted(
                {r for (eid, r) in _context_store if eid == params.eval_id}
            )
            if available:
                return ToolResult.error(
                    f"No data loaded under root='{params.root}' for eval "
                    f"{params.eval_id}. Available roots: {available}.",
                    error_code="NO_CONTEXT_DATA",
                )
            return _nothing_loaded(params.eval_id)

        spans = _extract_spans(data) if isinstance(data, (dict, list)) else []

        # Generic actions — work on any data shape
        hosted = _hosted_call(params.root, data)
        if params.action == "keys":
            if hosted and params.query:
                found = self._resolve(data, params.query, hosted=True)
                if isinstance(found, ToolResult):
                    return found
                listed: ToolResult = self._keys(found[0], params.query)
                return listed
            return self._keys(data, "" if hosted else None)
        elif params.action == "get":
            return self._get_path(data, params.query, hosted=hosted)
        elif params.action == "search":
            # If we have spans, use the structured span search; otherwise
            # fall back to generic substring search across the full blob.
            if spans:
                return self._search(spans, params.query, params.limit)
            return self._generic_search(data, params.query, params.limit)
        elif params.action == "summary":
            # Shape-aware: trace → span summary, anything else → keys view.
            if spans:
                return self._summary(data, spans)
            return self._generic_summary(data, params.root)

        # Live DB actions — work without pre-loaded spans
        if params.action == "list_trace_spans":
            return self._list_trace_spans(
                params.query,
                params.limit,
                context=context,
                project_id=data.get("project_id") if isinstance(data, dict) else None,
            )

        # DB-backed fallback: lets session-level evals drill into specific
        # spans by id when no spans are pre-loaded in the in-memory context.
        if params.action == "span_detail" and not spans:
            if not params.query:
                return ToolResult.error(
                    "Provide a span ID in `query` to fetch span detail."
                )
            try:
                org = _resolve_scope_org(context)
                if not org:
                    logger.warning(
                        "span_detail (DB-backed) called without organization context; refusing"
                    )
                    return ToolResult.error(
                        "Cannot fetch span detail without an authenticated organization context."
                    )
                # A read that fails raises (answered below as unavailable);
                # ``None`` is a span that is not there.
                full_span = (
                    _fetch_full_span(
                        params.query, raise_unavailable=True, context=context
                    )
                    if _has_tool_scope(context)
                    else _fetch_full_span(params.query, raise_unavailable=True)
                )
                if not full_span:
                    return ToolResult.error(f"Span '{params.query}' not found")
                # Render using the same format as _span_detail's tail.
                lines = [f"## Span Detail: {full_span.get('name', '?')}\n"]
                for key, val in full_span.items():
                    if self._leaves_out(val):
                        continue
                    val_str = (
                        json.dumps(val, default=str, indent=2)
                        if isinstance(val, (dict, list))
                        else str(val)
                    )
                    lines.append(f"**{key}:** {self._span_field(val_str)}")
                return ToolResult(
                    content="\n".join(lines), data={"span_id": full_span.get("id")}
                )
            except Exception as exc:  # noqa: BLE001 - Return a fixed tool error.
                logger.warning(
                    "explorer_span_detail_unavailable", error_type=type(exc).__name__
                )
                return ToolResult.error("Failed to fetch span detail.")

        # Filter action — works on loaded spans
        if params.action == "filter_spans":
            if not spans:
                return ToolResult.error(
                    "No spans available to filter. Use action='keys' to see data."
                )
            return self._filter_spans(spans, params.query, params.limit)

        # Trace-specific actions — require span-shaped data
        if not spans:
            return ToolResult.error(
                f"action='{params.action}' only works on trace-shaped data "
                f"(root that has spans/observation_spans). This blob has none. "
                f"Try action='keys' or action='get' query='path' instead.",
                error_code="NO_SPANS",
            )
        if params.action == "span_detail":
            return self._span_detail(spans, params.query, context=context)
        elif params.action == "errors":
            return self._errors(spans, params.limit)
        elif params.action == "slow_spans":
            return self._slow_spans(spans, params.limit)
        elif params.action == "span_tree":
            return self._span_tree(spans)
        else:
            return ToolResult.error(
                f"Unknown action: {params.action}. "
                "Generic: keys, get, search, summary. "
                "Trace-specific: span_detail, errors, slow_spans, span_tree."
            )

    # ------------------------------------------------------------------
    # Generic actions (work on any dict/list payload)
    # ------------------------------------------------------------------

    def _keys(self, data, path: str | None = None):
        """List top-level keys with type + size hints; with ``path`` (hosted calls), each key's full path."""
        if isinstance(data, dict):
            lines = ["## Keys", ""]
            for k in sorted(data.keys()) if path is None else sorted(data, key=str):
                v = data[k]
                name = k if path is None else _key_path(path, str(k))
                if isinstance(v, list):
                    lines.append(f"- `{name}`: list[{len(v)} items]")
                elif isinstance(v, dict):
                    lines.append(f"- `{name}`: dict[{len(v)} keys]")
                elif isinstance(v, str):
                    lines.append(f"- `{name}`: str[{len(v)} chars]")
                elif v is None:
                    lines.append(f"- `{name}`: null")
                else:
                    lines.append(f"- `{name}`: {type(v).__name__} = {v}")
            return ToolResult(content="\n".join(lines), data={"key_count": len(data)})
        if isinstance(data, list):
            return ToolResult(
                content=f"{f'`{path}`' if path else 'Top-level'} is a list of {len(data)} items. "
                f"Use action='get' query='{path or ''}[0]' to read the first entry.",
                data={"length": len(data)},
            )
        return ToolResult(
            content=f"Top-level value: {type(data).__name__} = {str(data)[:500]}"
        )

    def _get_path(self, data, path: str | None, hosted: bool = False):
        """Walk a dot / bracket path into the payload and return that value.

        Supports: `a.b.c`, `a[0].b`, `[0]`, `a.b[2].c`; on a hosted call also `a["x.y"]` and slices `a[10:20]`.
        """
        if not path:
            return ToolResult.error(
                "Provide a path in `query`, e.g. `transcript[0].content` or "
                "`metrics.user_wpm`."
            )
        found = self._resolve(data, path, hosted=hosted)
        if isinstance(found, ToolResult):
            return found
        current, sliced = found
        rendered = _render(current)
        limit = self.get_max_chars
        if limit is not None and len(rendered) > limit:
            more = _read_on(path, sliced, current) if hosted else ""
            rendered = rendered[:limit] + (
                f"\n... [truncated, {len(rendered)} chars total.{more}]"
                if hosted
                else f"\n... [truncated, {len(rendered)} chars total]"
            )
        return ToolResult(
            content=f"## Path: `{path}`\n\n{rendered}",
            data={"path": path, "type": type(current).__name__},
        )

    def _resolve(self, data, path: str, hosted: bool = False):
        """The value at ``path`` and, after a trailing slice, its list's path and kept indexes; or a ToolResult
        error."""
        try:
            current = data
            i = 0
            segment = ""
            path_len = len(path)
            # The list a trailing slice was taken from (its path) and the indexes it kept.
            sliced: tuple[str, range] | None = None
            while i < path_len:
                ch = path[i]
                if ch == ".":
                    if segment:
                        current = _dict_get(current, segment)
                        segment = ""
                    i += 1
                elif ch == "[":
                    if segment:
                        current = _dict_get(current, segment)
                        segment = ""
                    quote = path[i + 1 : i + 2]
                    if hosted and quote in {'"', "'"}:
                        # A key in quotes, for a key holding "." or "[".
                        end = path.find(quote + "]", i + 2)
                        if end == -1:
                            return ToolResult.error(
                                f"Unclosed quoted key in path: {path}"
                            )
                        current = _dict_get(current, path[i + 2 : end])
                        i = end + 2
                        continue
                    end = path.find("]", i)
                    if end == -1:
                        return ToolResult.error(f"Unclosed bracket in path: {path}")
                    idx = path[i + 1 : end]
                    if hosted and ":" in idx:
                        # A list is sliced by items, a text by characters.
                        if not isinstance(current, (list, str)):
                            return ToolResult.error(
                                f"Cannot slice [{idx}] a value that is not a list or a text at '{path[:i]}'"
                            )
                        bounds = idx.split(":")
                        try:
                            start, stop = (
                                int(b) if b.strip() else None for b in bounds
                            )
                        except ValueError:
                            return ToolResult.error(
                                f"Slice '{idx}' must be two integers, like [10:20], in path: {path}"
                            )
                        sliced = (
                            (path[:i], range(len(current))[start:stop])
                            if end == path_len - 1
                            else None
                        )
                        current = current[start:stop]
                        i = end + 1
                        continue
                    try:
                        idx_int = int(idx)
                    except ValueError:
                        return ToolResult.error(
                            f"Non-integer index '{idx}' in path: {path}"
                        )
                    if not isinstance(current, list):
                        return ToolResult.error(
                            f"Cannot index [{idx_int}] into non-list at '{path[:i]}'"
                        )
                    if idx_int < 0 or idx_int >= len(current):
                        return ToolResult.error(
                            f"Index {idx_int} out of range (len={len(current)}) "
                            f"at '{path[:i]}'"
                        )
                    current = current[idx_int]
                    i = end + 1
                else:
                    segment += ch
                    i += 1
            if segment:
                current = _dict_get(current, segment)
        except _MissingKey as mk:
            return ToolResult.error(
                f"Path not found: {mk}. Use action='keys' to see what's available."
            )
        return current, sliced

    def _generic_search(self, data, query, limit):
        """Substring search across the entire blob's serialized form.

        Returns matching top-level keys and any list entries where the
        query appears.
        """
        if not query:
            return ToolResult.error("Provide a search query, e.g. 'error' or 'refund'.")
        q = query.lower()
        hits = []
        if isinstance(data, dict):
            for k, v in data.items():
                if k.lower().find(q) >= 0:
                    hits.append(f"- key match: `{k}`")
                try:
                    blob = json.dumps(v, default=str, ensure_ascii=False).lower()
                except Exception:
                    blob = str(v).lower()
                if q in blob:
                    snippet = _snippet_around(blob, q, width=120)
                    hits.append(f"- `{k}`: ...{snippet}...")
                if len(hits) >= limit:
                    break
        elif isinstance(data, list):
            for i, item in enumerate(data):
                try:
                    blob = json.dumps(item, default=str, ensure_ascii=False).lower()
                except Exception:
                    blob = str(item).lower()
                if q in blob:
                    snippet = _snippet_around(blob, q, width=120)
                    hits.append(f"- [{i}]: ...{snippet}...")
                if len(hits) >= limit:
                    break
        if not hits:
            return ToolResult(content=f"No matches for '{query}'.", data={"matches": 0})
        return ToolResult(
            content=f"## Search '{query}' ({len(hits)} matches)\n\n" + "\n".join(hits),
            data={"matches": len(hits)},
        )

    def _generic_summary(self, data, root: str):
        """For non-trace data, a summary is a key listing plus sample values."""
        if not isinstance(data, dict):
            return self._keys(data)
        lines = [f"## {root.capitalize()} summary", ""]
        size = len(json.dumps(data, default=str))
        lines.append(f"**Total size:** {size:,} chars")
        lines.append(f"**Top-level keys:** {len(data)}")
        lines.append("")
        lines.append("**Key overview:**")
        for k in sorted(data.keys()):
            v = data[k]
            if isinstance(v, list):
                lines.append(f"- `{k}`: list[{len(v)} items]")
            elif isinstance(v, dict):
                lines.append(f"- `{k}`: dict[{len(v)} keys]")
            elif isinstance(v, str):
                if len(v) < 80:
                    lines.append(f"- `{k}`: {v!r}")
                else:
                    lines.append(f"- `{k}`: str[{len(v)} chars] — {v[:60]!r}...")
            elif v is None:
                lines.append(f"- `{k}`: null")
            else:
                lines.append(f"- `{k}`: {v}")
        lines.append("")
        lines.append(
            "Use action='get' query='<key>' to read a field, or "
            "action='search' query='...' to find text across the whole blob."
        )
        return ToolResult(content="\n".join(lines), data={"key_count": len(data)})

    def _summary(self, data, spans):
        """High-level trace overview.

        Full-trace aggregates supplied with the context (``span_count``,
        ``error_count``, ``total_tokens``) win over sums of the inline span
        list, which the producer caps; a supplied zero is a real zero.
        """
        total_spans = _supplied_count(data, "span_count")
        if total_spans is None:
            total_spans = len(spans)
        error_count = _supplied_count(data, "error_count")
        if error_count is None:
            error_count = sum(1 for s in spans if s.get("status") == "ERROR")
        total_latency = data.get(
            "total_latency_ms", sum(s.get("latency_ms") or 0 for s in spans)
        )
        total_tokens = _supplied_count(data, "total_tokens")
        if total_tokens is None:
            total_tokens = sum(s.get("total_tokens") or 0 for s in spans)
        supplied_cost = data.get("total_cost") if isinstance(data, dict) else None
        if isinstance(supplied_cost, (int, float)) and not isinstance(
            supplied_cost, bool
        ):
            total_cost = float(supplied_cost)
        else:
            total_cost = sum(s.get("cost") or 0 for s in spans)
        cost_coverage = data.get("cost_coverage") if isinstance(data, dict) else None
        cost_note = data.get("cost_note") if isinstance(data, dict) else None
        coverage_status = (
            cost_coverage.get("status") if isinstance(cost_coverage, dict) else None
        )
        unknown_facts = (
            cost_coverage.get("unknown_fact_count", 0)
            if isinstance(cost_coverage, dict)
            else 0
        )
        if coverage_status == "unknown":
            cost_line = (
                f"**Total cost:** unknown ({unknown_facts} unpriced span(s); "
                "NOT a complete total)"
            )
        elif coverage_status == "partial":
            cost_line = (
                f"**Total cost:** ${total_cost:.4f} (partial — {unknown_facts} "
                "unpriced span(s); NOT a complete total)"
            )
        else:
            cost_line = f"**Total cost:** ${total_cost:.4f}"
        types = {}
        models = set()
        for s in spans:
            t = s.get("observation_type", "unknown")
            types[t] = types.get(t, 0) + 1
            m = s.get("model")
            if m:
                models.add(m)

        _status = "error" if error_count > 0 else "ok"
        lines = [
            "## Trace Summary",
            f"**Name:** {data.get('trace_name', data.get('name', 'unnamed'))}",
            f"**Status:** {_status}",
            f"**Total spans:** {total_spans}",
            f"**Errors:** {error_count}",
            f"**Total latency:** {total_latency}ms",
            f"**Total tokens:** {total_tokens}",
            cost_line,
            *(
                [f"**Cost coverage:** {json.dumps(cost_coverage)}"]
                if isinstance(cost_coverage, dict)
                else []
            ),
            *(
                [f"**Cost note:** {cost_note}"]
                if isinstance(cost_note, str)
                and cost_note
                and coverage_status in ("partial", "unknown")
                else []
            ),
            f"**Models:** {', '.join(models) if models else 'none'}",
            f"**Span types:** {json.dumps(types)}",
            "",
            (
                f"**Span list (partial: first {len(spans)} of {total_spans}):**"
                if total_spans > len(spans)
                else "**Span list:**"
            ),
        ]
        for i, s in enumerate(spans):
            status_icon = "❌" if s.get("status") == "ERROR" else "✓"
            model_str = f" model={s['model']}" if s.get("model") else ""
            tokens_str = f" {s['total_tokens']}tok" if s.get("total_tokens") else ""
            lines.append(
                f"  {i + 1}. {status_icon} [{s.get('observation_type', '?')}] {s.get('name', '?')} "
                f"({s.get('latency_ms') or 0}ms{model_str}{tokens_str}) "
                f"id=`{s.get('id', '?')}`"
            )

        return ToolResult(
            content="\n".join(lines),
            data={
                "span_count": total_spans,
                "error_count": error_count,
                "total_tokens": total_tokens,
                "spans_listed": len(spans),
                "status": _status,
            },
        )

    def _search(self, spans, query, limit):
        """Search spans by name, type, status, or content."""
        if not query:
            return ToolResult.error(
                "Provide a search query (e.g., 'error', 'llm', span name)"
            )

        q = query.lower()
        matches = []
        for s in spans:
            searchable = json.dumps(s, default=str).lower()
            if q in searchable:
                matches.append(s)

        if not matches:
            return ToolResult(
                content=f"No spans matching '{query}' in span names/types/models. "
                f"Note: search only checks span summary fields (name, type, model, status), "
                f"not full input/output. Use `span_detail` to see the full content of a specific span.",
                data={"matches": 0},
            )

        lines = [f"## Search Results for '{query}' ({len(matches)} matches)\n"]
        for s in matches[:limit]:
            lines.append(self._format_span_summary(s))

        return ToolResult(content="\n".join(lines), data={"matches": len(matches)})

    def _span_field(self, text: str) -> str:
        """One field of a span as `span_detail` shows it."""
        limit = self.span_field_max_chars
        if limit is None or len(text) <= limit:
            return text
        return text[:limit] + f"\n... [truncated, {len(text)} chars total]"

    @staticmethod
    def _leaves_out(value: Any) -> bool:
        """Whether `span_detail` says nothing of a field with this value."""
        return bool(value is None or value == "" or value == 0 or value == [])

    def _span_detail(self, spans, span_id, context: ToolContext | None = None):
        """Get full details of a specific span.

        If the span data in the store is a lightweight summary (from enriched
        trace/session context), fetches the full span from the database to
        provide input, output, span_attributes, etc.
        """
        if not span_id:
            return ToolResult.error("Provide a span ID or span name")

        target = None
        for s in spans:
            if s.get("id") == span_id or s.get("name") == span_id:
                target = s
                break

        # Try partial match
        if not target:
            q = span_id.lower()
            for s in spans:
                if q in s.get("name", "").lower() or q in s.get("id", "").lower():
                    target = s
                    break

        if not target:
            return ToolResult.error(f"Span '{span_id}' not found")

        # If the span is a lightweight summary (no input/output), fetch
        # the full span from DB for detailed inspection.
        if target.get("id") and "input" not in target and "output" not in target:
            try:
                full_span = (
                    _fetch_full_span(target["id"], context=context)
                    if _has_tool_scope(context)
                    else _fetch_full_span(target["id"])
                )
                if full_span:
                    target = full_span
            except Exception as exc:  # noqa: BLE001 - Use the loaded span summary.
                logger.warning(
                    "explorer_span_summary_used", error_type=type(exc).__name__
                )

        lines = [f"## Span Detail: {target.get('name', '?')}\n"]
        for key, val in target.items():
            if self._leaves_out(val):
                continue
            val_str = (
                json.dumps(val, default=str, indent=2)
                if isinstance(val, (dict, list))
                else str(val)
            )
            lines.append(f"**{key}:** {self._span_field(val_str)}")

        return ToolResult(content="\n".join(lines), data={"span_id": target.get("id")})

    def _errors(self, spans, limit):
        """List all error spans."""
        errors = [s for s in spans if s.get("status") == "ERROR"]
        if not errors:
            return ToolResult(
                content="No error spans found in this trace.", data={"error_count": 0}
            )

        lines = [f"## Error Spans ({len(errors)} found)\n"]
        for s in errors[:limit]:
            lines.append(self._format_span_summary(s))
            if s.get("status_message"):
                lines.append(f"  **Error:** {s['status_message']}")

        return ToolResult(content="\n".join(lines), data={"error_count": len(errors)})

    def _slow_spans(self, spans, limit):
        """Find the slowest spans."""
        sorted_spans = sorted(
            spans, key=lambda s: s.get("latency_ms") or 0, reverse=True
        )

        lines = [f"## Slowest Spans (top {limit})\n"]
        for s in sorted_spans[:limit]:
            lines.append(self._format_span_summary(s))

        return ToolResult(content="\n".join(lines), data={"total_spans": len(spans)})

    def _span_tree(self, spans):
        """Show the span hierarchy."""
        # Build parent-child map
        children = {}
        roots = []
        for s in spans:
            parent = s.get("parent_span_id")
            if parent:
                children.setdefault(parent, []).append(s)
            else:
                roots.append(s)

        if not roots:
            roots = spans  # Flat list, no hierarchy

        lines = ["## Span Tree\n"]

        def _render(span, depth=0):
            indent = "  " * depth
            status = "❌" if span.get("status") == "ERROR" else "✓"
            lines.append(
                f"{indent}{status} [{span.get('observation_type', '?')}] {span.get('name', '?')} "
                f"({span.get('latency_ms') or 0}ms) id=`{span.get('id', '?')}`"
            )
            for child in children.get(span.get("id"), []):
                _render(child, depth + 1)

        for root in roots:
            _render(root)

        return ToolResult(content="\n".join(lines))

    def _filter_spans(self, spans, query, limit):
        """Filter spans by field=value criteria.

        Examples:
          observation_type=llm
          status=ERROR
          model=gpt-4o
          observation_type=guardrail
        """
        if not query or "=" not in query:
            return ToolResult.error(
                "Provide filter as field=value. Examples:\n"
                "- observation_type=llm (LLM calls)\n"
                "- observation_type=guardrail (guardrail checks)\n"
                "- observation_type=agent (agent spans)\n"
                "- observation_type=retriever (RAG retrieval)\n"
                "- status=ERROR (failed spans)\n"
                "- model=gpt-4o (specific model)"
            )

        field, value = query.split("=", 1)
        field = field.strip()
        value = value.strip().lower()

        matches = [s for s in spans if str(s.get(field, "")).lower() == value]

        if not matches:
            # Show available values for that field to help the agent
            available = sorted({str(s.get(field, "")) for s in spans if s.get(field)})
            return ToolResult(
                content=f"No spans match `{field}={value}`. "
                f"Available values for `{field}`: {', '.join(available[:15])}",
                data={"matches": 0, "available_values": available[:15]},
            )

        lines = [f"## Filtered: {field}={value} ({len(matches)} spans)\n"]
        for s in matches[:limit]:
            lines.append(self._format_span_summary(s))
            if s.get("status_message"):
                lines.append(f"  → {s['status_message'][:100]}")

        if len(matches) > limit:
            lines.append(
                f"\n... and {len(matches) - limit} more. Increase `limit` to see more."
            )

        lines.append(
            "\nUse action='span_detail' query='<span_id>' to see "
            "full input/output of a specific span."
        )

        return ToolResult(
            content="\n".join(lines),
            data={"matches": len(matches), "field": field, "value": value},
        )

    def _list_trace_spans(
        self,
        trace_id,
        limit,
        context: ToolContext | None = None,
        project_id: str | None = None,
    ):
        """Fetch spans for a specific trace from DB on demand.

        Useful when exploring session context — the agent sees trace
        summaries and drills into a specific trace to see its spans.
        ``project_id`` is the project of that session, where the context names
        one: its copy of the trace is listed.

        Data isolation: scoped by project → organization via tool or request context.
        """
        if not trace_id:
            return ToolResult.error("Provide a trace_id in `query` to list its spans.")
        try:
            from tracer.services.clickhouse.v2 import get_reader

            # Org scoping is the only authorization check between an
            # agent-supplied trace_id and the DB. If we don't have an org
            # context, refuse rather than running an unscoped query.
            org = _resolve_scope_org(context)
            if not org:
                logger.warning(
                    "_list_trace_spans called without organization context; refusing"
                )
                return ToolResult.error(
                    "Cannot list spans without an authenticated organization context."
                )

            # Read from CH 25.3 (was ObservationSpan.objects.filter(
            # trace_id=, deleted=False, project__organization=)
            # .order_by("start_time").values(...)[: limit*10]).
            # CHSpanReader.list_by_trace already filters is_deleted=0 and
            # orders by start_time, id; we hydrate to dicts in the same
            # shape Django's .values() produced so the tree-building
            # downstream is unchanged. Org-tenant scope: the read is pinned to
            # one of the caller's scoped projects (the same trace id can exist
            # in another organization or workspace, or in two of the caller's
            # projects, whose spans are not one trace), and each span's project
            # is checked again below.
            project_qs = _scoped_projects_queryset(org, context=context)
            org_project_id_list = [
                str(p) for p in project_qs.values_list("id", flat=True)
            ]
            if not org_project_id_list:
                return ToolResult(
                    content=f"No spans found for trace `{trace_id}`.",
                    data={"span_count": 0},
                )
            max_shown = limit * 10
            ch_spans_raw: list[Any] = []
            # Every span of the trace, with no content, where some are not shown.
            # A span stored twice is listed twice.
            all_spans: list[Any] = []
            with get_reader() as reader:
                held_by: str | None = None
                if project_id and str(project_id) in org_project_id_list:
                    held_by = reader.newest_trace_project(
                        str(trace_id), [str(project_id)]
                    )
                if held_by is None:
                    # The copy the trace page opens.
                    held_by = reader.newest_trace_project(
                        str(trace_id), org_project_id_list
                    )
                if held_by is not None:
                    ch_spans_raw = reader.list_by_trace(
                        str(trace_id), project_id=held_by, limit=max_shown
                    )
                    if len(ch_spans_raw) >= max_shown:
                        all_spans = reader.scalar_metrics_by_trace_ids(
                            [str(trace_id)], project_id=held_by
                        )
            if ch_spans_raw:
                project_ids = {s.project_id for s in ch_spans_raw if s.project_id}
                if project_ids:
                    matched = project_qs.filter(id__in=list(project_ids))
                    org_project_ids = {
                        str(p) for p in matched.values_list("id", flat=True)
                    }
                    ch_spans_raw = [
                        s for s in ch_spans_raw if s.project_id in org_project_ids
                    ]
            spans: list[dict[str, Any]] = []
            if ch_spans_raw:
                from tracer.services.clickhouse.v2.span_reader import CHSpanReader

                entries: list[Any] = []
                raw_spans: list[tuple[dict[str, Any], Any]] = []
                for s in ch_spans_raw:
                    full = CHSpanReader.to_django_dict(s)
                    attrs = full["span_attributes"]
                    entries.append(
                        (
                            s.project_id,
                            s.trace_id,
                            attrs,
                            full["metadata"],
                            s.resource_attrs,
                        )
                    )
                    raw_spans.append(
                        (
                            {
                                "id": s.id,
                                "name": s.name,
                                "observation_type": s.observation_type,
                                "status": s.status,
                                "status_message": s.status_message,
                                "latency_ms": s.latency_ms,
                                "model": s.model,
                                "total_tokens": s.total_tokens,
                                "cost": s.cost,
                                "parent_span_id": s.parent_span_id,
                            },
                            attrs,
                        )
                    )
                gate, keys = _explorer_trace_recording_gate(org, entries)
                spans = [
                    gate.payload(span_dict, attrs, key)
                    for (span_dict, attrs), key in zip(raw_spans, keys, strict=True)
                ]
            if not spans:
                return ToolResult(
                    content=f"No spans found for trace `{trace_id}`.",
                    data={"span_count": 0},
                )
            # Trace-wide totals come from every eligible span, not the
            # display cap, so a hidden error never reads as zero errors.
            shown = {s.id for s in ch_spans_raw}
            omitted = list({s.id: s for s in all_spans if s.id not in shown}.values())
            total_count = len(ch_spans_raw) + len(omitted)
            error_count = sum(
                1 for s in [*ch_spans_raw, *omitted] if s.status == "ERROR"
            )
            omitted_error_ids = [str(s.id) for s in omitted if s.status == "ERROR"]

            # Build a tree view
            children = {}
            roots = []
            for s in spans:
                parent = s.get("parent_span_id")
                if parent:
                    children.setdefault(parent, []).append(s)
                else:
                    roots.append(s)
            if not roots:
                roots = spans

            lines = [
                f"## Spans for trace `{trace_id}` "
                f"({total_count} spans, {error_count} errors in the whole trace)",
            ]
            if omitted:
                note = (
                    f"Showing the first {len(spans)} spans; {len(omitted)} "
                    f"omitted. The counts above include the omitted spans."
                )
                if omitted_error_ids:
                    shown_ids = ", ".join(f"`{i}`" for i in omitted_error_ids[:5])
                    note += (
                        f" {len(omitted_error_ids)} of the errors are in omitted "
                        f"spans (ids: {shown_ids}); use action='span_detail'."
                    )
                lines.append(note)
            lines.append("")

            def _render(span, depth=0):
                indent = "  " * depth
                status = "ERR" if span.get("status") == "ERROR" else "OK"
                lines.append(
                    f"{indent}- [{status}] [{span.get('observation_type', '?')}] "
                    f"**{span.get('name', '?')}** "
                    f"({span.get('latency_ms', 0)}ms"
                    f"{', ' + span['model'] if span.get('model') else ''}) "
                    f"id=`{span.get('id', '?')}`"
                )
                for child in children.get(span.get("id"), []):
                    _render(child, depth + 1)

            for root in roots:
                _render(root)

            lines.append(
                "\nUse action='span_detail' query='<span_id>' to see "
                "full input/output of a specific span."
            )

            return ToolResult(
                content="\n".join(lines),
                data={
                    "span_count": total_count,
                    "error_count": error_count,
                    "displayed_count": len(spans),
                    "omitted_count": len(omitted),
                    "trace_id": trace_id,
                },
            )
        except Exception as exc:  # noqa: BLE001 - Return a fixed tool error.
            logger.warning(
                "explorer_trace_spans_unavailable", error_type=type(exc).__name__
            )
            return ToolResult.error("Failed to fetch spans for this trace.")

    def _format_span_summary(self, s):
        """Format a single span as a summary line with ID for drill-down."""
        parts = [f"- **{s.get('name', '?')}** [{s.get('observation_type', '?')}]"]
        if s.get("model"):
            parts.append(f"model={s['model']}")
        parts.append(f"{s.get('latency_ms') or 0}ms")
        if s.get("total_tokens"):
            parts.append(f"{s['total_tokens']} tokens")
        if s.get("status") and s["status"] != "OK":
            parts.append(f"status={s['status']}")
        parts.append(f"id=`{s.get('id', '?')}`")
        return " | ".join(parts)


class JudgeTraceExplorerTool(TraceExplorerTool):
    """`explore_trace` for a v2 judge run: every value it reads comes back whole.

    A fact past the cut of one read used to be out of the judge's reach. How much
    of a result the judge reads at once is decided by the run that holds it, which
    keeps the rest behind a handle. Not registered: only the agent evaluator makes
    one, so every other caller keeps the limits above.

    What is judged is untrusted text. It can name the id of any span, trace or
    evaluation, so what the judge asks for never decides what it gets:

    - Loaded data: only that of its own run. The store is shared by all
      evaluations of a worker.
    - Stored spans, in a run without a user: only those of the project it judges.
      Any other id gets the answer of an id that does not exist. When the project
      is not known, no stored span is read.
    - A run with a user reads what that user may read.
    """

    get_max_chars = None
    span_field_max_chars = None

    def __init__(
        self,
        *,
        eval_id: str,
        project: JudgedProject | None = None,
        hide_media: Callable[[str], str] | None = None,
    ):
        self._eval_id = eval_id
        self._project = project
        self._hide_media = hide_media

    def execute(  # type: ignore[override]
        self, params: TraceExploreInput, context: ToolContext
    ) -> ToolResult:
        if params.eval_id != self._eval_id:
            return _nothing_loaded(params.eval_id)
        result = self._read(params, context)
        if self._hide_media is not None:
            # A recorded photo is longer than all a judge reads at once.
            result.content = self._hide_media(result.content)
        return result

    @staticmethod
    def _leaves_out(value: Any) -> bool:
        # An output of 0 or false is an output.
        return bool(value is None or value == "" or value == [])

    def _read(self, params: TraceExploreInput, context: ToolContext) -> ToolResult:
        if context.user is not None:
            return super().execute(params, context)
        from tfc.middleware.workspace_context import restored_workspace_context

        scope = ToolContext.unauthenticated()
        if self._project is not None:
            scope = _JudgedProjectContext(
                user=None,
                organization=self._project.organization,
                workspace=self._project.workspace,
                judged_project_id=self._project.id,
            )
        # Bound even when it is empty: a read without a scope of its own takes the
        # one it finds, and an earlier job may have left one in the worker.
        with restored_workspace_context(
            organization=scope.organization, workspace=scope.workspace
        ):
            return super().execute(params, scope)


# An object with more keys than this names the first ones and points to action='keys' for the rest.
_KEYS_NAMED = 20


def _render(value) -> str:
    """A value as `get` shows it: JSON for an object or a list, the text itself otherwise."""
    if isinstance(value, (dict, list)):
        return json.dumps(value, default=str, indent=2, ensure_ascii=False)
    return str(value)


def _key_path(path: str, key: str) -> str:
    """The path that reads ``key`` under ``path`` (the top level when empty): dotted, or in quotes when the key
    holds ".", "[", "]" or a quote."""
    if key and not any(mark in key for mark in (".", "[", "]", '"', "'")):
        return f"{path}.{key}" if path else key
    quote = "'" if '"' in key else '"'
    return f"{path}[{quote}{key}{quote}]"


def _window(value: list, low: int) -> int:
    """The end of the longest run of whole items from ``low`` whose read, rendered as `get` renders it, fits in
    one read; ``low`` + 1 when even one item does not."""
    # Every item takes at least one character of a read, so no read holds more than GET_MAX_CHARS items.
    fits, high = low + 1, min(len(value), low + GET_MAX_CHARS)
    while fits < high:
        mid = (fits + high + 1) // 2
        if len(_render(value[low:mid])) <= GET_MAX_CHARS:
            fits = mid
        else:
            high = mid - 1
    return fits


def _read_on(path: str, sliced: tuple[str, range] | None, value) -> str:
    """The reads that cover the rest of a cut value (list slices, object keys or text ranges), within any slice."""
    base, kept = sliced if sliced is not None else (path, None)
    first = kept.start if kept is not None else 0
    if isinstance(value, dict):
        keys = [str(key) for key in value]
        named = ", ".join(f"`{_key_path(path, key)}`" for key in keys[:_KEYS_NAMED])
        more = (
            f", and {len(keys) - _KEYS_NAMED} more: list them all with action='keys' query=`{path}`"
            if len(keys) > _KEYS_NAMED
            else ""
        )
        return f" This object is too long for one read: read one key at a time: {named}{more}."
    if isinstance(value, str):
        stop = first + len(value)
        reads = [
            f"`{base}[{first + GET_MAX_CHARS}:{min(first + 2 * GET_MAX_CHARS, stop)}]`"
        ]
        if first + 2 * GET_MAX_CHARS < stop:
            reads.append(f"`{base}[{first + 2 * GET_MAX_CHARS}:{stop}]` for the rest")
        return f" This text has {len(value)} characters; the first {GET_MAX_CHARS} are above: read on with {', then '.join(reads)}."
    if not isinstance(value, list):
        return ""
    reads, low = [], 0
    while low < len(value) and len(reads) < 2:
        high = _window(value, low)
        # One item too long for a read is read by its index, then by its keys or its text ranges.
        reads.append(
            f"`{base}[{first + low}]`"
            if high - low == 1
            else f"`{base}[{first + low}:{first + high}]`"
        )
        low = high
    if low < len(value):
        reads.append(f"`{base}[{first + low}:{first + len(value)}]` for the rest")
    return (
        f" This list has {len(value)} items: read it in parts: {', then '.join(reads)}."
    )


def _supplied_count(data, key: str):
    """Return a numeric aggregate supplied in ``data``, or None if absent."""
    value = data.get(key) if isinstance(data, dict) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def _extract_spans(data):
    """Extract flat list of spans from various data formats."""
    if isinstance(data, list):
        # Could be a list of spans, or a list of items that isn't spans.
        # If any entry looks like a span, treat it as a span list.
        if (
            data
            and isinstance(data[0], dict)
            and (data[0].get("observation_type") or data[0].get("span_attributes"))
        ):
            return data
        return []

    if not isinstance(data, dict):
        return []

    # Direct spans list
    spans = data.get("spans") or data.get("observation_spans") or []
    if spans:
        # Unwrap nested format
        flat = []
        for s in spans:
            if isinstance(s, dict):
                if "observationSpan" in s:
                    flat.append(s["observationSpan"])
                else:
                    flat.append(s)
        return flat

    # Single span (has span-specific fields at top level)
    if data.get("observation_type") or data.get("span_attributes"):
        return [data]

    return []


# ------------------------------------------------------------------
# Path navigation helpers for the `get` action
# ------------------------------------------------------------------


class _MissingKey(Exception):
    """Raised when a dotted path segment is missing from a dict."""


class SpanReadUnavailable(RuntimeError):
    """The full span could not be read (a read or lookup failed), which is
    not the same as a span that is not there."""


def _dict_get(obj, key: str):
    """Read `key` from a dict, raising _MissingKey with a helpful message."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        # Try camelCase <-> snake_case fallback
        alt = _camel_to_snake(key)
        if alt != key and alt in obj:
            return obj[alt]
        alt2 = _snake_to_camel(key)
        if alt2 != key and alt2 in obj:
            return obj[alt2]
        raise _MissingKey(f"key '{key}' not in dict (keys: {list(obj.keys())[:20]})")
    # Pydantic / dataclass-like objects — try attribute lookup
    if hasattr(obj, key):
        return getattr(obj, key)
    raise _MissingKey(f"cannot read key '{key}' from {type(obj).__name__}")


def _camel_to_snake(s: str) -> str:
    import re as _re

    return _re.sub(r"(?<!^)(?=[A-Z])", "_", s).lower()


def _snake_to_camel(s: str) -> str:
    parts = s.split("_")
    return parts[0] + "".join(p.title() for p in parts[1:])


def _snippet_around(blob: str, needle: str, width: int = 120) -> str:
    """Return a short substring around the first match of `needle` in `blob`."""
    idx = blob.find(needle)
    if idx == -1:
        return blob[:width]
    start = max(0, idx - width // 2)
    end = min(len(blob), idx + len(needle) + width // 2)
    return blob[start:end]


def _has_tool_scope(context: ToolContext | None) -> bool:
    return context is not None and (
        context.user is not None
        or context.organization is not None
        or context.workspace is not None
    )


def _resolve_scope_org(context: ToolContext | None):
    from tfc.middleware.workspace_context import get_current_organization

    if context is not None and context.organization is not None:
        return context.organization
    return get_current_organization()


def _scoped_projects_queryset(org, context: ToolContext | None = None):
    """Return the Project queryset visible to ``context`` (or ambient context).

    When a tool context (or ambient user with no workspace) is present, project
    scope follows ``ai_tools.tools.tracing._scope.project_scope_q``: a workspace
    narrows to that workspace's scope, while ``workspace=None`` grants
    organization scope only to an organization Admin or Owner (and no projects
    to anyone else). A judge without a user gets the one project it judges.
    Background/internal callers without a tool context or
    ambient user keep ``Project.objects.filter(organization=org)``.
    """
    from ai_tools.tools.tracing._scope import project_scope_q
    from tfc.middleware.workspace_context import (
        get_current_user,
        get_current_workspace,
    )
    from tracer.models.project import Project

    if isinstance(context, _JudgedProjectContext):
        return Project.no_workspace_objects.filter(
            id=context.judged_project_id, organization=org, deleted=False
        )

    if context is not None and _has_tool_scope(context):
        effective = ToolContext(
            user=context.user,
            organization=org,
            workspace=context.workspace,
        )
        return Project.no_workspace_objects.filter(
            project_scope_q(effective, project_prefix=""),
            deleted=False,
        )

    ambient_user = get_current_user()
    ambient_workspace = get_current_workspace()
    if ambient_user is not None and ambient_workspace is None:
        effective = ToolContext(
            user=ambient_user,
            organization=org,
            workspace=None,
        )
        return Project.no_workspace_objects.filter(
            project_scope_q(effective, project_prefix=""),
            deleted=False,
        )

    return Project.objects.filter(organization=org)


_EXPLORER_PG_SPAN_CAP = 5000
_ZERO_UUID = "00000000-0000-0000-0000-000000000000"


def _explorer_trace_recording_gate(org, span_entries, *, memo: dict | None = None):
    """Build a trace recording gate across every stored row of each span's trace.

    Evaluates ClickHouse trace evidence unconditionally (covering latest,
    superseded, deleted, and sibling span rows), PostgreSQL trace metadata,
    and bounded PostgreSQL sibling spans (at most ``_EXPLORER_PG_SPAN_CAP``
    rows, read under the recording lookup statement timeout). Fails closed
    when any trace key is missing, when the PostgreSQL sibling row bound is
    exceeded, or when an evidence read or a lookup fails or times out.
    """
    import uuid

    from django.db.utils import ProgrammingError

    from model_hub.utils.eval_playground_span_context import (
        TRACE_SPAN_EVIDENCE_WALL_MS,
    )
    from simulate.utils.recording_visibility import _bounded_lookup
    from tracer.models.observation_span import ObservationSpan
    from tracer.services import simulation_recordings as recordings
    from tracer.services.clickhouse.read_budget import ReadDeadline

    if memo is None:
        memo = {}

    keys: list[Any] = []
    unique_pairs: dict[Any, tuple[str, str]] = {}
    gate_attrs: list[dict[str, Any]] = []
    gate_keys: list[Any] = []
    gate_meta: list[Any] = []
    gate_resources: list[dict[str, Any] | None] = []

    for project_id, trace_id, attributes, metadata, resource_attrs in span_entries:
        if (
            not project_id
            or not trace_id
            or str(project_id) == _ZERO_UUID
            or str(trace_id) == _ZERO_UUID
        ):
            raise recordings.TraceEvidenceUnavailable("explorer_trace_key_missing")
        key = recordings.trace_evidence_key(project_id, trace_id)
        if key is None:
            raise recordings.TraceEvidenceUnavailable("explorer_trace_key_missing")
        keys.append(key)
        unique_pairs.setdefault(key, (str(project_id), str(trace_id)))
        gate_attrs.append(attributes if isinstance(attributes, dict) else {})
        gate_keys.append(key)
        gate_meta.append(metadata)
        gate_resources.append(recordings.recording_resource_marks(resource_attrs))

    unique_keys = list(unique_pairs.keys())
    for key, (proj_id, tr_id) in unique_pairs.items():
        gate_attrs.append({})
        gate_keys.append(key)
        gate_meta.append(recordings.trace_row_metadata(tr_id, proj_id))
        gate_resources.append(None)

    project_uuids: list[uuid.UUID] = []
    trace_uuids: list[uuid.UUID] = []
    for proj_id, tr_id in unique_pairs.values():
        try:
            project_uuids.append(uuid.UUID(proj_id))
            trace_uuids.append(uuid.UUID(tr_id))
        except (TypeError, ValueError):
            continue

    pg_rows: list[Any] = []
    if project_uuids and trace_uuids:
        row_cap = _EXPLORER_PG_SPAN_CAP
        # Bounded as every recording lookup is: read-only, in a transaction
        # (or savepoint) of its own, under its own statement timeout.
        with recordings.recording_lookups():
            try:
                with _bounded_lookup():
                    pg_rows = list(
                        ObservationSpan.no_workspace_objects.filter(
                            project_id__in=project_uuids,
                            trace_id__in=trace_uuids,
                        ).values_list(
                            "project_id",
                            "trace_id",
                            "span_attributes",
                            "metadata",
                            "resource_attributes",
                        )[: row_cap + 1]
                    )
            except ProgrammingError:
                pg_rows = []
        if len(pg_rows) > row_cap:
            raise recordings.TraceEvidenceUnavailable("explorer_pg_span_cap_exceeded")

    for pg_proj_id, pg_trace_id, pg_attrs, pg_meta, pg_res in pg_rows:
        pg_key = recordings.trace_evidence_key(pg_proj_id, pg_trace_id)
        if pg_key not in unique_pairs:
            continue
        gate_attrs.append(dict(pg_attrs) if isinstance(pg_attrs, dict) else {})
        gate_keys.append(pg_key)
        gate_meta.append(pg_meta)
        gate_resources.append(recordings.recording_resource_marks(pg_res))

    evidence = recordings.read_trace_evidence(
        unique_keys,
        execute=recordings.evidence_execute,
        deadline=ReadDeadline.start(TRACE_SPAN_EVIDENCE_WALL_MS),
        memo=memo,
    )
    gate = recordings.TracePageRecordingGate(
        org,
        gate_attrs,
        gate_keys,
        span_metadata=gate_meta,
        span_resources=gate_resources,
        evidence=evidence,
        memo=memo,
    )
    return gate, keys


def _fetch_full_span(
    span_id: str,
    *,
    raise_unavailable: bool = False,
    context: ToolContext | None = None,
) -> dict | None:
    """Fetch full span details from DB for on-demand drill-down.

    Called when the agent requests span_detail on a lightweight summary
    (from enriched trace/session context that only has id/name/status/latency).
    Returns a rich dict matching the format of _build_span_context().

    Data isolation: scoped by project → organization via tool or request context.
    Org scoping is mandatory — if no org is in context (e.g. background worker
    without the workspace middleware), the call refuses rather than running
    an unscoped query against an LLM-supplied span_id.

    The span is served as its whole trace is: every stored row of the trace
    (ClickHouse evidence, PostgreSQL trace metadata, and bounded sibling
    spans) is checked unconditionally; a withheld trace serves the span with
    no URL at all. A read or lookup that fails serves no span: None, or,
    with raise_unavailable, SpanReadUnavailable, so that a caller can
    tell it from a span that is not there.
    """
    try:
        from tracer.services.clickhouse.v2 import get_reader

        org = _resolve_scope_org(context)
        if not org:
            logger.warning(
                "_fetch_full_span called without organization context; refusing"
            )
            return None

        # CH read replaces ObservationSpan.objects.filter(id=, deleted=False,
        # project__organization=org).first(). The read is pinned to the caller's
        # scoped projects (the same span id can exist in another organization
        # or workspace), and the span's project is checked again below.
        from tracer.services.clickhouse.v2.span_reader import CHSpanReader

        project_qs = _scoped_projects_queryset(org, context=context)
        org_project_ids = [str(p) for p in project_qs.values_list("id", flat=True)]
        if not org_project_ids:
            return None
        with get_reader() as reader:
            span = reader.get(str(span_id), project_ids=org_project_ids)
        if not span:
            return None
        if not project_qs.filter(id=span.project_id).exists():
            return None

        # Build the same shape this function used to emit. The dict the
        # caller expects looks like Django ORM .__dict__-ish but with
        # parsed JSON for metadata/tags/span_attributes. CHSpanReader.
        # to_django_dict() already does that mapping; we read out the
        # subset this function exposes.
        full = CHSpanReader.to_django_dict(span)
        attributes = full["span_attributes"]
        gate, [key] = _explorer_trace_recording_gate(
            org,
            [
                (
                    span.project_id,
                    span.trace_id,
                    attributes,
                    full["metadata"],
                    span.resource_attrs,
                )
            ],
        )
        full = gate.payload(full, attributes, key)
        result = {
            "id": full["id"],
            "trace_id": full["trace"],
            "name": full["name"],
            "observation_type": full["observation_type"],
            "input": full["input"],
            "output": full["output"],
            "status": full["status"],
            "status_message": full["status_message"],
            "model": full["model"],
            "provider": full["provider"],
            "start_time": full["start_time"],
            "end_time": full["end_time"],
            "latency_ms": full["latency_ms"],
            "cost": float(full["cost"]) if full["cost"] is not None else None,
            "prompt_tokens": full["prompt_tokens"],
            "completion_tokens": full["completion_tokens"],
            "total_tokens": full["total_tokens"],
            "metadata": full["metadata"] or {},
            "tags": full["tags"] or [],
            "parent_span_id": full["parent_span_id"],
            "span_attributes": full["span_attributes"] or {},
        }
        return result
    except Exception as exc:  # noqa: BLE001 - no span is served on any failure
        logger.warning("explorer_full_span_unavailable", error_type=type(exc).__name__)
        if raise_unavailable:
            # A read that fails is not a span that is missing: the caller
            # answers unavailable, not "not found".
            raise SpanReadUnavailable("span read failed") from exc
        return None
