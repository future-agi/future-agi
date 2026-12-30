"""The time window of skill evidence reads, and its bound parameters.

A skill load counts by when its span started, exactly: the window is half
open, in epoch nanoseconds, with every time filter of the request applied.
Only which loads are admitted depends on it. What is read about the traces they
are in (roots, cost, tokens) is never clipped to it.

Needs neither Django nor a server.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

WINDOW_START = "skill_window_start_ns"
WINDOW_END = "skill_window_end_ns"
WINDOW_BOUNDS = (
    f"start_ns >= {{{WINDOW_START}:Int64}} AND start_ns < {{{WINDOW_END}:Int64}}"
)
DEFAULT_LOOKBACK = timedelta(days=30)
_PRECISION = timedelta(microseconds=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_NOT_START_TIME = frozenset({"SPAN_ATTRIBUTE", "EVAL_METRIC", "ANNOTATION"})


def _ns(value: datetime) -> int:
    delta = value - _EPOCH
    seconds = delta.days * 86_400 + delta.seconds
    return (seconds * 1_000_000 + delta.microseconds) * 1000


def _time(value: Any) -> datetime:
    """An aware UTC datetime; a naive one is UTC. ``ValueError`` for no time."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("A time filter needs an ISO-8601 timestamp.")
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _pair(value: Any) -> tuple[datetime, datetime]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("A time range needs two ISO-8601 timestamps.")
    lower, upper = _time(value[0]), _time(value[1])
    if lower > upper:
        raise ValueError("A time range must start before it ends.")
    return lower, upper


def is_time_filter(item: Any) -> bool:
    """Whether ``item`` filters on when the span started."""
    if not isinstance(item, Mapping):
        return False
    config = item.get("filter_config") or item.get("filterConfig") or {}
    column = item.get("column_id") or item.get("columnId")
    kind = str(config.get("col_type") or config.get("colType") or "").upper()
    return column in {"created_at", "start_time"} and kind not in _NOT_START_TIME


def bind_outer_skill_bounds(query: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """``params`` with the skill window bound to the enclosing query's dates.

    A skill fragment embedded in another builder's statement carries
    ``WINDOW_BOUNDS`` but not the dates. The owner of the statement has them as
    ``start_date`` and ``end_date``, or as ``start_ns`` and ``end_ns``. An
    explicit window is kept, and a query that needs none is left alone. Where
    an endpoint is not known yet nothing is bound: the client then refuses the
    statement, and it never runs over a guessed window.
    """
    params = dict(params)
    wanted = {"start": WINDOW_START, "end": WINDOW_END}
    missing = {
        edge: name
        for edge, name in wanted.items()
        if name not in params and f"{{{name}:" in query
    }
    binds = {}
    for edge, name in missing.items():
        if params.get(f"{edge}_date") is not None:
            binds[name] = _ns(_time(params[f"{edge}_date"]))
        elif params.get(f"{edge}_ns") is not None:
            binds[name] = int(params[f"{edge}_ns"])
        else:
            return params
    return {**params, **binds}


@dataclass(frozen=True)
class SkillEvidenceWindow:
    """Which loads are admitted: ``condition`` over span rows, with ``params``
    to bind once on the statement that holds it."""

    condition: str
    params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_bounds(
        cls, start: datetime, end: datetime, filters: Iterable[Mapping[str, Any]] = ()
    ) -> SkillEvidenceWindow:
        """``[start, end)``, narrowed by every time filter of ``filters``."""
        return cls._narrowed(_time(start), _time(end), filters)

    @classmethod
    def from_filters(cls, filters: Iterable[Mapping[str, Any]]) -> SkillEvidenceWindow:
        """The window ``filters`` give; an open side ends now, or starts
        ``DEFAULT_LOOKBACK`` before now."""
        now = datetime.now(UTC)
        filters = list(filters)
        ops = {
            (item.get("filter_config") or item.get("filterConfig") or {}).get(
                "filter_op"
            )
            for item in filters
            if is_time_filter(item)
        }
        bounded_below = ops & {
            "equals",
            "between",
            "greater_than",
            "greater_than_or_equal",
        }
        bounded_above = ops & {"equals", "between", "less_than", "less_than_or_equal"}
        return cls._narrowed(
            _EPOCH if bounded_below else now - DEFAULT_LOOKBACK,
            datetime(2262, 1, 1, tzinfo=UTC) if bounded_above else now,
            filters,
        )

    @classmethod
    def _narrowed(
        cls, start: datetime, end: datetime, filters: Iterable[Mapping[str, Any]]
    ) -> SkillEvidenceWindow:
        excluded: list[tuple[datetime, datetime]] = []
        for item in filters:
            if not is_time_filter(item):
                continue
            config = item.get("filter_config") or item.get("filterConfig") or {}
            op = config.get("filter_op") or config.get("filterOp")
            value = config.get("filter_value", config.get("filterValue"))
            if op == "is_not_null":
                continue
            if op == "is_null":
                end = start  # every span has a start time
            elif op == "not_between":
                excluded.append(_pair(value))
            elif op == "between":
                lower, upper = _pair(value)
                start, end = max(start, lower), min(end, upper)
            elif op == "not_equals":
                excluded.append((_time(value), _time(value) + _PRECISION))
            elif op == "equals":
                start = max(start, _time(value))
                end = min(end, _time(value) + _PRECISION)
            elif op == "greater_than":
                start = max(start, _time(value) + _PRECISION)
            elif op == "greater_than_or_equal":
                start = max(start, _time(value))
            elif op == "less_than":
                end = min(end, _time(value))
            elif op == "less_than_or_equal":
                end = min(end, _time(value) + _PRECISION)
            else:
                raise ValueError(f"Unsupported time filter operator {op!r}.")
        if start >= end:
            return cls("0 = 1", {WINDOW_START: _ns(start), WINDOW_END: _ns(start)})
        params = {WINDOW_START: _ns(start), WINDOW_END: _ns(end)}
        condition = WINDOW_BOUNDS
        for index, (lower, upper) in enumerate(excluded):
            below, above = (
                f"skill_excluded_{index}_start",
                f"skill_excluded_{index}_end",
            )
            params[below], params[above] = _ns(lower), _ns(upper)
            condition += (
                f" AND (start_ns < {{{below}:Int64}} OR start_ns >= {{{above}:Int64}})"
            )
        return cls(condition, params)


__all__ = [
    "WINDOW_BOUNDS",
    "WINDOW_END",
    "WINDOW_START",
    "SkillEvidenceWindow",
    "bind_outer_skill_bounds",
    "is_time_filter",
]
