"""Trace-wide recording verdict gate for URL-bearing span values.

Every tracer value surface — exact attribute detail snapshots, system-metric
filter value pickers, and dashboard breakdown labels — decides values that hold
a URL by the same trace-wide recording gate as property-catalog value
suggestions (``tracer.services.clickhouse.v2.property_catalog.value_reader``):

- A value holding no URL (per ``strict_mode_value``) costs zero extra queries
  and is served as read.
- An organization that never had a simulation run or a hosted harness job has no
  recordings to look up: its values are served as read, with no ClickHouse
  lookup (``link_values_need_no_verdict``).
- A value holding a URL is matched back to at most ``DEFAULT_URL_SOURCE_TRACES``
  distinct recent traces of the authorized project scope, and decided by
  ``read_trace_evidence`` + ``TracePageRecordingGate``.
- A value is served only when at least one of its source traces keeps its
  recordings.
- A value whose source traces are all withheld is not served, while the check
  stays complete.
- A value with no source trace found, or whose lookup / evidence read fails or
  exceeds its deadline (including a read-only ClickHouse lane where evidence
  reads are refused), is reported as ``omitted`` and is never served.

Callers treat ``omitted`` values exactly like withheld ones and keep the read
complete, instead of failing the whole read with a 503, a 400, or an
unpublishable snapshot. A picker leaves such a value out. A breakdown or a
detail snapshot keeps its numbers and shows ``link_placeholders`` in its place.

A lookup or evidence read that failed (not a read-only lane, which is a
standing setting) also sets ``errored`` on the verdicts. Exact snapshot
producers mark their payload degraded on ``errored`` so a transient failure is
retried instead of being cached as a complete snapshot. A read stopped at its
own read or time limit sets ``over_budget`` instead: the same read would be
stopped again, so the snapshot is published without the values left unchecked.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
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
# The first and the smallest slice of a window one statement cannot read whole.
# ``spans`` is sorted by the clock hour, so a shorter slice would read no less.
_SLICE = timedelta(hours=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Memo key prefix of a window one statement could not read whole.
_WINDOW_OVERRUN = "url_window_overrun"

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
    # True when a lookup or evidence read failed, so some ``omitted`` values
    # were never checked (a retry may serve them). A value with no source
    # trace, or a read-only lane refusal, leaves it False.
    errored: bool = False
    # True when a read was stopped at its own read or time limit, so some
    # ``omitted`` values were never checked and a retry would stop there again.
    over_budget: bool = False

    @property
    def complete(self) -> bool:
        """True when every requested value reached a recording verdict."""
        return not self.omitted

    def joined(self, other: UrlValueVerdicts) -> UrlValueVerdicts:
        """The verdicts of both, for two sets of values with none in common."""
        return UrlValueVerdicts(
            self.served | other.served,
            self.withheld | other.withheld,
            self.omitted | other.omitted,
            errored=self.errored or other.errored,
            over_budget=self.over_budget or other.over_budget,
        )


def is_over_budget(exc: BaseException) -> bool:
    """Whether ``exc``, or an error it was raised from, is the statement's own
    read limit or its time limit. A server that is overloaded is neither: the
    same read may pass on a retry."""
    from tracer.services.simulation_recordings import is_cap_overrun

    cause: BaseException | None = exc
    while cause is not None:
        if is_time_limit_error(cause) or is_cap_overrun(cause):
            return True
        cause = cause.__cause__
    return False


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


def link_placeholders(values: Iterable[str]) -> dict[str, str]:
    """A label to show in place of each of ``values``.

    One number per distinct value, in the values' own order: a value reads the
    same wherever the payload repeats it, and two values never read alike.
    """
    return {
        value: f"[link not shown {number}]"
        for number, value in enumerate(sorted(set(values)), start=1)
    }


def _attribute_rows(
    values: Iterable[str],
    attribute_key: str | None,
    value_to_attribute: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """The span attributes known of each value: itself, under its key."""
    if attribute_key is None:
        return [{} for _ in values]
    known = value_to_attribute if value_to_attribute is not None else {}
    return [{attribute_key: known.get(value, value)} for value in values]


def link_values_may_need_a_verdict(
    organization: Any,
    values: Iterable[str],
    *,
    attribute_key: str | None = None,
    value_to_attribute: Mapping[str, Any] | None = None,
    memo: dict[Any, Any] | None = None,
) -> bool:
    """Whether a recording verdict can matter for URL-bearing ``values``.

    ``False`` only for a known organization that never had a simulation run or
    a hosted harness job, where no value names a call itself. Raises
    ``RecordingLookupUnavailable`` when the organization cannot be looked up.
    """
    from tracer.services import simulation_recordings as recordings

    if organization is None:
        return True
    rows = _attribute_rows(values, attribute_key, value_to_attribute)
    return recordings.spans_may_link_a_call(
        organization, [(row, None) for row in rows], memo
    )


def link_values_need_no_verdict(
    organization: Any,
    values: Iterable[str],
    *,
    attribute_key: str | None = None,
    value_to_attribute: Mapping[str, Any] | None = None,
    memo: dict[Any, Any] | None = None,
) -> bool:
    """Whether every one of ``values`` is served as read, with no lookup.

    The opposite of ``link_values_may_need_a_verdict``; an organization that
    cannot be looked up keeps the check.
    """
    from tracer.services import simulation_recordings as recordings

    try:
        return not link_values_may_need_a_verdict(
            organization,
            values,
            attribute_key=attribute_key,
            value_to_attribute=value_to_attribute,
            memo=memo,
        )
    except recordings.RecordingLookupUnavailable:
        return False


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _micros(moment: datetime) -> int:
    return (_aware(moment) - _EPOCH) // timedelta(microseconds=1)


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
    half_the_time: bool = False,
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
            # A statement that may be asked again for a shorter window leaves
            # half of the time for that.
            deadline.remaining_ms() // (2 if half_the_time else 1),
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
    rows = _attribute_rows(
        [value for value, _ in pairs], attribute_key, value_to_attribute
    )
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
    slice_over_budget: bool = False,
) -> UrlValueVerdicts:
    """Decide which URL-bearing ``values`` have a keeping source trace.

    Returns ``UrlValueVerdicts(served, withheld, omitted)`` where:
    - ``served`` values have at least one source trace that keeps recordings, or
      need no verdict (``link_values_need_no_verdict``, no lookup at all);
    - ``withheld`` values were found on source traces and every read source
      trace is withheld;
    - ``omitted`` values had no source trace found or could not be verified
      (``complete == False``); callers treat them like withheld values.

    ``errored`` is True when a lookup or evidence read failed; a read-only
    lane refusal (``TraceEvidenceLaneDeclined``) is a standing setting and
    leaves it False. ``over_budget`` is True when one was stopped at a read or
    time limit.

    With ``slice_over_budget``, a window one statement cannot read whole is
    read again in slices, newest first: from the last hour, each slice twice
    as long as the one before while the limits hold. A value is decided by the
    same ``source_trace_limit`` most recent traces as from one statement, and
    leaves the older slices as soon as it is decided. When the time is up, or
    one hour alone is over the limit, the open values are ``omitted``. ``memo``
    remembers such a window, so a later lookup of the same source starts with
    the slices. When the all-time pass is over the limit too, a value the window
    has withheld traces of stays ``withheld``.
    """
    from tracer.services import simulation_recordings as recordings

    unique_values = tuple(dict.fromkeys(str(value) for value in values))
    if not unique_values:
        return UrlValueVerdicts(frozenset(), frozenset(), frozenset())
    active_memo: dict[Any, Any] = memo if memo is not None else {}
    if link_values_need_no_verdict(
        organization,
        unique_values,
        attribute_key=attribute_key,
        value_to_attribute=value_to_attribute,
        memo=active_memo,
    ):
        return UrlValueVerdicts(frozenset(unique_values), frozenset(), frozenset())
    projects = tuple(dict.fromkeys(str(project) for project in project_ids if project))
    if not projects:
        return UrlValueVerdicts(frozenset(), frozenset(), frozenset(unique_values))

    active_deadline = deadline or ReadDeadline.start(DEFAULT_URL_VERDICT_WALL_MS)
    execute = trace_execute or recordings.evidence_execute
    limit = max(1, int(source_trace_limit))

    passes: list[tuple[datetime | None, datetime | None]]
    if window_start is not None or window_end is not None:
        passes = [(window_start, window_end)]
        if widen_on_miss:
            passes.append((None, None))
    else:
        passes = [(None, None)]
    overrun_key = (
        _WINDOW_OVERRUN,
        projects,
        window_start,
        window_end,
        value_sql,
        held_sql,
        attribute_key,
        use_tag_array,
    )

    served: set[str] = set()
    withheld_values: set[str] = set()
    omitted: set[str] = set()
    errored = False
    over_budget = False
    todo: list[str] = list(unique_values)
    # The withheld traces of each open value, over the slices of one pass.
    seen: dict[str, list[TraceKey]] = {}

    def decide(
        wanted: list[str], start: datetime | None, end: datetime | None, may_slice: bool
    ) -> list[str]:
        """Decide ``wanted`` by their traces in one window, on top of those
        ``seen`` in newer slices. Returns the values still open."""
        sources, resource_marked = _source_traces(
            wanted,
            projects=projects,
            value_sql=value_sql,
            held_sql=held_sql,
            attribute_key=attribute_key,
            window_start=start,
            window_end=end,
            use_tag_array=use_tag_array,
            limit=limit,
            execute=execute,
            deadline=active_deadline,
            half_the_time=may_slice,
        )
        # Never more than the ``limit`` most recent traces of a value, however
        # many slices they come from.
        new = {
            value: [key for key in keys if key not in seen.get(value, ())][
                : limit - len(seen.get(value, ()))
            ]
            for value, keys in sources.items()
        }
        withheld = _withheld_traces(
            new,
            attribute_key=attribute_key,
            value_to_attribute=value_to_attribute,
            organization=organization,
            execute=execute,
            deadline=active_deadline,
            memo=active_memo,
            resource_marked=resource_marked,
        )
        still_open: list[str] = []
        for value in wanted:
            keys = new.get(value, [])
            if any(key not in withheld for key in keys):
                served.add(value)
                continue
            held = seen.setdefault(value, [])
            held.extend(keys)
            if len(held) >= limit:
                withheld_values.add(value)
            else:
                still_open.append(value)
        return still_open

    for pass_start, pass_end in passes:
        if not todo:
            break
        # What the pass before found: the window's, in the all-time pass.
        seen_before = dict(seen)
        seen.clear()
        may_slice = (
            slice_over_budget and pass_start is not None and pass_end is not None
        )
        try:
            in_slices = may_slice and overrun_key in active_memo
            if not in_slices:
                try:
                    todo = decide(todo, pass_start, pass_end, may_slice)
                except Exception as exc:  # noqa: BLE001 - only a limit is asked in slices
                    if (
                        not may_slice
                        or not is_over_budget(exc)
                        or _aware(pass_end) - _aware(pass_start) <= _SLICE  # type: ignore[arg-type]  # may_slice: both are set
                    ):
                        raise
                    in_slices = True
                    active_memo[overrun_key] = True
            if in_slices:
                bottom, top = _aware(pass_start), _aware(pass_end)  # type: ignore[arg-type]  # as above
                width, widest = _SLICE, (top - bottom) / 2
                while todo and top > bottom:
                    start = max(
                        bottom,
                        (top - width).replace(minute=0, second=0, microsecond=0),
                    )
                    try:
                        todo = decide(todo, start, top, True)
                    except Exception as slice_exc:  # noqa: BLE001 - as above
                        if width <= _SLICE or not is_over_budget(slice_exc):
                            raise
                        width = widest = max(_SLICE, width / 2)
                        continue
                    top = start
                    width = max(_SLICE, min(width * 2, widest))
        except Exception as exc:  # noqa: BLE001 - no verdict: values omitted
            over_budget = is_over_budget(exc)
            logger.warning(
                "url_value_recording_verdict_unverified",
                values=len(todo),
                error_type=type(exc).__name__,
                over_budget=over_budget,
            )
            errored = not over_budget and not isinstance(
                exc, recordings.TraceEvidenceLaneDeclined
            )
            for value in todo:
                kept_from_window = over_budget and seen_before.get(value)
                (withheld_values if kept_from_window else omitted).add(value)
            todo = []
            break

    for value in todo:
        (withheld_values if seen.get(value) else omitted).add(value)
    return UrlValueVerdicts(
        frozenset(served),
        frozenset(withheld_values),
        frozenset(omitted),
        errored=errored,
        over_budget=over_budget,
    )


__all__ = [
    "DEFAULT_URL_SOURCE_TRACES",
    "DEFAULT_URL_VERDICT_WALL_MS",
    "UrlValueVerdicts",
    "decide_url_values",
    "is_over_budget",
    "link_placeholders",
    "link_values_may_need_a_verdict",
    "link_values_need_no_verdict",
    "value_holds_a_url",
]
