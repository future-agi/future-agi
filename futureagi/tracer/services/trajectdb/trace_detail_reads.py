"""Everything the trace page shows of one trace, or a refusal.

``read_trace_detail`` reads the live spans of a trace, then its evals and
annotations, under one deadline. It never returns a part of a trace: a read that
ran out of time, or a trace with more spans than the page takes, raises
``TraceDetailReadUnavailable``. Evals and annotations are extras: when the server
refuses their statement they are marked unavailable instead.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, NamedTuple

import structlog

from tracer.services.read_deadlines.read_deadline import (
    ReadDeadline,
    ReadDeadlineExceeded,
)
from tracer.services.trajectdb.consistency import mirror_target
from tracer.services.trajectdb.errors import (
    TrajectDbError,
    TrajectDbQueryError,
    is_read_budget_error,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import (
    SPAN_FIELDS,
    SpanReadScope,
    SpanScalarMetrics,
    TrajectDbSpan,
    TrajectDbSpanReader,
    billable_spans,
    from_ns,
)
from tracer.services.trajectdb.writers.adapter import epoch_ns
from tracer.services.trajectdb.writers.tags import (
    build_saved_tags_query,
    saved_tags_from_rows,
)

logger = structlog.get_logger(__name__)

EVAL_TABLE = mirror_target("tracer_eval_logger")
SCORE_TABLE = mirror_target("model_hub_score")

MAX_ACCESSIBLE_PROJECTS = 4096
MAX_TRACE_DETAIL_EVAL_CONFIGS = 4096
MAX_TRACE_DETAIL_ANNOTATION_LABELS = 4096
TRACE_DETAIL_DEADLINE_MS = 9_500
_MAX_SPANS = 1_000
_MAX_EVAL_ROWS = 5_000
_MAX_ANNOTATION_ROWS = 5_000

# Mirrored Postgres rows: a soft-deleted one is an ordinary row.
_NOT_DELETED = "(NOT ifNull(deleted, false))"


class TraceDetailReadUnavailable(RuntimeError):
    """The read could not be completed. ``code`` says why."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class TraceDetailNotFound(LookupError):
    """The projects of the caller hold no such live trace."""


@dataclass(frozen=True)
class PhysicalSpanIdentity:
    """One stored span and the time it started."""

    project_id: str
    trace_id: str
    span_id: str
    start_time: datetime

    @property
    def start_us(self) -> int:
        value = self.start_time
        return epoch_ns(value if value.tzinfo else value.replace(tzinfo=UTC)) // 1000


@dataclass(frozen=True)
class TraceDetailRead:
    project_id: str
    spans: tuple[dict[str, Any], ...]
    eval_config_ids: tuple[str, ...]
    evals: tuple[dict[str, Any], ...]
    annotations: tuple[dict[str, Any], ...]
    query_count: int
    elapsed_ms: float
    eval_unavailable: bool = False
    annotation_unavailable: bool = False
    # {span id: the simulation marks of its resource}, for the recording gate.
    resource_json_by_span: dict[str, str] = field(default_factory=dict)
    # TrajectDB returns every stored row, so none is ever left out.
    has_unserved_span_rows: bool = False


class DetailReader(TrajectDbSpanReader):
    """A reader under one deadline that turns a failure into
    ``TraceDetailReadUnavailable`` and counts its statements."""

    def __init__(
        self, analytics: TrajectDbQueryService | None, deadline_ms: int
    ) -> None:
        if deadline_ms <= 0:
            raise TraceDetailReadUnavailable("deadline_exceeded")
        super().__init__(
            (analytics or TrajectDbQueryService()).client,
            deadline=ReadDeadline.start(deadline_ms),
        )
        self.query_count = 0

    def query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: ReadDeadline | None = None,
    ) -> list[tuple[Any, ...]]:
        try:
            rows = super().query(sql, params, deadline=deadline)
        except (TrajectDbError, ReadDeadlineExceeded) as error:
            code = (
                "read_budget_exceeded"
                if is_read_budget_error(error)
                else "query_refused"
                if isinstance(error, TrajectDbQueryError)
                else "query_failed"
            )
            raise TraceDetailReadUnavailable(code) from error
        self.query_count += 1
        return rows


def detail_scope(project_ids: Iterable[Any]) -> SpanReadScope:
    projects = tuple(dict.fromkeys(str(value) for value in project_ids if value))
    if len(projects) > MAX_ACCESSIBLE_PROJECTS:
        raise TraceDetailReadUnavailable("project_scope_too_large")
    return SpanReadScope.of(project_ids=projects)


