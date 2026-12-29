"""Trace-wide recording verdict gate for URL-bearing span values.

Every tracer value surface — exact attribute detail snapshots, system-metric
filter value pickers, and dashboard breakdown labels — decides values that hold
a URL by the same trace-wide recording gate as property-catalog value
suggestions (``tracer.services.clickhouse.v2.property_catalog.value_reader``):

- A value holding no URL (per ``strict_mode_value``) costs zero extra queries
  and is served as read.
- A value holding a URL is matched back to at most ``DEFAULT_URL_SOURCE_TRACES``
  distinct recent traces of the authorized project scope, and decided by
  ``read_trace_evidence`` + ``TracePageRecordingGate``.
- A value is served only when at least one of its source traces keeps its
  recordings.
- A value whose source traces are all withheld is dropped while keeping the
  check complete.
- A value with no source trace found, or whose lookup / evidence read fails or
  exceeds its deadline (including a read-only ClickHouse lane where evidence
  reads are refused), is reported as ``omitted`` and is never served.

Callers drop ``omitted`` values exactly like withheld ones and keep the read
complete: an unverified URL value is left out of the picker, detail snapshot,
or breakdown, while every other value is still served, instead of failing the
whole read with a 503, a 400, or an unpublishable snapshot.

A lookup or evidence read that failed or ran out of time (not a read-only lane,
which is a standing setting) also sets ``errored`` on the verdicts. Exact
snapshot producers mark their payload degraded on ``errored`` so a transient
failure is retried instead of being cached as a complete snapshot.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.clickhouse.read_budget import ReadDeadline, is_time_limit_error

if TYPE_CHECKING:
    from tracer.services.simulation_recordings import (
        EvidenceExecute,
        TraceEvidence,
        TraceKey,
    )

logger = structlog.get_logger(__name__)

# Maximum distinct recent source traces inspected per URL-bearing value,
# matching PROPERTY_CATALOG_URL_SOURCE_TRACES.
DEFAULT_URL_SOURCE_TRACES: int = 16
# Fallback wall budget when a caller does not supply a ReadDeadline.
DEFAULT_URL_VERDICT_WALL_MS: int = 5_000
# Widest time slice one source lookup scans when a caller walks its window.
_URL_SOURCE_SLICE: timedelta = timedelta(hours=24)
# Share of what is left of a caller's deadline that one walk of more than one
# slice may spend (split across the caller's lookups), and that each
# whole-window attempt before it may spend; the rest stays for the caller's
# later reads.
_URL_SLICE_WALK_SHARE: float = 0.5
# Memo key prefix for a window whose whole-window lookup already overran.
_WINDOW_OVERRUN = "url_window_overrun"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# Source trace lookup for scalar/expression span values. ``{value}`` and
# ``{held}`` are fixed code-owned expressions; every value, key, project, and
# time bound is a bound parameter. ``sv_resource_mark`` flags rows whose
# ``resource_attrs`` carries a simulation mark or link key.
_SOURCE_TRACES_SQL = """WITH %(sv_values)s AS sv_wanted
SELECT {value} AS sv_value,
    toString(project_id) AS sv_project_id,
    trace_id AS sv_trace_id,
    max(start_time) AS sv_last,
    max({resource_mark}) AS sv_resource_mark
FROM spans
PREWHERE project_id IN %(sv_projects)s{time_bounds}
WHERE {held}
    AND has(sv_wanted, sv_value)
GROUP BY sv_value, sv_project_id, sv_trace_id
ORDER BY sv_value, sv_last DESC, sv_project_id, sv_trace_id
LIMIT {traces} BY sv_value"""

# Source trace lookup for ``tags`` (JSON array of strings). Uses
# ``arrayJoin(arrayFilter(...))`` in SELECT so matching runs before GROUP BY
# without referencing an arrayJoin alias in WHERE.
_TAG_SOURCE_TRACES_SQL = """WITH %(sv_values)s AS sv_wanted
SELECT
    arrayJoin(
        arrayFilter(
            sv_tag -> has(sv_wanted, sv_tag),
            JSONExtract(tags, 'Array(String)')
        )
    ) AS sv_value,
    toString(project_id) AS sv_project_id,
    trace_id AS sv_trace_id,
    max(start_time) AS sv_last,
    max({resource_mark}) AS sv_resource_mark
