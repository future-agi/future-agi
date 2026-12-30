"""Read a namespace of any size in slices of its sort key.

TrajectDB loads every row that the pushed-down part of a statement matches
before it filters, sorts, counts or limits them, and refuses the statement once
those rows pass the query memory budget (256 MiB by default, about 150,000 metric
rows; even ``SELECT 1 ... LIMIT 1`` counts them all). In a ReplacingMergeTree
table only predicates on sort-key columns are pushed down. A read of a whole
project therefore walks one sort-key column in ``(lower, upper]`` slices: it
starts with everything and halves a slice only when the server refuses it, so a
small project costs one statement and a large one a few more.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from os.path import commonprefix
from typing import Any, TypeVar

from tracer.services.derived_metrics.storage import MetricTable
from tracer.services.trajectdb.errors import TrajectDbRateLimitError

T = TypeVar("T")
Row = dict[str, Any]
Bounds = tuple[Any, Any]

MEMORY_LIMIT_CODE = 241
# A slice is cut to about this many pages: each page still loads what is left of
# its slice.
PAGES_PER_SLICE = 4
_KEY_NAMES = ("unit_id", "trace_id", "bucket_start", "group_key", "run_id")
# Text positions are numbers in base 95: the printable ASCII characters.
_FIRST, _BASE, _DIGITS = 32, 95, 12
_EARLIEST = datetime(1970, 1, 1, tzinfo=UTC)
_LATEST = datetime(2100, 1, 1, tzinfo=UTC)
_SHORTEST = timedelta(minutes=15)


def slice_column(table: MetricTable) -> str:
    """The sort-key column that spreads a table's rows best."""
    return [name for name in _KEY_NAMES if name in table.order_by][0]


def too_large(error: BaseException | None) -> bool:
    """Whether the server refused a statement for the rows it matched.

    A reader may have wrapped the client's error in one of its own.
    """
    while error is not None:
        if isinstance(error, TrajectDbRateLimitError):
            return error.code == MEMORY_LIMIT_CODE
        error = error.__cause__
    return False


def range_clause(column: str, bounds: Bounds, name: str) -> tuple[str, dict[str, Any]]:
    """``(lower, upper]`` of a column; ``None`` leaves that side open."""
    lower, upper = bounds
    clauses, params = [], {}
    if lower is not None:
        clauses.append(f"{column} > %({name}_lower)s")
        params[f"{name}_lower"] = lower
    if upper is not None:
        clauses.append(f"{column} <= %({name}_upper)s")
        params[f"{name}_upper"] = upper
    return " AND ".join(clauses) or "1", params


def _number(text: str) -> int:
    value = 0
    for index in range(_DIGITS):
        digit = ord(text[index]) - _FIRST if index < len(text) else 0
        value = value * _BASE + min(max(digit, 0), _BASE - 1)
    return value


def _text(value: int) -> str:
    digits = []
    for _ in range(_DIGITS):
        value, digit = divmod(value, _BASE)
        digits.append(chr(digit + _FIRST))
    return "".join(reversed(digits)).rstrip(" ")


def _between(low: Any, high: Any, locate: Callable[[int, int], int]) -> Any:
    """A key at ``locate(low, high)``, or None if none lies strictly between."""
    if isinstance(low, datetime) or isinstance(high, datetime):
        start, end = low or _EARLIEST, high or _LATEST
        if end - start <= _SHORTEST:
            return None
        quarters = locate(0, (end - start) // _SHORTEST)
        found = start + quarters * _SHORTEST
        return found if start < found < end else None
    start, end = low or "", high if high is not None else "\x7f"
    shared = commonprefix([start, end])
    first, last = _number(start[len(shared) :]), _number(end[len(shared) :])
    found = shared + _text(locate(first, last))
    return found if start < found < end else None


def middle(low: Any, high: Any) -> Any:
    return _between(low, high, lambda first, last: (first + last) // 2)


def _ahead(first: Any, last: Any, high: Any, times: int) -> Any:
    """The key ``times`` as far past ``last`` as ``first`` is before it.

    None where that is not below ``high``: keys are spread evenly enough for a
    guess, and a wrong one only costs a statement.
    """
    if type(first) is not type(last) or not first < last:
        return None
    if isinstance(first, datetime):
        end = last + times * (last - first)
    else:
        shared = commonprefix([first, last])
        start, stop = _number(first[len(shared) :]), _number(last[len(shared) :])
        reach = stop + times * (stop - start)
        if reach >= _BASE**_DIGITS:
            return None
        end = shared + _text(reach)
    return end if end > last and (high is None or end < high) else None


def slices(
    read: Callable[[Bounds], T], *, bounds: Bounds = (None, None), kind: str = "String"
) -> Iterator[T]:
    """``read`` of every slice of ``bounds``, in key order."""
    lower, pending = bounds[0], [bounds[1]]
    while pending:
        upper = pending[-1]
        try:
            result = read((lower, upper))
        except Exception as error:  # noqa: BLE001 - _split raises any other one
            pending.append(_split(error, lower, upper, kind))
            continue
        yield result
        lower = pending.pop()


def _split(error: Exception, lower: Any, upper: Any, kind: str) -> Any:
    if not too_large(error):
        raise error
    if kind == "DateTime64":
        lower, upper = lower or _EARLIEST, upper or _LATEST
    pivot = middle(lower, upper)
    if pivot is None:
        # One key alone holds more rows than the server loads for a statement.
        raise error
    return pivot


def paged_slices(
    read: Callable[[Mapping[str, Any] | None, Bounds], list[Row]],
    column: str,
    keys: tuple[str, ...],
    *,
    page_rows: int,
    after: Mapping[str, Any] | None = None,
    bounds: Bounds = (None, None),
    kind: str = "String",
) -> Iterator[list[Row]]:
    """Complete pages in the order of ``keys``, whose first is ``column``.

    ``read(after, bounds)`` returns at most ``page_rows`` rows after a cursor.
    """
    lower, pending, cursor = bounds[0], [bounds[1]], after
    first = None  # the first key of the slice, once it has filled a page
    while pending:
        upper = pending[-1]
        try:
            page = read(cursor, (lower, upper))
        except Exception as error:  # noqa: BLE001 - _split raises any other one
            low = cursor[column] if cursor else lower
            pending.append(_split(error, low, upper, kind))
            continue
        if page:
            yield page
        if len(page) == page_rows:
            cursor = {key: page[-1][key] for key in keys}
            if first is None:
                first = page[0][column]
                closer = _ahead(first, page[-1][column], upper, PAGES_PER_SLICE - 1)
                if closer is not None:
                    pending.append(closer)
            continue
        lower, cursor = pending.pop(), None
        if first is not None and pending:
            # Expect the next stretch of keys to be as full as this one was.
            closer = _ahead(first, lower, pending[-1], 1)
            if closer is not None:
                pending.append(closer)
        first = None
