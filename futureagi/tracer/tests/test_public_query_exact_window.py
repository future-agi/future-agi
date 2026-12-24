"""SQL-level exact DateTime64(6) window contracts for public Observe queries."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.services.public_query.fields import RUNS, THREADS, TRACES, parse_order
from tracer.services.public_query.translator import compile_public_filter

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
SUBSECOND_ISO = "2026-12-20T10:00:00.123456Z"
PAGE_START = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)
PAGE_END = datetime(2026, 12, 21, 0, 0, 0, tzinfo=UTC)


def _build_statement(
    kind: str,
    filters: list[dict],
) -> tuple[str, dict]:
    builder = PublicObserveQueryBuilder(project_id=PROJECT_ID, filters=filters)
    if kind == "runs":
        return builder.build_public_runs_page(
            order=parse_order(RUNS, "-start_time"),
            keyset=None,
            limit=25,
        )
    if kind == "traces":
        return builder.build_public_traces_page(
            order=parse_order(TRACES, "-start_time"),
            keyset=None,
            limit=25,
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
            metrics=["trace_count"],
            groups_limit=10,
        )
    raise AssertionError(f"unexpected statement kind {kind!r}")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("kind", "resource"),
    [
        ("runs", RUNS),
        ("traces", TRACES),
        ("threads", THREADS),
        ("daily_traces", TRACES),
        ("daily_usage", TRACES),
        ("metrics", TRACES),
    ],
)
def test_public_query_eq_start_time_renders_exact_microsecond_bounds(kind, resource):
    filters = compile_public_filter(
        resource,
        f'eq(start_time,"{SUBSECOND_ISO}")',
    )
    query, params = _build_statement(kind, filters)

    assert "fromUnixTimestamp64Micro(%(start_date_exact_us)s, 'UTC')" in query
    assert "fromUnixTimestamp64Micro(%(end_date_exact_us)s, 'UTC')" in query
    assert "%(start_date)s" not in query
    assert "%(end_date)s" not in query
    assert params["end_date_exact_us"] - params["start_date_exact_us"] == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("kind", "resource"),
    [
        ("runs", RUNS),
        ("traces", TRACES),
        ("threads", THREADS),
        ("daily_traces", TRACES),
        ("daily_usage", TRACES),
        ("metrics", TRACES),
    ],
)
def test_public_query_whole_second_bounds_keep_historical_placeholders(kind, resource):
    filters = compile_public_filter(
        resource,
        None,
        start_time=datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC),
        end_time=datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC),
    )
    query, params = _build_statement(kind, filters)

    assert "%(start_date)s" in query
    assert "%(end_date)s" in query
    assert "start_date_exact_us" not in params
    assert "end_date_exact_us" not in params


@pytest.mark.unit
def test_public_query_gt_and_lte_whole_second_use_microsecond_offset():
    whole_second = "2026-12-20T10:00:00Z"
    gt_filters = compile_public_filter(
        RUNS,
        f'gt(start_time,"{whole_second}")',
        end_time=datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC),
    )
    gt_query, gt_params = _build_statement("runs", gt_filters)
    assert "fromUnixTimestamp64Micro(%(start_date_exact_us)s, 'UTC')" in gt_query
    assert gt_params["start_date_exact_us"] % 1_000_000 == 1
    assert "end_date_exact_us" not in gt_params

    lte_filters = compile_public_filter(
        RUNS,
        f'lte(start_time,"{whole_second}")',
        start_time=datetime(2026, 12, 20, 9, 0, 0, tzinfo=UTC),
    )
    lte_query, lte_params = _build_statement("runs", lte_filters)
    assert "fromUnixTimestamp64Micro(%(end_date_exact_us)s, 'UTC')" in lte_query
    assert lte_params["end_date_exact_us"] % 1_000_000 == 1
    assert "start_date_exact_us" not in lte_params