FROM spans
PREWHERE project_id IN %(sv_projects)s{time_bounds}
WHERE tags != '' AND tags != '[]'
GROUP BY sv_value, sv_project_id, sv_trace_id
ORDER BY sv_value, sv_last DESC, sv_project_id, sv_trace_id
LIMIT {traces} BY sv_value"""


@dataclass(frozen=True, slots=True)
class UrlValueVerdicts:
    """Trace-wide recording verdicts for a set of URL-bearing values."""

    served: frozenset[str]
    withheld: frozenset[str]
    omitted: frozenset[str]
    # True when a lookup or evidence read failed or ran out of time, so some
    # ``omitted`` values were never checked (a retry may serve them). A value
    # with no source trace, or a read-only lane refusal, leaves it False.
    errored: bool = False

    @property
    def complete(self) -> bool:
        """True when every requested value reached a recording verdict."""
        return not self.omitted


def value_holds_a_url(value: Any) -> bool:
    """Whether ``value`` holds a URL anywhere inside it.

    Uses ``strict_mode_value`` — the same detector as property-catalog value
    suggestions — while recursing into decoded JSON containers (mappings and
    lists/tuples) from ``attributes_extra`` without mutating the input.
    """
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


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _micros(moment: datetime) -> int:
    return (_aware(moment) - _EPOCH) // timedelta(microseconds=1)


def _window_slices(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Newest-first slices covering ``[start, end]``, each at most
    ``_URL_SOURCE_SLICE`` wide, however long the window.

    Bounds are inclusive at microsecond precision (as ``_source_traces`` binds
    them), so each slice ends 1 µs before the newer one starts: the slices are
    disjoint and leave no gap. A window no wider than one slice is returned
    whole.
    """
    lower_bound, upper = _aware(start), _aware(end)
    slices: list[tuple[datetime, datetime]] = []
    while True:
        lower = max(lower_bound, upper - _URL_SOURCE_SLICE)
        slices.append((lower, upper))
        if lower <= lower_bound:
            return slices
        upper = lower - timedelta(microseconds=1)


def _source_batches(
    values: Sequence[str],
    room: int,
) -> list[list[str]]:
    """Split ``values`` into batches fitting within ``room`` bytes."""
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for text in values:
        cost = 2 * len(text.encode()) + 32
        if current and size + cost > room:
            batches.append(current)
            current, size = [], 0
        current.append(text)
        size += cost
    if current:
        batches.append(current)
    return batches


