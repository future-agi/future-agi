"""Project and time scoping of the Observe trace list ``has_eval`` seed.

The candidate seed for "Show traces with evals" acquires roots of one slice
whose trace has a completed, live eval under one of the project's eval
configs. Its eval relation reads only the spans of that slice and the evals of
traces rooted in it, so its cost follows the project and the selected window
instead of the project's (or the organization's) whole history. No eval date
bound is applied: an eval may be written any time relative to its root. The
finite classifier still replays the unbounded relation for every candidate
before a row is published.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tracer.services.clickhouse.query_builders.base import _unix_microseconds
from tracer.services.clickhouse.v2.query_builders.observe_usage import (
    ObserveTraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.tests._ch_seed import (
    _ensure_ch_eval_logger_table,
    _get_ch_client,
    truncate_ch_eval_logger,
    truncate_ch_eval_logger_v2,
)
from tracer.views.trace import TRACE_LIST_READ_SETTINGS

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
    # Time scope: the eval side reads only traces rooted in the slice, and has
    # no date bound, so an eval written any time before or after its root
    # still seeds the trace.
    assert (
        "AND eval_scan.trace_id IN (SELECT toUUIDOrZero(eval_root.trace_id) "
        "FROM spans AS eval_root PREWHERE eval_root.project_id = %(project_id)s "
        "AND eval_root.is_deleted = 0 "
        "AND (eval_root.parent_span_id IS NULL OR eval_root.parent_span_id = '') "
        "AND eval_root.start_time >= "
        "fromUnixTimestamp64Micro(%(has_eval_root_start_us_2)s) "
        "AND eval_root.start_time < "
        "fromUnixTimestamp64Micro(%(has_eval_root_end_us_3)s))"
    ) in seed_sql
    assert "eval_scan.created_at" not in seed_sql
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


def _span(name, trace_id, span_id, parent, project_id, org_id, started):
    return {
        "id": span_id,
        "trace_id": trace_id,
        "project_id": project_id,
        "org_id": org_id,
        "parent_span_id": parent,
        "name": name,
        "observation_type": "llm" if parent else "chain",
        "start_time": started,
        "end_time": started + timedelta(seconds=1),
        "created_at": started,
        "input": "",
        "output": "",
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "eval_table", ["tracer_eval_logger", "tracer_eval_logger_v2"]
)
def test_has_eval_trace_list_is_project_and_time_scoped_on_clickhouse(
    ch_seed, settings, eval_table
) -> None:
    settings.CH25_EVAL_LOGGER_TABLE = eval_table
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
            "second_root_in_window",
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
        # The original root (and its eval) is twenty days before the window.
        "second_root_in_window": window_start - timedelta(days=20),
    }
    spans = []
    span_ids: dict[str, tuple[str, str]] = {}
    for name, trace_id in traces.items():
        root_id = uuid.uuid4().hex[:16]
        child_id = uuid.uuid4().hex[:16]
        span_ids[name] = (root_id, child_id)
        spans.append(
            _span(
                f"{name}-root",
                trace_id,
                root_id,
                None,
                project_id,
                org_id,
                root_start[name],
            )
        )
        spans.append(
            _span(
                f"{name}-child",
                trace_id,
                child_id,
                root_id,
                project_id,
                org_id,
                root_start[name] + timedelta(seconds=1),
            )
        )
    # A later parentless span of the same trace lands inside the window.
    spans.append(
        _span(
            "second_root_in_window-late-root",
            traces["second_root_in_window"],
            uuid.uuid4().hex[:16],
            None,
            project_id,
            org_id,
            at(80),
        )
    )
    # The same trace id also lives in another project, with that project's
    # own eval config.
    spans.append(
        _span(
            "copy-root",
            traces["other_project_eval"],
            uuid.uuid4().hex[:16],
            None,
            other_project_id,
            org_id,
            root_start["other_project_eval"],
        )
    )
    ch_seed(spans)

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
        # Ten days before its own root (a client clock running ahead).
        eval_row(
            "eval_before_root",
            config=config_id,
            created_at=root_start["eval_before_root"] - timedelta(days=10),
        ),
        # Scores the original root, twenty days before the window opens.
        eval_row(
            "second_root_in_window",
            config=config_id,
            created_at=root_start["second_root_in_window"] + timedelta(hours=1),
        ),
    ]
    truncate_eval_table = (
        truncate_ch_eval_logger_v2
        if eval_table.endswith("_v2")
        else truncate_ch_eval_logger
    )
    client = _get_ch_client()
    try:
        if eval_table == "tracer_eval_logger":
            _ensure_ch_eval_logger_table(client)
        _insert(client, eval_table, eval_rows)
    finally:
        client.close()

    expected = {
        traces[name]
        for name in (
            "fresh_eval",
            "late_eval",
            "child_eval",
            "eval_before_root",
            "second_root_in_window",
        )
    }
    try:
        analytics = V2AnalyticsQueryService()
        seed_builder = _observe_builder(
            project_id, [config_id], request_start, request_end
        )
        seed_sql, seed_params = seed_builder.build_filter_candidate_seed_page(
            slice_start=request_start, slice_end=request_end, limit=100
        )
        seeded = {
            str(row["trace_id"])
            for row in analytics.execute_ch_query(
                seed_sql, seed_params, timeout_ms=30_000
            ).data
        }
        # The seed is the only source of list candidates, so every listable
        # trace must be in it, however long before or after its root the eval
        # was written. Another project's eval, a tombstoned eval, a root
        # outside the window and a trace without evals stay out.
        assert seeded == expected

        # End to end through the list's own bounded walk: seed slices plus
        # the unbounded latest-state classifier.
        list_filters = [
            _time_filter(request_start, request_end),
            _has_eval_filter(),
        ]
        page = read_bounded_filter_page(
            builder=_observe_builder(
                project_id, [config_id], request_start, request_end
            ),
            analytics=analytics,
            filters=list_filters,
            key_field="trace_id",
            page_number=0,
            page_size=30,
            deadline_ms=30_000,
            read_settings=TRACE_LIST_READ_SETTINGS,
        )
        assert page.complete is True
        assert page.error_code is None
        assert {str(row["trace_id"]) for row in page.rows} == expected
    finally:
        truncate_eval_table()
