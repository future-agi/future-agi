"""Project and time scoping of the Observe trace list ``has_eval`` seed.

The candidate seed for "Show traces with evals" acquires roots of one slice
whose trace has a completed, live eval under one of the project's eval
configs. Its eval relation reads only the spans of that slice and the evals
written since seven days before it, so its cost follows the project and the
selected window instead of the project's (or the organization's) whole
history. The finite classifier still replays the unbounded relation for every
candidate before a row is published.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tracer.services.clickhouse.eval_logger_table import eval_logger_source
from tracer.services.clickhouse.query_builders.base import _unix_microseconds
from tracer.services.clickhouse.v2.query_builders.observe_usage import (
    ObserveTraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.tests._ch_seed import (
    _ensure_ch_eval_logger_table,
    _get_ch_client,
    seed_ch_spans,
)

SHAPE_PROJECT_ID = "00000000-0000-4000-8000-0000000000e1"
SHAPE_CONFIG_ID = "00000000-0000-4000-8000-0000000000e2"
SHAPE_END = datetime(2026, 3, 1)


def _time_filter(start: datetime, end: datetime) -> dict[str, Any]:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


def _has_eval_filter(value: bool = True) -> dict[str, Any]:
    return {
        "column_id": "has_eval",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": value,
        },
    }


def _has_annotation_filter() -> dict[str, Any]:
    return {
        "column_id": "has_annotation",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    }


def _observe_builder(project_id, config_ids, start, end, *extra):
    return ObserveTraceListQueryBuilderV2(
        project_id=project_id,
        filters=[_time_filter(start, end), *(extra or (_has_eval_filter(),))],
        page_number=0,
        page_size=30,
        eval_config_ids=list(config_ids),
        annotation_label_ids=[],
        eval_count_mode=True,
    )


def test_has_eval_seed_reads_only_its_slice_and_project_configs() -> None:
    start = SHAPE_END - timedelta(days=30)
    slice_start = SHAPE_END - timedelta(days=1)
    builder = _observe_builder(SHAPE_PROJECT_ID, [SHAPE_CONFIG_ID], start, SHAPE_END)

    seed_sql, seed_params = builder.build_filter_candidate_seed_page(
        slice_start=slice_start, slice_end=SHAPE_END, limit=31
    )

    # Project scope: only this project's configs, and only its spans.
    assert "eval_scan.custom_eval_config_id IN %(project_eval_cfg_1)s" in seed_sql
    assert seed_params["project_eval_cfg_1"] == (SHAPE_CONFIG_ID,)
    assert "sp.project_id = %(project_id)s" in seed_sql
    # Time scope: the eval side has a lower bound seven days before the slice,
    # and no upper bound because evals are written after their root.
    assert (
        "AND eval_scan.created_at >= "
        "fromUnixTimestamp64Micro(%(has_eval_root_start_us_2)s) - INTERVAL 7 DAY"
    ) in seed_sql
    assert "eval_scan.created_at <" not in seed_sql
    # The span side of the join reads the slice only.
    assert (
        "AND sp.start_time >= fromUnixTimestamp64Micro(%(has_eval_root_start_us_2)s) "
        "AND sp.start_time < fromUnixTimestamp64Micro(%(has_eval_root_end_us_3)s)"
    ) in seed_sql
    assert seed_params["has_eval_root_start_us_2"] == _unix_microseconds(slice_start)
    assert seed_params["has_eval_root_end_us_3"] == _unix_microseconds(SHAPE_END)
    assert seed_params["filter_slice_start_us"] == _unix_microseconds(slice_start)

    # A second statement for an older slice carries that slice's own bounds.
    older_sql, older_params = builder.build_filter_candidate_seed_page(
        slice_start=slice_start - timedelta(days=2),
        slice_end=slice_start,
        limit=31,
    )
    assert older_params["has_eval_root_start_us_2"] == _unix_microseconds(
        slice_start - timedelta(days=2)
    )
    assert older_params["has_eval_root_end_us_3"] == _unix_microseconds(slice_start)
    assert "has_eval_root_start_us_2" in older_sql


def test_has_eval_classifier_bounds_the_span_join_by_candidates_only() -> None:
    builder = _observe_builder(
        SHAPE_PROJECT_ID,
        [SHAPE_CONFIG_ID],
        SHAPE_END - timedelta(days=30),
        SHAPE_END,
    )

    match_sql, match_params = builder.build_filter_match_query(["trace-a", "trace-b"])

    assert "toString(eval_scan.trace_id) IN %(candidate_trace_ids)s" in match_sql
    assert "AND sp.trace_id IN %(candidate_trace_ids)s" in match_sql
    # Publication replays the complete relation: no slice or date bound.
    assert "has_eval_root_start_us" not in match_sql
    assert "eval_scan.created_at >=" not in match_sql
    assert match_params["candidate_trace_ids"] == ("trace-a", "trace-b")


def test_has_eval_seed_walk_opens_at_one_day_and_widens_to_the_window() -> None:
    long_builder = _observe_builder(
        SHAPE_PROJECT_ID,
        [SHAPE_CONFIG_ID],
        SHAPE_END - timedelta(days=30),
        SHAPE_END,
    )
    assert long_builder.recommended_filter_initial_slice_width() == timedelta(days=1)
    assert long_builder.recommended_filter_max_slice_width() == timedelta(days=30)

    short_builder = _observe_builder(
        SHAPE_PROJECT_ID,
        [SHAPE_CONFIG_ID],
        SHAPE_END - timedelta(hours=6),
        SHAPE_END,
    )
    assert short_builder.recommended_filter_initial_slice_width() == timedelta(
        hours=6
    )


def test_has_annotation_seed_is_not_time_scoped() -> None:
    label_id = "00000000-0000-4000-8000-0000000000e3"
    builder = TraceListQueryBuilderV2(
        project_id=SHAPE_PROJECT_ID,
        filters=[
            _time_filter(SHAPE_END - timedelta(days=30), SHAPE_END),
            _has_annotation_filter(),
        ],
        annotation_label_ids=[label_id],
    )

    seed_sql, seed_params = builder.build_filter_candidate_seed_page(
        slice_start=SHAPE_END - timedelta(days=30), slice_end=SHAPE_END, limit=31
    )

    assert builder.recommended_filter_initial_slice_width() == timedelta(days=30)
    assert "has_eval_root_start_us" not in seed_sql
    assert not any(key.startswith("has_eval_root") for key in seed_params)


def _insert(client, table: str, rows: list[dict[str, Any]]) -> None:
    columns = list(rows[0])
    client.insert(
        table, [[row[c] for c in columns] for row in rows], column_names=columns
    )


@pytest.mark.django_db
def test_has_eval_seed_is_project_and_time_scoped_on_clickhouse(ch_seed) -> None:
    project_id = str(uuid.uuid4())
    other_project_id = str(uuid.uuid4())
    config_id = str(uuid.uuid4())
    other_config_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    now = datetime.now(UTC).replace(microsecond=0)
    window_start = now - timedelta(days=40)
    window_end = now - timedelta(days=30)
    # Builders take the naive UTC datetimes the request parser produces.
    request_start = window_start.replace(tzinfo=None)
    request_end = window_end.replace(tzinfo=None)

    def at(hours: float) -> datetime:
        return window_start + timedelta(hours=hours)

    traces = {
        name: str(uuid.uuid4())
        for name in (
            "fresh_eval",
            "late_eval",
            "child_eval",
            "other_project_eval",
            "tombstoned_eval",
            "root_before_window",
            "no_eval",
            "eval_before_root",
        )
    }
    root_start = {
        "fresh_eval": at(10),
        "late_eval": at(20),
        "child_eval": at(30),
        "other_project_eval": at(40),
        "tombstoned_eval": at(50),
        "root_before_window": window_start - timedelta(days=2),
        "no_eval": at(60),
        "eval_before_root": at(70),
    }
    spans = []
    span_ids: dict[str, tuple[str, str]] = {}
    for name, trace_id in traces.items():
        root_id = uuid.uuid4().hex[:16]
        child_id = uuid.uuid4().hex[:16]
        span_ids[name] = (root_id, child_id)
        for span_id, parent, offset in (
            (root_id, None, 0),
            (child_id, root_id, 1),
        ):
            started = root_start[name] + timedelta(seconds=offset)
            spans.append(
                {
                    "id": span_id,
                    "trace_id": trace_id,
                    "project_id": project_id,
                    "org_id": org_id,
                    "parent_span_id": parent,
                    "name": f"{name}-{'child' if parent else 'root'}",
                    "observation_type": "llm" if parent else "chain",
                    "start_time": started,
                    "end_time": started + timedelta(seconds=1),
                    "created_at": started,
                    "input": "",
                    "output": "",
                }
            )
    # The same trace id also lives in another project, with that project's
    # own eval config.
    other_root = uuid.uuid4().hex[:16]
    spans.append(
        {
            "id": other_root,
            "trace_id": traces["other_project_eval"],
            "project_id": other_project_id,
            "org_id": org_id,
            "parent_span_id": None,
            "name": "copy-root",
            "observation_type": "chain",
            "start_time": root_start["other_project_eval"],
            "end_time": root_start["other_project_eval"] + timedelta(seconds=1),
            "created_at": root_start["other_project_eval"],
            "input": "",
            "output": "",
        }
    )
    seed_ch_spans(spans)

    eval_table, _ = eval_logger_source()
    tombstone_column = "is_deleted" if eval_table.endswith("_v2") else "deleted"

    def eval_row(name, *, config, created_at, child=False, tombstone=False):
        root_id, child_id = span_ids[name]
        return {
            "id": uuid.uuid4(),
            "trace_id": uuid.UUID(traces[name]),
            "observation_span_id": child_id if child else root_id,
            "target_type": "span",
            "custom_eval_config_id": uuid.UUID(config),
            "output_float": 0.5,
            "error": 0,
            "created_at": created_at,
            tombstone_column: 1 if tombstone else 0,
        }

    eval_rows = [
        eval_row("fresh_eval", config=config_id, created_at=at(11)),
        # Written weeks after its root, after the window itself has closed.
        eval_row(
            "late_eval", config=config_id, created_at=window_end + timedelta(days=25)
        ),
        eval_row("child_eval", config=config_id, created_at=at(31), child=True),
        eval_row("other_project_eval", config=other_config_id, created_at=at(41)),
        eval_row(
            "tombstoned_eval", config=config_id, created_at=at(51), tombstone=True
        ),
        eval_row(
            "root_before_window",
            config=config_id,
            created_at=root_start["root_before_window"] + timedelta(hours=1),
        ),
        # Ten days before its own root: outside the seven-day skew allowance.
        eval_row(
            "eval_before_root",
            config=config_id,
            created_at=root_start["eval_before_root"] - timedelta(days=10),
        ),
    ]
    client = _get_ch_client()
    try:
        if eval_table == "tracer_eval_logger":
            _ensure_ch_eval_logger_table(client)
        _insert(client, eval_table, eval_rows)
    finally:
        client.close()

    analytics = V2AnalyticsQueryService()
    builder = _observe_builder(project_id, [config_id], request_start, request_end)
    seed_sql, seed_params = builder.build_filter_candidate_seed_page(
        slice_start=request_start, slice_end=request_end, limit=100
    )
    seeded = {
        str(row["trace_id"])
        for row in analytics.execute_ch_query(
            seed_sql, seed_params, timeout_ms=30_000
        ).data
    }

    assert seeded == {
        traces["fresh_eval"],
        traces["late_eval"],
        traces["child_eval"],
    }

    # The classifier is not time scoped: it still sees an eval written before
    # the seven-day allowance once the trace is a candidate, and it never
    # admits another project's eval or a tombstoned one.
    match_builder = _observe_builder(
        project_id, [config_id], request_start, request_end
    )
    candidates = [
        traces[name]
        for name in (
            "fresh_eval",
            "late_eval",
            "child_eval",
            "other_project_eval",
            "tombstoned_eval",
            "no_eval",
            "eval_before_root",
        )
    ]
    match_sql, match_params = match_builder.build_filter_match_query(candidates)
    matched = {
        str(row["trace_id"])
        for row in analytics.execute_ch_query(
            match_sql, match_params, timeout_ms=30_000
        ).data
    }

    assert matched == {
        traces["fresh_eval"],
        traces["late_eval"],
        traces["child_eval"],
        traces["eval_before_root"],
    }
