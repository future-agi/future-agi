"""The outer metric and its candidate reads must agree on the request window."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.schema import (
    CDC_MODEL_HUB_SCORE,
    CDC_USAGE_APICALLLOG,
    _to_single_node_engine,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_dashboard_narrow_replay_ch25 import _SPANS_DDL
from tracer.tests.test_graph_native_cost_coverage import ORG, PROJECT
from tracer.tests.test_openrouter_broadcast_list_rollups_ch25 import _TRACES_DDL
from tracer.views.dashboard import _normalize_dashboard_query_filters

START = datetime(2026, 10, 20, 12, 0, 0, 500000, tzinfo=UTC)
US = timedelta(microseconds=1)
UNSTAMPED_START = START + timedelta(seconds=1)
LABEL = "44444444-4444-4444-8444-444444444444"
TEMPLATE = "33333333-3333-4333-8333-333333333333"
LEAF = {
    "column_id": "stage",
    "filter_config": {
        "col_type": "SPAN_ATTRIBUTE",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "",
    },
}
METRICS = {
    "system": {"type": "system_metric", "name": "trace_count"},
    "custom": {"type": "custom_attribute", "attribute_key": "rating"},
    "eval": {"type": "eval_metric", "config_id": TEMPLATE, "output_type": "SCORE"},
    "annotation": {
        "type": "annotation_metric",
        "label_id": LABEL,
        "output_type": "text",
    },
}


def _build(family, start, end, *, latest=True, filtered=True, indexed=False, leaf=LEAF):
    # Exercise both placements accepted by the widget API.
    leaves = [leaf] if filtered else []
    if indexed:
        leaves.append(
            {
                "column_id": "rating",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "number",
                    "filter_op": "equals",
                    "filter_value": 1,
                },
            }
        )
    per_metric = family in {"custom", "annotation"}
    config = _normalize_dashboard_query_filters(
        {
            "organization_id": ORG,
            "project_ids": [PROJECT],
            "filters": [] if per_metric else leaves,
            "time_range": {
                "custom_start": start.isoformat(),
                "custom_end": end.isoformat(),
            },
            "metrics": [
                {
                    **METRICS[family],
                    "aggregation": "count",
                    "filters": leaves if per_metric else [],
                }
            ],
        }
    )
    builder = DashboardQueryBuilderV2(config)
    return builder._build_metric_query_for_snapshot_mode(
        builder.metrics[0], latest_state=latest
    )


@pytest.mark.unit
def test_other_dashboard_windows_keep_their_bindings():
    whole = START.replace(microsecond=0)
    for start, end, filtered in [
        (whole, whole + timedelta(seconds=1), True),
        (START, START + US, False),
    ]:
        sql, params = _build("system", start, end, filtered=filtered)
        for name in ("start_date", "end_date"):
            assert f"%({name})s" in sql
            assert f"{name}_exact_us" not in params


@pytest.fixture(autouse=True)
def skip_template_lookup(monkeypatch):
    # Template metadata lives in PostgreSQL, not in these ClickHouse fixtures.
    monkeypatch.setattr(
        DashboardQueryBuilderV2,
        "_resolve_eval_template_identity",
        lambda self, metric, fallback: fallback,
    )


@pytest.fixture(scope="module")
def dashboard_rows():
    # Both candidate selectors need a witness at the inclusive bound. A row at
    # the exclusive bound and a missing Map key must not leak into the count.
    population = [
        (START - US, {"stage": ""}),
        (START, {"stage": ""}),
        (START, {"stage": ""}),
        (START, {"stage": "prod"}),
        (START, {}),
        (START + US, {"stage": ""}),
        (UNSTAMPED_START, {"stage": ""}),
    ]
    with (
        _ch_test_owned_database("test_dashboard_bounds_") as db,
        _ch_test_native_client(database=db) as client,
    ):
        client.execute(
            f"CREATE TABLE spans ({_SPANS_DDL}) ENGINE=ReplacingMergeTree(_version, is_deleted) ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time), trace_id, id)"
        )
        client.execute(_TRACES_DDL)
        client.execute(_to_single_node_engine(CDC_USAGE_APICALLLOG))
        client.execute(_to_single_node_engine(CDC_MODEL_HUB_SCORE))
        for i, (start, attrs) in enumerate(population):
            trace = str(uuid4())
            span = f"span-{i}"
            client.execute(
                "INSERT INTO traces (id, project_id, _version) VALUES",
                [(trace, PROJECT, 1)],
            )
            client.execute(
                "INSERT INTO spans (id, trace_id, project_id, start_time, attrs_string, attrs_number, _version) VALUES",
                [(span, trace, PROJECT, start, attrs, {"rating": 1.0}, 1)],
            )
            payload = {"trace_id": trace, "output": {"output": 1}}
            if start != UNSTAMPED_START:
                payload["project_id"] = PROJECT
            config = json.dumps(json.dumps(payload))
            client.execute(
                "INSERT INTO usage_apicalllog (id, source_id, organization_id, status, created_at, config, _peerdb_version) VALUES",
                [(i, TEMPLATE, ORG, "success", start, config, 1)],
            )
            # One in-window match is trace-attached and the other span-attached.
            client.execute(
                "INSERT INTO model_hub_score (id, label_id, organization_id, trace_id, observation_span_id, created_at, _peerdb_version) VALUES",
                [
                    (
                        str(uuid4()),
                        LABEL,
                        ORG,
                        trace if i % 2 else None,
                        None if i % 2 else span,
                        start,
                        1,
                    )
                ],
            )
        yield client


@pytest.mark.integration
@pytest.mark.parametrize(
    "family,latest",
    [
        ("system", True),
        ("system", False),
        ("custom", True),
        ("eval", True),
        ("annotation", True),
    ],
    ids=["system-replay", "system-raw", "custom", "eval", "annotation"],
)
def test_dashboard_counts_empty_text_in_one_microsecond(dashboard_rows, family, latest):
    query, params = _build(family, START, START + US, latest=latest)
    assert "%(start_date)s" not in query and "%(end_date)s" not in query
    result = dashboard_rows.execute(query, params)
    assert [value for bucket, value in result] == [2]


@pytest.mark.integration
@pytest.mark.parametrize(
    "leaf",
    [
        LEAF,
        {
            "column_id": "latency",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "number",
                "filter_op": "equals",
                "filter_value": 0,
            },
        },
    ],
    ids=["empty-text", "zero-latency"],
)
def test_unstamped_eval_does_not_match_root_span_filters(dashboard_rows, leaf):
    start = UNSTAMPED_START.replace(microsecond=0)
    end = start + timedelta(seconds=1)
    for filtered, expected in [(False, [1]), (True, [])]:
        sql, params = _build("eval", start, end, filtered=filtered, leaf=leaf)
        rows = dashboard_rows.execute(sql, params, settings={"join_use_nulls": 0})
        assert [value for _, value in rows] == expected


@pytest.mark.integration
def test_annotation_eval_filter_respects_stamp_on_shared_trace(dashboard_rows):
    start = START.replace(microsecond=0) + timedelta(days=1)
    trace, other = str(uuid4()), str(uuid4())
    dashboard_rows.execute(
        "INSERT INTO traces (id, project_id, _version) VALUES",
        [(trace, PROJECT, 1), (trace, other, 1)],
    )
    config = json.dumps(
        json.dumps({"trace_id": trace, "project_id": PROJECT, "output": {"output": 1}})
    )
    dashboard_rows.execute(
        "INSERT INTO usage_apicalllog (id, source_id, organization_id, status, created_at, config, _peerdb_version) VALUES",
        [(100, TEMPLATE, ORG, "success", start, config, 1)],
    )
    leaf = {
        "column_id": TEMPLATE,
        "output_type": "SCORE",
        "filter_config": {
            "col_type": "EVAL_METRIC",
            "filter_type": "number",
            "filter_op": "equals",
            "filter_value": 1,
        },
    }
    sql, params = _build("annotation", start, start + timedelta(seconds=1), leaf=leaf)
    insert = (
        "INSERT INTO model_hub_score (id, label_id, organization_id, trace_id, "
        "tracer_project_id, created_at, _peerdb_version) VALUES"
    )
    dashboard_rows.execute(insert, [(str(uuid4()), LABEL, ORG, trace, other, start, 1)])
    assert dashboard_rows.execute(sql, params) == []
    controls = [
        (str(uuid4()), LABEL, ORG, trace, stamp, start, 1) for stamp in (PROJECT, None)
    ]
    dashboard_rows.execute(insert, controls)
    assert [value for _, value in dashboard_rows.execute(sql, params)] == [2]


@pytest.mark.integration
def test_dashboard_candidate_replay_counts_empty_text_in_one_microsecond(
    dashboard_rows,
):
    query, params = _build("system", START, START + US, indexed=True)
    assert "dashboard_filter_candidate_identities AS (" in query
    assert [value for _, value in dashboard_rows.execute(query, params)] == [2]
