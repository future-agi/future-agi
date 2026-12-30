"""Which values that hold a URL a picker, a detail or a chart label may show.

Every surface that lists span values decides one that holds a URL by the traces
it comes from, with the evidence read that decides a trace page
(``tracer.services.simulation_recordings``):

* a value with no URL is served as read and costs nothing;
* a value with a URL is matched to at most ``DEFAULT_URL_SOURCE_TRACES`` recent
  traces of the projects, and served when at least one keeps its recordings;
* it is ``withheld`` when all of them are withheld;
* it is ``omitted`` when no trace holds it, or a read failed. Never served, and
  the caller keeps its other values. ``errored`` says a read failed or ran out
  of time, so a retry may serve the value.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.read_deadlines.read_deadline import (
    ReadDeadline,
    ReadDeadlineExceeded,
)
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.span_reader import batches, to_ns

if TYPE_CHECKING:
    from tracer.services.simulation_recordings import EvidenceExecute, TraceKey

logger = structlog.get_logger(__name__)

DEFAULT_URL_SOURCE_TRACES: int = 16
DEFAULT_URL_VERDICT_WALL_MS: int = 5_000
_VALUES_PER_STATEMENT = 200
# A window whose one statement ran out of time or memory is read again in
# slices of this width, newest first.
_URL_SOURCE_SLICE: timedelta = timedelta(hours=24)
# How much of the time left the statement over the whole window may take, and
# then the walk over its slices.
_URL_SLICE_WALK_SHARE: float = 0.5
_WINDOW_OVERRUN = "url_window_overrun"


@dataclass(frozen=True, slots=True)
class UrlValueVerdicts:
    """What became of each value that was asked about."""

    served: frozenset[str]
    withheld: frozenset[str]
    omitted: frozenset[str]
    errored: bool = False

    @property
    def complete(self) -> bool:
        return not self.omitted


def value_holds_a_url(value: Any) -> bool:
    """Whether strict mode, the rule a withheld trace is served by, would change
    ``value``. Looks inside lists and objects."""
    from tracer.services.simulation_recordings import strict_mode_value

    if isinstance(value, str):
        if not any(token in value for token in ("://", "%", "\\")):
            return False
        return bool(strict_mode_value(value) != value)
    if isinstance(value, Mapping):
        return any(
            value_holds_a_url(key) or value_holds_a_url(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(value_holds_a_url(item) for item in value)
    return False


def is_read_overrun(exc: BaseException) -> bool:
    """Whether a smaller statement could succeed: this one ran out of time or
    memory, or its answer was too long."""
    if isinstance(exc, ReadDeadlineExceeded):
        return True
    return isinstance(exc, TrajectDbError) and (
        exc.code == 241 or exc.error_class == "payload_too_large"
    )


def withheld_traces(
    sources: Mapping[str, Sequence[TraceKey]],
    *,
    attribute_key: str | None,
    organization: Any,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    memo: dict[Any, Any],
    value_to_attribute: Mapping[str, Any] | None = None,
    keys_sink: set[TraceKey] | None = None,
) -> set[TraceKey]:
    """Which source traces of these values are served without recordings.

    Evidence is read where the organization has a simulation call or is unknown,
    a value names a call, or a trace carries a simulation mark. With
    ``keys_sink`` it is not read: the traces are added to it and all withheld,
    for a caller that reads the evidence of several lists at once.
    """
    from tracer.services import simulation_recordings as recordings

    pairs = [(value, key) for value, keys in sources.items() for key in keys]
    if not pairs:
        return set()
    as_attribute = value_to_attribute or {}
    rows: list[dict[str, Any]] = [
        {} if attribute_key is None else {attribute_key: as_attribute.get(value, value)}
        for value, _ in pairs
    ]
    keys = [key for _, key in pairs]
    traces = list(dict.fromkeys(keys))
    evidence = None
    if recordings.spans_may_link_a_call(
        organization, [(row, None) for row in rows], memo
    ) or recordings.read_resource_marked_traces(
        traces, execute=execute, deadline=deadline
    ):
        if keys_sink is not None:
            keys_sink.update(traces)
            return set(traces)
        evidence = recordings.read_trace_evidence(
            traces, execute=execute, deadline=deadline, memo=memo
        )
    gate = recordings.TracePageRecordingGate(
        organization, rows, keys, evidence=evidence, memo=memo
    )
    return {key for key in traces if gate.withholds_trace(key)}


def _source_sql(value_sql: str, held_sql: str, tags: bool, bounds: str) -> str:
    # The list of values is matched on the tag itself, so the array is joined in
    # a derived table. ``spans`` gets no alias: with one, TrajectDB 1.14.2 reads
    # every span whole (2 s where 10 ms do).
    if tags:
        source = (
            "(SELECT arrayJoin(tags) AS sv_tag, project_id, trace_id, start_ns "
            "FROM spans WHERE project_id IN {sv_projects:Array(String)} "
            f"AND is_deleted = 0{bounds})"
        )
        value, where = "sv_tag", "sv_tag IN {sv_values:Array(String)}"
    else:
        source, value = "spans", value_sql
        where = (
            "project_id IN {sv_projects:Array(String)} AND is_deleted = 0"
            f"{bounds} AND {held_sql or '1 = 1'} "
            f"AND {value_sql} IN {{sv_values:Array(String)}}"
        )
    return (
        f"SELECT {value} AS sv_value, project_id AS sv_project_id, "  # noqa: S608
        "trace_id AS sv_trace_id, max(start_ns) AS sv_last "
        f"FROM {source} WHERE {where} "
        "GROUP BY sv_value, sv_project_id, sv_trace_id "
        "ORDER BY sv_value, sv_last DESC, sv_project_id, sv_trace_id "
        "LIMIT {sv_limit:UInt32} BY sv_value"
    )


def _source_traces(
    values: Sequence[str],
    *,
    projects: Sequence[str],
    value_sql: str,
    held_sql: str,
    attribute_key: str | None,
    window: tuple[datetime | None, datetime | None],
    tags: bool,
    limit: int,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
) -> dict[str, list[TraceKey]]:
    """The newest traces that hold each value, at most ``limit`` of each."""
    from tracer.services import simulation_recordings as recordings

    start, end = window
    params: dict[str, Any] = {"sv_projects": list(projects), "sv_limit": limit}
    bounds = ""
    if start is not None:
        bounds += " AND start_ns >= {sv_from:Int64}"
        params["sv_from"] = to_ns(start)
    if end is not None:
        bounds += " AND start_ns <= {sv_to:Int64}"
        params["sv_to"] = to_ns(end)
    if attribute_key is not None and "sv_key" in value_sql + held_sql:
        params["sv_key"] = attribute_key
    sql = _source_sql(value_sql, held_sql, tags, bounds)
    wanted = set(values)
    found: dict[str, list[TraceKey]] = {}
    for batch in batches(list(values), _VALUES_PER_STATEMENT):
        for row in execute(
            sql,
            {**params, "sv_values": batch},
            {"max_result_bytes": recordings.EVIDENCE_MAX_RESULT_BYTES},
            int(deadline.remaining_ms()),
        ):
            if row["sv_value"] in wanted:
                found.setdefault(row["sv_value"], []).append(
                    recordings.trace_evidence_key(
                        row["sv_project_id"], row["sv_trace_id"]
                    )
                )
    return found


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _window_slices(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Disjoint slices of ``[start, end]``, both ends included, newest first."""
    first, upper = _aware(start), _aware(end)
    slices: list[tuple[datetime, datetime]] = []
    while True:
        lower = max(first, upper - _URL_SOURCE_SLICE)
        slices.append((lower, upper))
        if lower <= first:
            return slices
        upper = lower - timedelta(microseconds=1)