_SPAN_KEYS = (
    "project_id",
    "id",
    "trace_id",
    "parent_span_id",
    "name",
    "observation_type",
    "start_time",
    "end_time",
    "input",
    "output",
    "model",
    "latency_ms",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "status",
    "status_message",
    "tags",
    "span_events",
    "provider",
    "project_version_id",
    "custom_eval_config_id",
    "trace_session_id",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
)


def detail_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A decoded span under the names the trace page uses."""
    return {
        **{key: row[key] for key in _SPAN_KEYS},
        "span_attributes": row["attributes_extra"],
        "metadata_json": row["metadata"],
    }


def _unique(values: Iterable[Any] | None) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values or () if value))


_EVAL_COLUMNS = {
    "span_id": "observation_span_id",
    "eval_config_id": "custom_eval_config_id",
    "output_float": "output_float",
    "output_bool": "output_bool",
    "output_str": "output_str",
    "output_str_list": "output_str_list",
    "eval_explanation": "eval_explanation",
    "error": "error",
    "error_message": "error_message",
    "status": "status",
    "skipped_reason": "skipped_reason",
    "created_at": "created_at",
    "target_type": "target_type",
    "log_id": "id",
}


def _read_evals(
    reader: TrajectDbSpanReader,
    trace_id: str,
    span_ids: set[str],
    config_ids: list[str],
) -> list[dict[str, Any]]:
    """The trace's evals by these configs, by span and config. The eval table
    has no project: ``config_ids`` must be those the project may show."""
    rows = reader.query(
        f"SELECT {', '.join(_EVAL_COLUMNS.values())} FROM {EVAL_TABLE} "  # noqa: S608
        "WHERE trace_id = {trace_id:String} "
        "AND custom_eval_config_id IN {config_ids:Array(String)} "
        f"AND {_NOT_DELETED} LIMIT {_MAX_EVAL_ROWS + 1}",
        {"trace_id": trace_id, "config_ids": config_ids},
    )
    if len(rows) > _MAX_EVAL_ROWS:
        raise TraceDetailReadUnavailable("eval_limit_exceeded")
    evals = []
    for values in rows:
        row = dict(zip(_EVAL_COLUMNS, values, strict=True))
        if row["span_id"] in span_ids:
            row["error"] = bool(row["error"])
            row["created_at"] = from_ns(row["created_at"])
            evals.append(row)
    evals.sort(key=lambda row: (row["span_id"], row["eval_config_id"], row["log_id"]))
    return evals


class UnstampedScores(NamedTuple):
    """Whose scores without a project may be shown: those of this organization.
    ``project_ids`` are all its projects, since a score is shown only when one
    of them alone holds what was scored."""

    organization_id: str
    project_ids: tuple[str, ...]


def _read_unstamped_annotations(
    reader: TrajectDbSpanReader,
    project_id: str,
    trace_id: str,
    span_ids: set[str],
    label_ids: list[str] | None,
    scope: UnstampedScores,
) -> list[tuple[Any, ...]]:
    """The trace's scores that name no project, as ``_read_annotations`` reads
    them. The rule is that of the trace list (``trace_view_helpers``): of the
    organization's projects this one alone holds the span."""
    params: dict[str, Any] = {
        "organization_id": scope.organization_id,
        "trace_id": trace_id,
        "span_ids": sorted(span_ids),
    }
    labels = ""
    if label_ids is not None:
        labels = "AND label_id IN {label_ids:Array(String)} "
        params["label_ids"] = label_ids
    rows = reader.query(
        "SELECT observation_span_id, label_id, value, id, ifNull(trace_id, '') "  # noqa: S608
        f"FROM {SCORE_TABLE} WHERE ifNull(tracer_project_id, '') = '' "
        "AND organization_id = {organization_id:String} "
        "AND observation_span_id IN {span_ids:Array(String)} "
        f"AND ifNull(trace_id, '') IN ('', {{trace_id:String}}) {labels}"
        f"AND {_NOT_DELETED} LIMIT {_MAX_ANNOTATION_ROWS + 1}",
        params,
    )
    if not rows:
        return []
    holders: dict[str, set[tuple[str, str]]] = {}
    for project, trace, span in reader.query(
        "SELECT project_id, trace_id, span_id FROM spans "
        "WHERE project_id IN {project_ids:Array(String)} AND is_deleted = 0 "
        "AND span_id IN {span_ids:Array(String)}",
        {
            "project_ids": list(scope.project_ids),
            "span_ids": sorted({row[0] for row in rows}),
        },
    ):
        holders.setdefault(span, set()).add((project, trace))
    return [
        row[:4]
        for row in rows
        if {p for p, trace in holders.get(row[0], ()) if row[4] in ("", trace)}
        == {project_id}
    ]


