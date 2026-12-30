"""Which values of a catalog page no live span holds.

The observed index only grows: deleting a trace leaves its values in it. So a
page asks the spans about its texts, numbers and booleans before it serves them,
first around the time each was seen and then, for those not found, at any time.
A value no span holds would filter to nothing, so it is left out.

Suggestions do not depend on this: where a read fails, every value it did not
settle is served, and the page is reported incomplete. Members of lists, system properties other than ``model``, attributes named like a
column and numbers too large for a float are served as indexed: the spans hold
those elsewhere.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import structlog

from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.attribute_reads import held_as_attribute

logger = structlog.get_logger(__name__)

# The most of a page's own deadline spent here.
LIVE_VALUES_WALL_MS: int = 3_000
VALUES_PER_STATEMENT: int = 50
SEEN_MARGIN: timedelta = timedelta(hours=1)
_MARGIN_US = SEEN_MARGIN // timedelta(microseconds=1)

# Beyond it the writer keeps a number as JSON.
_SAFE_NUMBER = 2**53

_ARRAY_TYPES = {
    "string": "Array(String)",
    "number": "Array(Float64)",
    "boolean": "Array(Bool)",
}


@dataclass(frozen=True, slots=True)
class IndexedValue:
    """One value of a page, with its seen range in microseconds."""

    value: Any
    attribute_type: str
    first_seen: int
    last_seen: int


def span_column(source_kind: str, attribute_key: str, attribute_type: str) -> str | None:
    """The column of ``spans`` a value is indexed from; the key of an attribute is
    the parameter ``{sv_key:String}``."""
    if attribute_type not in _ARRAY_TYPES:
        return None
    if source_kind == "custom_attribute":
        return "attributes[{sv_key:String}]" if held_as_attribute(attribute_key) else None
    if (source_kind, attribute_key, attribute_type) == (
        "system_attribute",
        "model",
        "string",
    ):
        return "model"
    return None


def _bound(value: IndexedValue) -> Any:
    if value.attribute_type == "number":
        return float(value.value)
    return value.value if value.attribute_type == "boolean" else str(value.value)


def values_without_a_live_span(
    values: Sequence[IndexedValue],
    *,
    source_kind: str,
    attribute_key: str,
    projects: Sequence[str],
    executor: Any,
    deadline: ReadDeadline,
) -> tuple[frozenset[int], bool]:
    """The positions in ``values`` of those to leave out, and whether every value
    was asked about. Never raises."""
    left_out: set[int] = set()
    settled = True
    try:
        wall = ReadDeadline.start(deadline.remaining_ms(LIVE_VALUES_WALL_MS))
        for attribute_type, array_type in _ARRAY_TYPES.items():
            column = span_column(source_kind, attribute_key, attribute_type)
            asked = [
                position
                for position, value in enumerate(values)
                if value.attribute_type == attribute_type
                and (attribute_type != "number" or abs(value.value) <= _SAFE_NUMBER)
            ]
            if column is None or not asked:
                continue
            for first in range(0, len(asked), VALUES_PER_STATEMENT):
                missing = asked[first : first + VALUES_PER_STATEMENT]
                for whole in (False, True):
                    found = _found(
                        [values[position] for position in missing],
                        column=column,
                        array_type=array_type,
                        attribute_key=attribute_key,
                        projects=projects,
                        executor=executor,
                        timeout_ms=wall.remaining_ms(),
                        whole=whole,
                    )
                    missing = [
                        position
                        for position in missing
                        if _bound(values[position]) not in found
                    ]
                    if not missing:
                        break
                left_out.update(missing)
    except Exception as exc:  # noqa: BLE001 - see the module docstring
        logger.warning(
            "property_catalog_live_values_unread",
            values=len(values),
            error_type=type(exc).__name__,
        )
        settled = False
    return frozenset(left_out), settled


def _found(
    values: Sequence[IndexedValue],
    *,
    column: str,
    array_type: str,
    attribute_key: str,
    projects: Sequence[str],
    executor: Any,
    timeout_ms: int,
    whole: bool,
) -> set[Any]:
    params: dict[str, Any] = {
        "projects": list(projects),
        "asked": [_bound(value) for value in values],
    }
    if "{sv_key:" in column:
        params["sv_key"] = attribute_key
    window = ""
    if not whole:
        window = "AND start_ns >= {from_ns:Int64} AND start_ns <= {to_ns:Int64} "
        params["from_ns"] = (min(v.first_seen for v in values) - _MARGIN_US) * 1000
        params["to_ns"] = (max(v.last_seen for v in values) + _MARGIN_US) * 1000
    rows = executor.execute(
        f"SELECT {column} AS v FROM spans "  # noqa: S608 - fixed SQL
        "WHERE project_id IN {projects:Array(String)} AND is_deleted = 0 "
        f"{window}AND {column} IN {{asked:{array_type}}} GROUP BY v",
        params,
        timeout_ms=timeout_ms,
    ).rows
    return {row[0] for row in rows}
