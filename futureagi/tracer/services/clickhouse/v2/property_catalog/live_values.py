"""Which values of a catalog page only deleted spans hold.

The observed index is append-only: deleting a trace leaves its values in it, so
a page asks the trace store about its values before it serves them.

1. Which of them do deleted spans hold (``_DELETED_VALUES_SQL``)? One read of
   the deleted rows of the page's projects, index analysis alone where there are
   none. Every other value is served with nothing more read, and so is every
   value where this read fails: suggestions never depend on it.
2. Which of those does a live span hold as well (``_LIVE_VALUES_SQL``)? Asked
   first at the instant each was last seen, which settles a value still in use
   in a few granules, then over its seen range. A value with a live span is
   served and the rest are left out. Where that read fails they are left out
   unproven, and the caller reports its page incomplete.

A span is live where the newest stored version of its identity is not a
deletion, the unit the trace delete counts (``collector_tombstones``). Spans are
sought within ``SEEN_MARGIN`` of a value's seen range, where the spans it was
indexed from start.

Text and numbers of custom attributes and the system ``model`` are checked. Array
members, which spans keep in their overflow JSON, and booleans are served as
indexed. So is a value its span no longer held when it was deleted: no stored row
names it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.clickhouse.read_budget import ReadDeadline

if TYPE_CHECKING:
    from tracer.services.simulation_recordings import EvidenceExecute

logger = structlog.get_logger(__name__)

# The most of a page's own deadline spent here.
LIVE_VALUES_WALL_MS: int = 3_000
# The most values one statement asks for, and the most bytes of text it inlines:
# below ClickHouse's max_query_size (256 KiB).
VALUES_PER_STATEMENT: int = 50
STATEMENT_BYTES: int = 192 * 1024
# A project id and a window's bounds as they are written, up to three times each.
_PROJECT_BYTES = 3 * 40
_WINDOW_BYTES = 3 * 160
SEEN_MARGIN: timedelta = timedelta(hours=1)
_MARGIN_US = SEEN_MARGIN // timedelta(microseconds=1)

# ``{value}`` and ``{held}`` are one fixed pair of ``_columns`` and ``{windows}``
# is ``_window_sql``; every key, value, project and bound is a bound parameter.
_DELETED_VALUES_SQL = """SELECT {value} AS dv_value
FROM spans
PREWHERE project_id IN %(dv_projects)s
    AND ({windows})
    AND is_deleted = 1
WHERE {held}
    AND has(%(dv_values)s, dv_value)
LIMIT 1 BY dv_value
LIMIT {limit}"""

# Reads rows until every value asked for is found, so a value in use costs
# little. An older live version of a deleted span stays readable until a merge:
# the identities whose newest version is a deletion are set aside first, looked
# for in the traces that hold a deleted row only.
_LIVE_VALUES_SQL = """SELECT {value} AS dv_value
FROM spans
PREWHERE project_id IN %(dv_projects)s
    AND ({windows})
    AND is_deleted = 0
WHERE {held}
    AND has(%(dv_values)s, dv_value)
    AND (project_id, observation_type, service_name, start_time, trace_id, id)
        NOT IN (
            SELECT project_id, observation_type, service_name, start_time,
                trace_id, id
            FROM spans
            PREWHERE project_id IN %(dv_projects)s
                AND ({windows})
            WHERE trace_id IN (
                SELECT trace_id
                FROM spans
                PREWHERE project_id IN %(dv_projects)s
                    AND ({windows})
                    AND is_deleted = 1
            )
            GROUP BY project_id, observation_type, service_name, start_time,
                trace_id, id
            HAVING argMax(is_deleted, _version) = 1
        )
LIMIT 1 BY dv_value
LIMIT {limit}"""


@dataclass(frozen=True, slots=True)
class IndexedValue:
    """One value of a page, with its seen range in microseconds."""

    value: Any
    attribute_type: str
    first_seen: int
    last_seen: int


def values_only_deleted_spans_hold(
    values: Sequence[IndexedValue],
    *,
    source_kind: str,
    attribute_key: str,
    projects: Sequence[str],
    execute: EvidenceExecute,
    deadline: ReadDeadline,
) -> tuple[frozenset[int], bool]:
    """The positions of the values to leave out of a page, and whether each of
    them was proven to have no live span. Never raises for a failed read."""
    left_out: set[int] = set()
    proven = True
    for attribute_type in ("string", "number"):
        columns = _columns(source_kind, attribute_key, attribute_type)
        asked = {
            position: value
            for position, value in enumerate(values)
            if value.attribute_type == attribute_type
        }
        if columns is None or not asked:
            continue
        read = _ValueRead(
            asked, attribute_key, columns, tuple(projects), execute, deadline
        )
        deleted, _unread = read.found(_DELETED_VALUES_SQL, asked, whole=True)
        live, _unread = read.found(_LIVE_VALUES_SQL, deleted, whole=False)
        rest = deleted - live
        live, unread = read.found(_LIVE_VALUES_SQL, rest, whole=True)
        left_out |= rest - live
        proven = proven and not unread
    return frozenset(left_out), proven


def _columns(
    source_kind: str, attribute_key: str, attribute_type: str
) -> tuple[str, str] | None:
    """The span column a value is indexed from, and the predicate that a span
    holds one. The predicate names the map's key and value indexes, which leave
    only the granules that can hold a value asked for."""
    if source_kind == "custom_attribute" and attribute_type == "string":
        return (
            "attrs_string[%(dv_key)s]",
            "mapContains(attrs_string, %(dv_key)s)"
            " AND hasAny(arrayMap(x -> lower(x), mapValues(attrs_string)),"
            " %(dv_lowered)s)",
        )
    if source_kind == "custom_attribute" and attribute_type == "number":
        return (
            "attrs_number[%(dv_key)s]",
            "mapContains(attrs_number, %(dv_key)s)"
            " AND hasAny(mapValues(attrs_number), %(dv_values)s)",
        )
    if (source_kind, attribute_key, attribute_type) == (
        "system_attribute",
        "model",
        "string",
    ):
        return "toString(model)", "model != ''"
    return None


def _lowered(text: str) -> str:
    """``text`` as ClickHouse's ``lower`` writes it: ASCII letters only."""
    return text.encode().lower().decode()