def _read_annotations(
    reader: TrajectDbSpanReader,
    project_id: str,
    trace_id: str,
    span_ids: set[str],
    label_ids: list[str] | None,
    unstamped: UnstampedScores | None = None,
) -> list[dict[str, Any]]:
    """``{span_id, label_id, value}`` of the trace's scores, by span and label.
    One that names no project is shown only with ``unstamped``."""
    if label_ids is not None and len(label_ids) > MAX_TRACE_DETAIL_ANNOTATION_LABELS:
        label_ids = None
    params: dict[str, Any] = {"project_id": project_id, "trace_id": trace_id}
    labels = ""
    if label_ids is not None:
        labels = "AND label_id IN {label_ids:Array(String)} "
        params["label_ids"] = label_ids
    rows = reader.query(
        f"SELECT observation_span_id, label_id, value, id FROM {SCORE_TABLE} "  # noqa: S608
        "WHERE tracer_project_id = {project_id:String} "
        f"AND trace_id = {{trace_id:String}} {labels}"
        f"AND {_NOT_DELETED} LIMIT {_MAX_ANNOTATION_ROWS + 1}",
        params,
    )
    if unstamped is not None and span_ids:
        rows += _read_unstamped_annotations(
            reader, project_id, trace_id, span_ids, label_ids, unstamped
        )
    if len(rows) > _MAX_ANNOTATION_ROWS:
        raise TraceDetailReadUnavailable("annotation_limit_exceeded")
    rows = sorted(
        (row for row in rows if row[0] in span_ids),
        key=lambda row: (row[0], str(row[1]), str(row[3])),
    )
    return [
        {"span_id": span_id, "label_id": str(label_id), "value": value}
        for span_id, label_id, value, _ in rows
    ]


def read_trace_detail(
    *,
    analytics: TrajectDbQueryService | None = None,
    project_ids: list[str],
    trace_id: str,
    eval_config_ids_resolver: Callable[[str], Iterable[str]] | None = None,
    annotation_label_ids_resolver: (
        Callable[[str], Iterable[str] | None] | None
    ) = None,
    unstamped_scores_resolver: Callable[[str], UnstampedScores | None] | None = None,
    include_annotations: bool = True,
    deadline_ms: int = TRACE_DETAIL_DEADLINE_MS,
) -> TraceDetailRead:
    """The trace as one of ``project_ids`` holds it: of several copies, the one
    written last.

    The resolvers get that project's id and return the eval configs and the
    labels it may show. Without an eval resolver no eval is read; a label
    resolver that returns None allows every label. ``unstamped_scores_resolver``
    says whose scores that name no project are shown; without it none are.
    """
    scope = detail_scope(project_ids)
    if scope.empty:
        raise TraceDetailNotFound
    reader = DetailReader(analytics, deadline_ms)
    return _read_detail(
        reader,
        scope,
        str(trace_id),
        eval_config_ids_resolver,
        annotation_label_ids_resolver,
        unstamped_scores_resolver,
        include_annotations,
    )