def _source_traces(
    values: Sequence[str],
    *,
    projects: tuple[str, ...],
    value_sql: str,
    held_sql: str,
    attribute_key: str | None,
    window_start: datetime | None,
    window_end: datetime | None,
    use_tag_array: bool,
    limit: int,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
) -> tuple[dict[str, list[TraceKey]], set[TraceKey]]:
    from tracer.services import simulation_recordings as recordings

    bounds_parts: list[str] = []
    if window_start is not None:
        bounds_parts.append(
            "\n    AND start_time >= "
            "fromUnixTimestamp64Micro(toInt64(%(sv_from)s), 'UTC')"
        )
    if window_end is not None:
        bounds_parts.append(
            "\n    AND start_time <= "
            "fromUnixTimestamp64Micro(toInt64(%(sv_to)s), 'UTC')"
        )
    time_bounds = "".join(bounds_parts)
    if use_tag_array:
        statement = _TAG_SOURCE_TRACES_SQL.format(
            traces=limit,
            resource_mark=recordings.recording_resource_path_sql(),
            time_bounds=time_bounds,
        )
    else:
        statement = _SOURCE_TRACES_SQL.format(
            value=value_sql,
            held=held_sql,
            traces=limit,
            resource_mark=recordings.recording_resource_path_sql(),
            time_bounds=time_bounds,
        )
    fixed = (
        len(statement.encode())
        + (4 * len(attribute_key.encode()) if attribute_key else 0)
        + sum(2 * len(project.encode()) + 4 for project in projects)
        + 128
    )
    wanted = set(values)
    found: dict[str, list[TraceKey]] = {}
    marked: set[TraceKey] = set()
    for batch in _source_batches(values, recordings.EVIDENCE_STATEMENT_BYTES - fixed):
        params: dict[str, Any] = {
            "sv_projects": projects,
            "sv_values": batch,
        }
        if attribute_key is not None:
            params["sv_key"] = attribute_key
        if window_start is not None:
            params["sv_from"] = _micros(window_start)
        if window_end is not None:
            params["sv_to"] = _micros(window_end)
        rows = execute(
            statement,
            params,
            recordings.evidence_statement_settings(limit * len(batch)),
            int(deadline.remaining_ms()),
        )
        for row in rows:
            value = row.get("sv_value")
            if not isinstance(value, str) or value not in wanted:
                continue
            key = recordings.trace_evidence_key(
                row["sv_project_id"], row["sv_trace_id"]
            )
            keys = found.setdefault(value, [])
            if key not in keys and len(keys) < limit:
                keys.append(key)
            if key in keys and row.get("sv_resource_mark"):
                marked.add(key)
    return found, marked