def decide_url_values(
    values: Sequence[str],
    *,
    project_ids: Sequence[str],
    value_sql: str = "",
    held_sql: str = "",
    attribute_key: str | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    widen_on_miss: bool = False,
    use_tag_array: bool = False,
    organization: Any = None,
    deadline: ReadDeadline | None = None,
    trace_execute: EvidenceExecute | None = None,
    memo: dict[Any, Any] | None = None,
    source_trace_limit: int = DEFAULT_URL_SOURCE_TRACES,
    value_to_attribute: Mapping[str, Any] | None = None,
    slice_window: bool = False,
    lookup_index: int = 0,
    lookup_count: int = 1,
    keys_sink: set[TraceKey] | None = None,
) -> UrlValueVerdicts:
    """Decide each of ``values`` by the traces that hold it.

    ``value_sql`` reads the value from ``spans`` and ``held_sql`` says a span holds
    one. Both are fixed SQL of the caller; the key of an attribute is the
    parameter ``{sv_key:String}``. ``use_tag_array`` reads the span's tags
    instead.

    ``widen_on_miss`` looks for a value the window does not hold at any time.
    ``slice_window`` reads a window whose statement ran out of time or memory
    again one day at a time, within half of the time left. A caller with several
    lookups on one deadline passes ``lookup_index`` and ``lookup_count``, so that
    they share that half.
    """
    from tracer.services import simulation_recordings as recordings

    asked = tuple(dict.fromkeys(str(value) for value in values))
    none: frozenset[str] = frozenset()
    if not asked:
        return UrlValueVerdicts(none, none, none)
    projects = tuple(dict.fromkeys(str(project) for project in project_ids if project))
    if not projects:
        return UrlValueVerdicts(none, none, frozenset(asked))

    whole = deadline or ReadDeadline.start(DEFAULT_URL_VERDICT_WALL_MS)
    execute = trace_execute or recordings.evidence_execute
    known = memo if memo is not None else {}
    limit = max(1, int(source_trace_limit))
    window = (window_start, window_end)
    overrun_key = (_WINDOW_OVERRUN, projects, window, value_sql, held_sql)
    slices: list[tuple[datetime, datetime]] = []
    if slice_window and window_start is not None and window_end is not None:
        slices = _window_slices(window_start, window_end)
    may_slice = len(slices) > 1

    served: set[str] = set()
    withheld: set[str] = set()
    todo = list(asked)
    sources: dict[str, list[TraceKey]] = {}
    refused: set[TraceKey] = set()

    def look(
        bounds: tuple[datetime | None, datetime | None],
        lookup: ReadDeadline,
        verdict: ReadDeadline,
    ) -> None:
        """Find more sources of the undecided values and judge the new ones."""
        fresh: dict[str, list[TraceKey]] = {}
        for value, keys in _source_traces(
            todo,
            projects=projects,
            value_sql=value_sql,
            held_sql=held_sql,
            attribute_key=attribute_key,
            window=bounds,
            tags=use_tag_array,
            limit=limit,
            execute=execute,
            deadline=lookup,
        ).items():
            have = sources.setdefault(value, [])
            for key in keys:
                if len(have) < limit and key not in have:
                    have.append(key)
                    fresh.setdefault(value, []).append(key)
        refused.update(
            withheld_traces(
                fresh,
                attribute_key=attribute_key,
                organization=organization,
                execute=execute,
                deadline=verdict,
                memo=known,
                value_to_attribute=value_to_attribute,
                keys_sink=keys_sink,
            )
        )

    def settle(*, last: bool) -> None:
        nonlocal todo
        undecided = []
        for value in todo:
            keys = sources.get(value, [])
            if any(key not in refused for key in keys):
                served.add(value)
            elif keys and (last or len(keys) >= limit):
                withheld.add(value)
            else:
                undecided.append(value)
        todo = undecided

    def share(part: float) -> ReadDeadline:
        return ReadDeadline.start(max(1, int(whole.remaining_ms() * part)))

    errored = False
    try:
        overran = bool(may_slice and known.get(overrun_key))
        if not overran:
            try:
                look(window, share(_URL_SLICE_WALK_SHARE) if may_slice else whole, whole)
            except Exception as exc:
                if not (may_slice and is_read_overrun(exc)):
                    raise
                logger.info("url_value_source_lookup_sliced", slices=len(slices))
                known[overrun_key] = overran = True
        if overran:
            part = _URL_SLICE_WALK_SHARE / max(
                1.0, lookup_count - _URL_SLICE_WALK_SHARE * lookup_index
            )
            walk = share(part) if deadline is not None else whole
            for piece in slices:
                look(piece, walk, walk)
                settle(last=False)
                if not todo:
                    break
        widen = widen_on_miss and window != (None, None)
        settle(last=not widen)
        if widen and todo:
            inside = dict(sources)
            sources.clear()
            try:
                look((None, None), whole, whole)
            except Exception as exc:
                # The window alone was already too much for one statement: keep
                # what the window says.
                if not (overran and is_read_overrun(exc)):
                    raise
                sources.update(inside)
            settle(last=True)
    except Exception as exc:  # noqa: BLE001 - no verdict: the values are left out
        logger.warning(
            "url_value_recording_verdict_unverified",
            values=len(todo),
            error_type=type(exc).__name__,
        )
        errored = True
    return UrlValueVerdicts(
        frozenset(served), frozenset(withheld), frozenset(todo), errored=errored
    )


__all__ = [
    "DEFAULT_URL_SOURCE_TRACES",
    "DEFAULT_URL_VERDICT_WALL_MS",
    "UrlValueVerdicts",
    "decide_url_values",
    "is_read_overrun",
    "value_holds_a_url",
    "withheld_traces",
]