def _read_detail(
    reader: DetailReader,
    scope: SpanReadScope,
    trace_id: str,
    eval_config_ids_resolver: Callable[[str], Iterable[str]] | None,
    annotation_label_ids_resolver: Callable[[str], Iterable[str] | None] | None,
    unstamped_scores_resolver: Callable[[str], UnstampedScores | None] | None,
    include_annotations: bool,
) -> TraceDetailRead:
    from tracer.services.simulation_recordings import recording_resource_marks

    index = reader.index(scope, "trace_id", [trace_id], fields=["version_ns"])
    if not index:
        raise TraceDetailNotFound
    project_id = reader.newest_projects(index, key="trace_id")[trace_id]
    index = [row for row in index if row["project_id"] == project_id]
    if len(index) > _MAX_SPANS:
        raise TraceDetailReadUnavailable("span_limit_exceeded")
    rows = reader.load(SpanReadScope.of(project_id=project_id), index, SPAN_FIELDS)
    rows.sort(key=lambda row: (row["start_time"], row["id"]))
    marks = {
        row["id"]: json.dumps(found, separators=(",", ":"))
        for row in rows
        if (found := recording_resource_marks(row["resource_attrs"])) is not None
    }
    span_ids = {row["id"] for row in rows}

    config_ids = _unique(
        eval_config_ids_resolver(project_id) if eval_config_ids_resolver else ()
    )
    if len(config_ids) > MAX_TRACE_DETAIL_EVAL_CONFIGS:
        raise TraceDetailReadUnavailable("eval_config_scope_too_large")
    evals: list[dict[str, Any]] = []
    annotations: list[dict[str, Any]] = []
    unavailable = {"evals": False, "annotations": False}
    if config_ids:
        with _optional("evals", unavailable, trace_id):
            evals = _read_evals(reader, trace_id, span_ids, config_ids)
    if include_annotations:
        allowed = (
            annotation_label_ids_resolver(project_id)
            if annotation_label_ids_resolver
            else None
        )
        labels = None if allowed is None else _unique(allowed)
        if labels is None or labels:
            with _optional("annotations", unavailable, trace_id):
                unstamped = (
                    unstamped_scores_resolver(project_id)
                    if unstamped_scores_resolver
                    else None
                )
                annotations = _read_annotations(
                    reader, project_id, trace_id, span_ids, labels, unstamped
                )
    deadline = reader.deadline
    return TraceDetailRead(
        project_id=project_id,
        spans=tuple(detail_row(row) for row in rows),
        eval_config_ids=tuple(config_ids),
        evals=tuple(evals),
        annotations=tuple(annotations),
        query_count=reader.query_count,
        elapsed_ms=deadline.elapsed_ms() if deadline else 0.0,
        eval_unavailable=unavailable["evals"],
        annotation_unavailable=unavailable["annotations"],
        resource_json_by_span=marks,
    )


class _optional:
    """Marks an extra unavailable when the server refuses its statement. A
    deadline, a limit or a lost server still fails the page."""

    def __init__(self, what: str, unavailable: dict[str, bool], trace_id: str) -> None:
        self._what = what
        self._unavailable = unavailable
        self._trace_id = trace_id

    def __enter__(self) -> None:
        return None

    def __exit__(self, _type: Any, error: BaseException | None, _tb: Any) -> bool:
        if (
            not isinstance(error, TraceDetailReadUnavailable)
            or error.code != "query_refused"
        ):
            return False
        self._unavailable[self._what] = True
        logger.warning(
            "trace_detail_extra_unavailable", what=self._what, trace_id=self._trace_id
        )
        return True


def read_span_detail(
    *,
    analytics: TrajectDbQueryService | None = None,
    project_ids: list[str],
    span_id: str,
    eval_config_ids_resolver: Callable[[str], Iterable[str]] | None = None,
    annotation_label_ids_resolver: (
        Callable[[str], Iterable[str] | None] | None
    ) = None,
    unstamped_scores_resolver: Callable[[str], UnstampedScores | None] | None = None,
    include_annotations: bool = True,
    deadline_ms: int = TRACE_DETAIL_DEADLINE_MS,
) -> TraceDetailRead:
    """``read_trace_detail`` of the trace that holds a span: of several copies
    of the span, the one written last."""
    scope = detail_scope(project_ids)
    if scope.empty:
        raise TraceDetailNotFound
    reader = DetailReader(analytics, deadline_ms)
    copies = reader.index(scope, "span_id", [str(span_id)], fields=["version_ns"])
    if not copies:
        raise TraceDetailNotFound
    held = max(
        copies,
        key=lambda row: (row["version_ns"], row["project_id"], row["trace_id"]),
    )
    return _read_detail(
        reader,
        SpanReadScope.of(project_id=held["project_id"]),
        held["trace_id"],
        eval_config_ids_resolver,
        annotation_label_ids_resolver,
        unstamped_scores_resolver,
        include_annotations,
    )


def read_saved_tags(
    *,
    analytics: TrajectDbQueryService | None = None,
    project_id: str,
    entity_type: str,
    entity_ids: Iterable[str],
) -> dict[str, list[str | dict[str, str]]]:
    """``{span or trace id: tags}`` edited in the app. An id without an edit is
    absent, and so is every id when the read fails: the page then shows the
    ingested tags."""
    ids = _unique(entity_ids)
    if not ids:
        return {}
    sql, params = build_saved_tags_query(
        project_id=project_id, entity_type=entity_type, entity_ids=ids
    )
    try:
        rows = DetailReader(analytics, TRACE_DETAIL_DEADLINE_MS).query(sql, params)
    except TraceDetailReadUnavailable as error:
        logger.warning(
            "trace_detail_saved_tags_unavailable",
            entity_type=entity_type,
            error_code=error.code,
        )
        return {}
    return saved_tags_from_rows(rows)