def _windows(ranges: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """``ranges`` in order, those that overlap joined."""
    joined: list[tuple[int, int]] = []
    for low, high in sorted(ranges):
        if joined and low <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], high))
        else:
            joined.append((low, high))
    return joined


def _window_sql(count: int) -> str:
    return " OR ".join(
        f"(start_time >= fromUnixTimestamp64Micro(toInt64(%(dv_from_{index})s), 'UTC')"
        f" AND start_time <= fromUnixTimestamp64Micro(toInt64(%(dv_to_{index})s),"
        " 'UTC'))"
        for index in range(count)
    )


@dataclass(slots=True)
class _ValueRead:
    """The statements about one attribute's values of one type."""

    values: dict[int, IndexedValue]
    attribute_key: str
    columns: tuple[str, str]
    projects: tuple[str, ...]
    execute: EvidenceExecute
    deadline: ReadDeadline
    wall: ReadDeadline | None = field(default=None, init=False)

    def found(
        self, template: str, positions: Iterable[int], *, whole: bool
    ) -> tuple[set[int], set[int]]:
        """Which values ``template`` finds, and which it could not ask about.

        Sought over each value's seen range, or with ``whole`` false at the
        instant it was last seen. A statement over its own read or memory cap
        is asked again in halves, so one value on very many spans does not
        leave the others unasked; any other failure is not retried.
        """
        from tracer.services.simulation_recordings import is_cap_overrun

        asked = sorted(positions)
        if not asked:
            return set(), set()
        if len(asked) == 1 or self._fits(asked):
            try:
                return self._ask(template, asked, whole=whole), set()
            except Exception as exc:  # noqa: BLE001 - unasked, never a failed page
                if len(asked) == 1 or not is_cap_overrun(exc):
                    logger.warning(
                        "property_catalog_live_values_unread",
                        values=len(asked),
                        error_type=type(exc).__name__,
                    )
                    return set(), set(asked)
        half = len(asked) // 2
        found, unread = self.found(template, asked[:half], whole=whole)
        more, also = self.found(template, asked[half:], whole=whole)
        return found | more, unread | also

    def _bound(self, position: int) -> str | float:
        value = self.values[position]
        if value.attribute_type == "number":
            return float(value.value)
        return str(value.value)

    def _fits(self, asked: list[int]) -> bool:
        if len(asked) > VALUES_PER_STATEMENT:
            return False
        # A text is inlined as it is and lowered, each up to twice as long.
        size = sum(4 * len(str(self._bound(position)).encode()) for position in asked)
        size += len(asked) * _WINDOW_BYTES + len(self.projects) * _PROJECT_BYTES
        return size <= STATEMENT_BYTES

    def _ask(self, template: str, asked: list[int], *, whole: bool) -> set[int]:
        from tracer.services.simulation_recordings import evidence_statement_settings

        if self.wall is None:
            self.wall = ReadDeadline.start(
                self.deadline.remaining_ms(LIVE_VALUES_WALL_MS)
            )
        bound = {position: self._bound(position) for position in asked}
        params: dict[str, Any] = {
            "dv_key": self.attribute_key,
            "dv_projects": self.projects,
            "dv_values": list(bound.values()),
        }
        value, held = self.columns
        if "%(dv_lowered)s" in held:
            params["dv_lowered"] = [_lowered(str(text)) for text in bound.values()]
        seen = [self.values[position] for position in asked]
        windows = _windows(
            (item.first_seen - _MARGIN_US, item.last_seen + _MARGIN_US)
            if whole
            else (item.last_seen, item.last_seen)
            for item in seen
        )
        for index, (low, high) in enumerate(windows):
            params[f"dv_from_{index}"] = low
            params[f"dv_to_{index}"] = high
        rows = self.execute(
            template.format(
                value=value,
                held=held,
                windows=_window_sql(len(windows)),
                limit=len(asked),
            ),
            params,
            evidence_statement_settings(len(asked)),
            self.wall.remaining_ms(),
        )
        held_values = {row["dv_value"] for row in rows}
        return {position for position in asked if bound[position] in held_values}