def _withheld_traces(
    sources: Mapping[str, list[TraceKey]],
    *,
    attribute_key: str | None,
    value_to_attribute: Mapping[str, Any] | None,
    organization: Any,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    memo: dict[Any, Any],
    resource_marked: Collection[TraceKey] = (),
) -> set[TraceKey]:
    from tracer.services import simulation_recordings as recordings

    pairs = [(value, key) for value, keys in sources.items() for key in keys]
    if not pairs:
        return set()
    rows: list[dict[str, Any]] = [
        (
            {
                attribute_key: (
                    value_to_attribute.get(value, value)
                    if value_to_attribute is not None
                    else value
                )
            }
            if attribute_key is not None
            else {}
        )
        for value, _ in pairs
    ]
    keys = [key for _, key in pairs]
    traces = list(dict.fromkeys(keys))
    evidence: TraceEvidence | None = None
    if (
        any(key in resource_marked for key in traces)
        or recordings.spans_may_link_a_call(
            organization, [(row, None) for row in rows], memo
        )
        or bool(
            recordings.read_resource_marked_traces(
                traces, execute=execute, deadline=deadline
            )
        )
    ):
        evidence = recordings.read_trace_evidence(
            traces, execute=execute, deadline=deadline, memo=memo
        )
    gate = recordings.TracePageRecordingGate(
        organization, rows, keys, evidence=evidence, memo=memo
    )
    return {key for key in traces if gate.withholds_trace(key)}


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
) -> UrlValueVerdicts:
    """Decide which URL-bearing ``values`` have a keeping source trace.

    Returns ``UrlValueVerdicts(served, withheld, omitted)`` where:
    - ``served`` values have at least one source trace that keeps recordings;
    - ``withheld`` values were found on source traces and every read source
      trace is withheld;
    - ``omitted`` values had no source trace found or could not be verified
      (``complete == False``); callers drop them like withheld values.

    ``errored`` is True when a lookup or evidence read failed or ran out of
    time; a read-only lane refusal (``TraceEvidenceLaneDeclined``) is a
    standing setting and leaves it False.

    With ``slice_window`` and both window bounds, the window is still looked
    up with one statement first, on ``_URL_SLICE_WALK_SHARE`` of what is
    left of the deadline (whatever ``lookup_count``) when the window is wider
    than one slice. Only when
    that statement overruns a per-query read cap (``is_cap_overrun``) or its
    time limit (``is_time_limit_error``) is the window looked up again in
    newest-first slices, and the overrun is kept in ``memo`` so a later call
    for the same window and source walks at once (``_window_slices``:
    one statement per slice, each at most ``_URL_SOURCE_SLICE`` wide whatever
    the window length), so each statement scans a smaller range under the
    same read caps. A value's source traces build up across slices in whole-window
    order, up to ``source_trace_limit``, and a value stops being looked up
    once decided. A slice that fails omits only the values still undecided.
    When the caller passes ``deadline`` and the window spans more than one
    slice, the slices run on their own budget of ``_URL_SLICE_WALK_SHARE`` of
    what is left of it, so a long walk leaves time for the caller's later
    reads; running that budget out omits the values still undecided and sets
    ``errored``. A caller that runs ``lookup_count`` lookups on one deadline
    passes each one's ``lookup_index`` so their walks split that budget
    evenly instead of each taking the share of what the last one left. The
    all-time pass stays on ``deadline``; when it overruns a read cap after
    the window was walked, the values left are decided from the window
    alone, without ``errored``. A single busy 24 h slice can still hit the
    read caps.
    """
    from tracer.services import simulation_recordings as recordings

    unique_values = tuple(dict.fromkeys(str(value) for value in values))
    if not unique_values:
        return UrlValueVerdicts(frozenset(), frozenset(), frozenset())
    projects = tuple(dict.fromkeys(str(project) for project in project_ids if project))
    if not projects:
        return UrlValueVerdicts(frozenset(), frozenset(), frozenset(unique_values))

    active_deadline = deadline or ReadDeadline.start(DEFAULT_URL_VERDICT_WALL_MS)
    execute = trace_execute or recordings.evidence_execute
    active_memo: dict[Any, Any] = memo if memo is not None else {}
    limit = max(1, int(source_trace_limit))

    passes: list[tuple[datetime | None, datetime | None]]
    # Slices the whole-window pass (index 0) falls back to on an overrun.
    fallback_slices: list[tuple[datetime, datetime]] = []
    overrun_key: tuple[Any, ...] | None = None
    if window_start is not None or window_end is not None:
        passes = [(window_start, window_end)]
        if slice_window and window_start is not None and window_end is not None:
            slices = _window_slices(window_start, window_end)
            if len(slices) > 1:
                fallback_slices = slices
                overrun_key = (
                    _WINDOW_OVERRUN,
                    projects,
                    _micros(window_start),
                    _micros(window_end),
                    value_sql,
                    held_sql,
                    attribute_key,
                    use_tag_array,
                )
        if widen_on_miss:
            passes.append((None, None))
    else:
        passes = [(None, None)]
    # Pass indexes of a multi-slice walk running on its own budget.
    walk_passes = range(0)
    # Index of the capped whole-window attempt that may fall back to slices.
    whole_pass: int | None = None
    if fallback_slices:
        if active_memo.get(overrun_key):
            # An earlier lookup of this window overran: walk it at once.
            passes[0:1] = fallback_slices
            if deadline is not None:
                walk_passes = range(len(fallback_slices))
        else:
            whole_pass = 0
    walk_share = _URL_SLICE_WALK_SHARE / max(
        1.0, lookup_count - _URL_SLICE_WALK_SHARE * lookup_index
    )

    served: set[str] = set()
    withheld_values: set[str] = set()
    omitted: set[str] = set()
    errored = False
    todo: list[str] = list(unique_values)
    # Carried across window slices; the all-time pass starts afresh.
    acc: dict[str, list[TraceKey]] = {}
    withheld: set[TraceKey] = set()
    marked: set[TraceKey] = set()
    walk_deadline: ReadDeadline | None = None

    pass_index = -1
    while todo and pass_index + 1 < len(passes):
        pass_index += 1
        pass_start, pass_end = passes[pass_index]
        is_last_pass = pass_index == len(passes) - 1
        window_state = (acc, withheld, marked)
        if pass_start is None and pass_end is None:
            acc, withheld, marked = {}, set(), set()
        try:
            pass_deadline = active_deadline
            lookup_deadline = active_deadline
            if pass_index in walk_passes:
                if walk_deadline is None:
                    walk_ms = active_deadline.remaining_ms() * walk_share
                    walk_deadline = ReadDeadline.start(
                        max(1, int(walk_ms)),
                        enforce_on_server=active_deadline.enforce_on_server,
                    )
                pass_deadline = lookup_deadline = walk_deadline
            elif pass_index == whole_pass:
                whole_ms = active_deadline.remaining_ms() * _URL_SLICE_WALK_SHARE
                lookup_deadline = ReadDeadline.start(
                    max(1, int(whole_ms)),
                    enforce_on_server=active_deadline.enforce_on_server,
                )
            try:
                sources, resource_marked = _source_traces(
                    todo,
                    projects=projects,
                    value_sql=value_sql,
                    held_sql=held_sql,
                    attribute_key=attribute_key,
                    window_start=pass_start,
                    window_end=pass_end,
                    use_tag_array=use_tag_array,
                    limit=limit,
                    execute=execute,
                    deadline=lookup_deadline,
                )
            except Exception as exc:
                if pass_index == whole_pass and (
                    recordings.is_cap_overrun(exc) or is_time_limit_error(exc)
                ):
                    # The whole window read too much or too long: walk it in
                    # slices instead, and so do later lookups of this window.
                    logger.info(
                        "url_value_source_lookup_sliced",
                        slices=len(fallback_slices),
                        error_type=type(exc).__name__,
                    )
                    active_memo[overrun_key] = True
                    passes[1:1] = fallback_slices
                    if deadline is not None:
                        walk_passes = range(1, 1 + len(fallback_slices))
                    continue
                if not (
                    pass_index > 0
                    and pass_start is None
                    and pass_end is None
                    and overrun_key is not None
                    and active_memo.get(overrun_key)
                    and recordings.is_cap_overrun(exc)
                ):
                    raise
                # The window had to be walked, so the all-time read overran
                # too: no wider verdict, decide from the window instead.
                logger.info(
                    "url_value_all_time_lookup_overran",
                    values=len(todo),
                    error_type=type(exc).__name__,
                )
                acc, withheld, marked = window_state
                sources, resource_marked = {}, set()
            # Keys append in returned order after those of newer slices; only
            # keys new to a value are judged.
            fresh: dict[str, list[TraceKey]] = {}
            for value, found in sources.items():
                keys = acc.setdefault(value, [])
                for key in found:
                    if len(keys) >= limit:
                        break
                    if key not in keys:
                        keys.append(key)
                        fresh.setdefault(value, []).append(key)
            marked.update(resource_marked)
            withheld |= _withheld_traces(
                fresh,
                attribute_key=attribute_key,
                value_to_attribute=value_to_attribute,
                organization=organization,
                execute=execute,
                deadline=pass_deadline,
                memo=active_memo,
                resource_marked=marked,
            )
        except Exception as exc:  # noqa: BLE001 - no verdict: values omitted
            logger.warning(
                "url_value_recording_verdict_unverified",
                values=len(todo),
                error_type=type(exc).__name__,
            )
            errored = not isinstance(exc, recordings.TraceEvidenceLaneDeclined)
            omitted.update(todo)
            todo = []
            break

        undecided: list[str] = []
        for value in todo:
            keys = acc.get(value, [])
            if any(key not in withheld for key in keys):
                served.add(value)
            elif is_last_pass or len(keys) >= limit:
                if keys:
                    withheld_values.add(value)
                else:
                    omitted.add(value)
            else:
                undecided.append(value)
        todo = undecided

    if todo:
        omitted.update(todo)
    return UrlValueVerdicts(
        frozenset(served),
        frozenset(withheld_values),
        frozenset(omitted),
        errored=errored,
    )


__all__ = [
    "DEFAULT_URL_SOURCE_TRACES",
    "DEFAULT_URL_VERDICT_WALL_MS",
    "UrlValueVerdicts",
    "decide_url_values",
    "value_holds_a_url",
]
