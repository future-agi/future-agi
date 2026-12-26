"""ClickHouse 25.3 execution tests for dashboard saved_tags grouping and filtering."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.clickhouse.schema import (
    CDC_USAGE_APICALLLOG,
    _to_single_node_engine,
)
from tracer.services.clickhouse.v2 import saved_tags_writer
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.clickhouse.v2.saved_tags_guard import clear_saved_tags_table_cache
from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_SPAN,
    ENTITY_TRACE,
    SAVED_TAGS_COLUMNS,
    build_saved_tags_row,
    database_clock_now,
    write_saved_tags,
)
from tracer.tests._ch_seed import seed_ch_spans

pytestmark = pytest.mark.django_db

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
ORGANIZATION_ID = str(uuid4())


@pytest.fixture(autouse=True)
def _saved_tags_on(settings):
    settings.FI_SAVED_TAGS_ENABLED = True
    clear_saved_tags_table_cache()
    yield
    clear_saved_tags_table_cache()


@pytest.fixture(scope="module")
def ch():
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_owned_database,
        _open_ch_test_http_client,
        _open_ch_test_native_client,
    )

    with _ch_test_owned_database("test_dashboard_saved_tags_") as database:
        _ch_test_apply_v2_schema(database)
        http = _open_ch_test_http_client(database=database)
        native = _open_ch_test_native_client(database=database, owned_database=database)
        try:
            yield SimpleNamespace(http=http, native=native)
        finally:
            http.close()
            native.disconnect()


@pytest.fixture
def saved_ch(ch, monkeypatch):
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: ch.http)
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)
    return ch


def test_dashboard_raw_and_filtered_tag_queries_execute_on_ch25(saved_ch):
    project_id = str(uuid4())
    span_replaced = uuid4().hex[:16]
    span_cleared = uuid4().hex[:16]
    span_trace_tagged = uuid4().hex[:16]
    trace_a = str(uuid4())
    trace_b = str(uuid4())
    trace_c = str(uuid4())

    seed_ch_spans(
        [
            {
                "project_id": project_id,
                "trace_id": trace_a,
                "id": span_replaced,
                "parent_span_id": "",
                "name": "span-a",
                "status": "OK",
                "observation_type": "llm",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": START,
                "updated_at": START,
                "tags": ["ingested-old"],
            },
            {
                "project_id": project_id,
                "trace_id": trace_b,
                "id": span_cleared,
                "parent_span_id": "",
                "name": "span-b",
                "status": "OK",
                "observation_type": "llm",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": START,
                "updated_at": START,
                "tags": ["ingested-cleared"],
            },
            {
                "project_id": project_id,
                "trace_id": trace_c,
                "id": span_trace_tagged,
                "parent_span_id": "",
                "name": "span-c",
                "status": "OK",
                "observation_type": "llm",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": START,
                "updated_at": START,
                "tags": [],
            },
        ],
        client=saved_ch.http,
        version_from_created_at=True,
    )

    write_saved_tags(
        project_id=project_id,
        entity_type=ENTITY_SPAN,
        entity_id=span_replaced,
        tags=[{"name": "saved-span", "color": "#22c55e"}],
        organization_id=ORGANIZATION_ID,
    )
    write_saved_tags(
        project_id=project_id,
        entity_type=ENTITY_SPAN,
        entity_id=span_cleared,
        tags=[],
        organization_id=ORGANIZATION_ID,
    )
    write_saved_tags(
        project_id=project_id,
        entity_type=ENTITY_TRACE,
        entity_id=trace_c,
        tags=["saved-trace"],
        organization_id=ORGANIZATION_ID,
    )

    base_config = {
        "workflow": "observability",
        "project_ids": [project_id],
        "organization_id": ORGANIZATION_ID,
        "workspace_id": str(uuid4()),
        "time_range": {
            "custom_start": (START - timedelta(hours=1)).isoformat(),
            "custom_end": (START + timedelta(hours=1)).isoformat(),
        },
        "granularity": "day",
        "metrics": [
            {
                "name": "span_count",
                "type": "system_metric",
                "aggregation": "count",
            }
        ],
    }

    bd_sql, bd_params, _ = DashboardQueryBuilderV2(
        {
            **base_config,
            "breakdowns": [{"type": "system_metric", "name": "tag"}],
            "filters": [],
        }
    ).build_all_queries()[0]
    bd_rows = saved_ch.native.execute(bd_sql, bd_params)
    counts_by_tag = {row[1]: row[2] for row in bd_rows}
    assert counts_by_tag == {"saved-span": 1, "saved-trace": 1}

    flt_sql, flt_params, _ = DashboardQueryBuilderV2(
        {
            **base_config,
            "breakdowns": [],
            "filters": [
                {
                    "source": "traces",
                    "metric_type": "system_metric",
                    "metric_name": "tag",
                    "operator": "equal_to",
                    "value": "saved-span",
                }
            ],
        }
    ).build_all_queries()[0]
    flt_rows = saved_ch.native.execute(flt_sql, flt_params)
    assert len(flt_rows) == 1
    assert flt_rows[0][1] == 1


def _span_row(project_id: str, trace_id: str, span_id: str, tags: list[str]) -> dict:
    return {
        "project_id": project_id,
        "trace_id": trace_id,
        "id": span_id,
        "parent_span_id": "",
        "name": f"span-{span_id[:4]}",
        "status": "OK",
        "observation_type": "llm",
        "service_name": "svc",
        "start_time": START,
        "end_time": START + timedelta(milliseconds=50),
        "created_at": START,
        "updated_at": START,
        "tags": tags,
    }


def _tombstone_saved_tags(ch, *, project_id: str, entity_type: str, entity_id: str):
    """Delete a saved row: a later ``is_deleted = 1`` version of the same key."""
    row = build_saved_tags_row(
        project_id=project_id,
        entity_type=entity_type,
        entity_id=entity_id,
        tags=[],
        organization_id=ORGANIZATION_ID,
        version=database_clock_now() + timedelta(seconds=5),
    )
    row[-1] = 1
    ch.http.insert("saved_tags", [row], column_names=list(SAVED_TAGS_COLUMNS))


@pytest.fixture
def latest_state_project(saved_ch):
    """One project covering each saved-tags rule, plus a second project's
    saved trace row for a trace id the first project uses."""
    project_id = str(uuid4())
    other_project_id = str(uuid4())
    span_object = uuid4().hex[:16]
    span_string = uuid4().hex[:16]
    span_cleared = uuid4().hex[:16]
    span_tombstoned = uuid4().hex[:16]
    span_merged = uuid4().hex[:16]
    traces = [str(uuid4()) for _ in range(5)]
    seed_ch_spans(
        [
            _span_row(project_id, traces[0], span_object, ["ingested-old"]),
            _span_row(project_id, traces[1], span_string, ["ingested-x"]),
            _span_row(project_id, traces[2], span_cleared, ["ingested-cleared"]),
            _span_row(project_id, traces[3], span_tombstoned, ["ingested-keep"]),
            _span_row(project_id, traces[4], span_merged, ["shared"]),
        ],
        client=saved_ch.http,
        version_from_created_at=True,
    )
    saved = (
        (ENTITY_SPAN, span_object, [{"name": "saved-span", "color": "#22c55e"}]),
        (ENTITY_SPAN, span_string, ["saved-span"]),
        (ENTITY_SPAN, span_cleared, []),
        (ENTITY_SPAN, span_tombstoned, ["gone"]),
        (ENTITY_TRACE, traces[4], ["shared", "saved-trace"]),
    )
    for entity_type, entity_id, tags in saved:
        write_saved_tags(
            project_id=project_id,
            entity_type=entity_type,
            entity_id=entity_id,
            tags=tags,
            organization_id=ORGANIZATION_ID,
        )
    _tombstone_saved_tags(
        saved_ch,
        project_id=project_id,
        entity_type=ENTITY_SPAN,
        entity_id=span_tombstoned,
    )
    write_saved_tags(
        project_id=other_project_id,
        entity_type=ENTITY_TRACE,
        entity_id=traces[4],
        tags=["leak"],
        organization_id=ORGANIZATION_ID,
    )
    return SimpleNamespace(project_id=project_id, traces=traces)


def _latest_state_builder(
    project_id: str, workspace_id: str | None = None, **overrides
) -> DashboardQueryBuilderV2:
    config = {
        "workflow": "observability",
        "project_ids": [project_id],
        "organization_id": ORGANIZATION_ID,
        "workspace_id": workspace_id or str(uuid4()),
        "time_range": {
            "custom_start": (START - timedelta(hours=1)).isoformat(),
            "custom_end": (START + timedelta(hours=1)).isoformat(),
        },
        "granularity": "day",
        "metrics": [
            {"name": "span_count", "type": "system_metric", "aggregation": "count"}
        ],
        "breakdowns": [],
        "filters": [],
        **overrides,
    }
    builder = DashboardQueryBuilderV2(config)
    # The trace dashboard view reads latest span state.
    builder._latest_state_spans_required = True
    return builder


def _tag_filter(value: str) -> dict:
    return {
        "source": "traces",
        "metric_type": "system_metric",
        "metric_name": "tag",
        "operator": "equal_to",
        "value": value,
    }


TAG_BREAKDOWN = [{"type": "system_metric", "name": "tag"}]
SAVED_COUNTS = {"saved-span": 2, "ingested-keep": 1, "shared": 1, "saved-trace": 1}
INGESTED_COUNTS = {
    "ingested-old": 1,
    "ingested-x": 1,
    "ingested-cleared": 1,
    "ingested-keep": 1,
    "shared": 1,
}


def test_latest_state_tag_breakdown_overlays_saved_tags_on_ch25(
    saved_ch, latest_state_project
):
    builder = _latest_state_builder(
        latest_state_project.project_id, breakdowns=TAG_BREAKDOWN
    )
    sql, params = builder.build_metric_query(builder.metrics[0])
    assert "FROM spans AS finalized FINAL" in sql
    assert "AS sv_span" in sql

    rows = saved_ch.native.execute(sql, params)

    # Saved string and object tags count by name, a saved [] clears the
    # ingested tags, a tombstone falls back to them, trace tags merge and
    # deduplicate, and the other project's saved trace row does not leak.
    assert {row[1]: row[2] for row in rows} == SAVED_COUNTS


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("saved-span", 2),
        ("saved-trace", 1),
        ("ingested-keep", 1),
        ("ingested-old", 0),
        ("ingested-cleared", 0),
        ("gone", 0),
        ("leak", 0),
    ],
)
def test_latest_state_tag_filter_overlays_saved_tags_on_ch25(
    saved_ch, latest_state_project, tag, expected
):
    builder = _latest_state_builder(
        latest_state_project.project_id, filters=[_tag_filter(tag)]
    )
    sql, params = builder.build_metric_query(builder.metrics[0])

    rows = saved_ch.native.execute(sql, params)

    assert sum(row[1] for row in rows) == expected


def test_grouped_metric_queries_overlay_saved_tags_on_ch25(
    saved_ch, latest_state_project
):
    """The view's grouped latest-state plan and the raw grouped scan both run."""
    metrics = [
        {"name": "span_count", "type": "system_metric", "aggregation": "count"},
        {"name": "trace_count", "type": "system_metric", "aggregation": "count"},
    ]
    latest = _latest_state_builder(
        latest_state_project.project_id, metrics=metrics, breakdowns=TAG_BREAKDOWN
    )
    prepared = tuple(
        (metric, *latest.build_metric_query(metric)) for metric in latest.metrics
    )
    plans = latest.group_prepared_metric_queries(prepared)
    for indices, plan in plans:
        if plan is None:
            for index in indices:
                _metric, sql, params = prepared[index]
                rows = saved_ch.native.execute(sql, params)
                assert {row[1]: row[2] for row in rows} == SAVED_COUNTS
        else:
            rows = saved_ch.native.execute(plan.sql, plan.params)
            for offset in range(len(plan.metrics)):
                assert {row[1]: row[2 + offset] for row in rows} == SAVED_COUNTS

    raw = _latest_state_builder(
        latest_state_project.project_id, metrics=metrics, breakdowns=TAG_BREAKDOWN
    ).build_raw_metric_group_query()
    assert raw is not None
    assert "FROM spans\n" in raw.sql
    rows = saved_ch.native.execute(raw.sql, raw.params)
    for offset in range(len(raw.metrics)):
        assert {row[1]: row[2 + offset] for row in rows} == SAVED_COUNTS