def _loop_breaks(parents: Mapping[str, str]) -> set[str]:
    """One span of each loop of parent links. Shown at the top level it breaks
    the loop, whose spans no root would reach."""
    breaks: set[str] = set()
    done: set[str] = set()
    for start in parents:
        path: set[str] = set()
        span_id = start
        while span_id in parents and span_id not in done and span_id not in path:
            path.add(span_id)
            span_id = parents[span_id]
        if span_id in path:
            breaks.add(span_id)
        done |= path
    return breaks


def trace_summary_from_spans(
    spans: Sequence[TrajectDbSpan | SpanScalarMetrics],
) -> dict[str, Any] | None:
    """The totals the trace drawer shows, from all spans of a trace.

    ``total_duration_ms`` is the longest span at the top level: a root, one whose
    parent is not in ``spans``, or one that breaks a loop of parents. None when a
    span id appears twice: the tree would be a guess.
    """
    if len({span.id for span in spans}) != len(spans):
        return None
    parents = {span.id: span.parent_span_id or "" for span in spans}
    breaks = _loop_breaks(parents)
    rows = []
    for span in spans:
        attrs = getattr(span, "attrs_string", None) or {}
        parent = parents[span.id]
        rows.append(
            {
                "id": span.id,
                "parent_span_id": parent
                if parent in parents and span.id not in breaks
                else "",
                "name": span.name,
                "kind": "LLM" if span.observation_type == "llm" else "",
                "type": span.observation_type,
                "status": span.status,
                "latency_ms": span.latency_ms or 0,
                "cost": span.cost,
                "total_tokens": span.total_tokens or 0,
                "prompt_tokens": getattr(span, "prompt_tokens", 0) or 0,
                "completion_tokens": getattr(span, "completion_tokens", 0) or 0,
                "operation": attrs.get("gen_ai.operation.name", ""),
                "contribution": attrs.get("fi.usage.contribution", ""),
                "usage_scope": attrs.get("fi.usage.scope", ""),
            }
        )
    counted, unknown = billable_spans(rows)
    return {
        "total_spans": len(rows),
        "total_duration_ms": max(
            (row["latency_ms"] for row in rows if not row["parent_span_id"]), default=0
        ),
        "total_tokens": sum(row["total_tokens"] for row in counted),
        "total_prompt_tokens": sum(row["prompt_tokens"] for row in counted),
        "total_completion_tokens": sum(row["completion_tokens"] for row in counted),
        "total_cost": None
        if unknown
        else math.fsum(row["cost"] or 0.0 for row in counted),
        "error_count": sum(row["status"] == "ERROR" for row in rows),
        "span_type_counts": dict(Counter(row["type"] for row in rows)),
    }


def without_quoted_recordings(value: Any, urls: frozenset) -> Any:
    """A copy of ``value`` with each of ``urls`` cut out of every string in it,
    for text that quotes a recording: an eval's explanation, a note."""
    from simulate.utils.recording_visibility import text_without_recordings

    if isinstance(value, str):
        return text_without_recordings(value, urls)
    if not isinstance(value, (dict, list, tuple)):
        return value
    root: Any = {} if isinstance(value, dict) else []
    # A stack, not recursion: a sender chooses how deep the value is.
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, child in items:
            if isinstance(child, (dict, list, tuple)):
                copy: Any = {} if isinstance(child, dict) else []
                stack.append((child, copy))
            elif isinstance(child, str):
                copy = text_without_recordings(child, urls)
            else:
                copy = child
            if isinstance(target, dict):
                target[key] = copy
            else:
                target.append(copy)
    return root


__all__ = [
    "MAX_ACCESSIBLE_PROJECTS",
    "MAX_TRACE_DETAIL_ANNOTATION_LABELS",
    "MAX_TRACE_DETAIL_EVAL_CONFIGS",
    "TRACE_DETAIL_DEADLINE_MS",
    "DetailReader",
    "PhysicalSpanIdentity",
    "TraceDetailNotFound",
    "TraceDetailRead",
    "TraceDetailReadUnavailable",
    "UnstampedScores",
    "detail_row",
    "detail_scope",
    "read_saved_tags",
    "read_span_detail",
    "read_trace_detail",
    "trace_summary_from_spans",
    "without_quoted_recordings",
]
