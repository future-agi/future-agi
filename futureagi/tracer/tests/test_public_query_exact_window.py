"""Exact window contracts for public Observe queries.

A filter time is a whole microsecond, and spans are stored by nanosecond. Each
statement must take the asked microsecond whole and nothing beside it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.services.public_query.fields import RUNS, THREADS, TRACES, parse_order
from tracer.services.public_query.translator import compile_public_filter

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
SUBSECOND = datetime(2026, 12, 20, 10, 0, 0, 123456, tzinfo=UTC)
WHOLE_SECOND = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
PAGE_START = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)
PAGE_END = datetime(2026, 12, 21, 0, 0, 0, tzinfo=UTC)
MICROSECOND = 1_000
KINDS = [
    ("runs", RUNS),
    ("traces", TRACES),
    ("threads", THREADS),
    ("daily_traces", TRACES),
    ("daily_usage", TRACES),
    ("metrics", TRACES),
]


def _ns(moment: datetime) -> int:
    since = moment - datetime(1970, 1, 1, tzinfo=UTC)
    seconds = since.days * 86_400 + since.seconds
    return (seconds * 1_000_000 + since.microseconds) * 1_000


def _build_statement(kind: str, filters: list[dict]) -> tuple[str, dict]:
    builder = PublicObserveQueryBuilder(project_id=PROJECT_ID, filters=filters)
    if kind in {"runs", "traces"}:
        resource = RUNS if kind == "runs" else TRACES
        return builder.build_page(
            order=parse_order(resource, "-start_time"),
            keyset=None,
            limit=25,
            roots_only=kind == "traces",
        )
    if kind == "threads":
        return builder.build_public_threads_page(
            order=parse_order(THREADS, "-start_time"),
            keyset=None,
            limit=25,
        )
    if kind == "daily_traces":
        return builder.build_public_daily_traces(
            page_start=PAGE_START,
            page_end=PAGE_END,
        )
    if kind == "daily_usage":
        return builder.build_public_daily_usage(
            page_start=PAGE_START,
            page_end=PAGE_END,
        )
    if kind == "metrics":
        return builder.build_public_metrics(
            start=PAGE_START,
            end=PAGE_END,
            interval="day",
            group=None,
            group_key=None,
            groups=None,
            limit=10,
        )
    raise AssertionError(f"unexpected statement kind {kind!r}")


def _assert_window(kind: str, filters: list[dict], start: int, end: int) -> None:
    query, params = _build_statement(kind, filters)
    assert "start_ns >= {window_start:Int64}" in query
    assert "start_ns < {window_end:Int64}" in query
    assert (params["window_start"], params["window_end"]) == (start, end)


@pytest.mark.parametrize(("kind", "resource"), KINDS)
def test_an_equal_start_time_is_its_whole_microsecond(kind, resource):
    asked = SUBSECOND.isoformat().replace("+00:00", "Z")
    filters = compile_public_filter(resource, f'eq(start_time,"{asked}")')
    start = _ns(SUBSECOND)
    _assert_window(kind, filters, start, start + MICROSECOND)


@pytest.mark.parametrize(("kind", "resource"), KINDS)
def test_the_window_of_the_request_ends_before_its_end(kind, resource):
    end = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    filters = compile_public_filter(
        resource, None, start_time=WHOLE_SECOND, end_time=end
    )
    _assert_window(kind, filters, _ns(WHOLE_SECOND), _ns(end))


def test_greater_leaves_the_microsecond_out_and_less_or_equal_takes_it():
    asked = "2026-12-20T10:00:00Z"
    end = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    after = compile_public_filter(RUNS, f'gt(start_time,"{asked}")', end_time=end)
    _assert_window("runs", after, _ns(WHOLE_SECOND) + MICROSECOND, _ns(end))

    start = datetime(2026, 12, 20, 9, 0, 0, tzinfo=UTC)
    until = compile_public_filter(RUNS, f'lte(start_time,"{asked}")', start_time=start)
    _assert_window("runs", until, _ns(start), _ns(WHOLE_SECOND) + MICROSECOND)