def test_eval_metric_tag_filter_overlay_executes_on_ch25(
    saved_ch, latest_state_project
):
    """Eval rows filtered by a saved span tag through the eval spans join."""
    project = latest_state_project
    workspace_id = str(uuid4())
    eval_template_id = str(uuid4())
    saved_ch.native.execute(_to_single_node_engine(CDC_USAGE_APICALLLOG))
    # traces[1] holds the span saved as "saved-span"; traces[2] the span
    # whose saved [] cleared "ingested-cleared".
    scored = ((1, project.traces[1], 0.25), (2, project.traces[2], 0.75))
    # Eval rows count only for traces visible in the dashboard's projects.
    saved_ch.native.execute(
        "INSERT INTO traces (id, project_id, _version) VALUES",
        [(trace_id, project.project_id, 1) for _row, trace_id, _score in scored],
    )
    saved_ch.native.execute(
        "INSERT INTO usage_apicalllog (id, workspace_id, source_id, created_at, "
        "status, config, _peerdb_version) VALUES",
        [
            (
                row_id,
                workspace_id,
                eval_template_id,
                START,
                "success",
                json.dumps(
                    json.dumps(
                        {
                            "project_id": project.project_id,
                            "trace_id": trace_id,
                            "output": {"output": score},
                        }
                    )
                ),
                1,
            )
            for row_id, trace_id, score in scored
        ],
    )

    def scores(tag: str) -> list[float]:
        builder = _latest_state_builder(
            project.project_id,
            workspace_id,
            metrics=[
                {
                    "name": eval_template_id,
                    "type": "eval_metric",
                    "config_id": eval_template_id,
                    "output_type": "SCORE",
                    "aggregation": "avg",
                }
            ],
            filters=[_tag_filter(tag)],
        )
        sql, params = builder.build_metric_query(builder.metrics[0])
        assert "AS sv_span" in sql
        return [row[1] for row in saved_ch.native.execute(sql, params)]

    assert scores("saved-span") == [0.25]
    assert scores("ingested-cleared") == []


def test_flag_off_latest_state_tag_queries_read_ingested_tags_on_ch25(
    saved_ch, latest_state_project, settings
):
    settings.FI_SAVED_TAGS_ENABLED = False
    clear_saved_tags_table_cache()

    builder = _latest_state_builder(
        latest_state_project.project_id, breakdowns=TAG_BREAKDOWN
    )
    sql, params = builder.build_metric_query(builder.metrics[0])
    assert "saved_tags" not in sql
    rows = saved_ch.native.execute(sql, params)
    assert {row[1]: row[2] for row in rows} == INGESTED_COUNTS

    builder = _latest_state_builder(
        latest_state_project.project_id, filters=[_tag_filter("saved-span")]
    )
    sql, params = builder.build_metric_query(builder.metrics[0])
    assert "saved_tags" not in sql
    assert sum(row[1] for row in saved_ch.native.execute(sql, params)) == 0
