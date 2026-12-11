"""Project-scoped trace filters across annotation and eval dashboard metrics."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.query_builders.dashboard import (
    DashboardQueryBuilder,
    InvalidMetricCombinationError,
)
from tracer.services.clickhouse.schema import (
    CDC_MODEL_HUB_SCORE,
    CDC_USAGE_APICALLLOG,
    _to_single_node_engine,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_dashboard_narrow_replay_ch25 import _SPANS_DDL
from tracer.tests.test_openrouter_broadcast_list_rollups_ch25 import _TRACES_DDL
from tracer.views.dashboard import _normalize_dashboard_query_filters

NIL_UUID = "00000000-0000-0000-0000-000000000000"
ORG = "22222222-2222-4222-8222-222222222222"
PROJECT_A = "11111111-1111-4111-8111-111111111111"
PROJECT_B = "99999999-9999-4999-8999-999999999999"
LABEL_A = "44444444-4444-4444-8444-444444444444"
LABEL_B = "55555555-5555-4555-8555-555555555555"
LABEL_C = "66666666-6666-4666-8666-666666666666"
TEMPLATE_MAIN = "33333333-3333-4333-8333-333333333333"
TEMPLATE_OTHER = "77777777-7777-4777-8777-777777777777"
MODES = ("base", "v2-physical", "v2-latest")

DAY_GAP1 = datetime(2026, 10, 22, 12, 0, 0, tzinfo=UTC)
DAY_GAP2 = datetime(2026, 10, 24, 12, 0, 0, tzinfo=UTC)
DAY_GAP3 = datetime(2026, 10, 26, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def skip_template_lookup(monkeypatch):
    # Template metadata lives in PostgreSQL, not in these ClickHouse fixtures.
    monkeypatch.setattr(
        DashboardQueryBuilder,
        "_resolve_eval_template_identity",
        lambda self, metric, fallback: fallback,
    )


def _compact(sql: str) -> str:
    return " ".join(sql.split())


def _compile(config: dict, mode: str) -> tuple[str, dict]:
    cls = DashboardQueryBuilder if mode == "base" else DashboardQueryBuilderV2
    builder = cls(config)
    builder._latest_state_spans_required = mode == "v2-latest"
    sql, params = builder.build_metric_query(config["metrics"][0])
    assert set(re.findall(r"%\(([^)]+)\)s", sql)) <= params.keys()
    return sql, params


def _window_config(
    metric: dict,
    *,
    start: datetime = DAY_GAP1,
    end: datetime | None = None,
    filters: list[dict] | None = None,
    breakdowns: list[dict] | None = None,
    project_ids: list[str] | None = None,
) -> dict:
    return {
        "organization_id": ORG,
        "project_ids": list(project_ids or [PROJECT_A, PROJECT_B]),
        "granularity": "day",
        "time_range": {
            "custom_start": start.isoformat(),
            "custom_end": (end or (start + timedelta(hours=1))).isoformat(),
        },
        "metrics": [metric],
        "filters": list(filters or []),
        "breakdowns": list(breakdowns or []),
    }


def _annotation_subject_exprs(mode: str) -> tuple[str, str]:
    trace_project = (
        "dictGet('trace_dict', 'project_id', a.trace_id)"
        if mode == "base"
        else "annotation_trace_project.owner_project_id"
    )
    project_expr = (
        f"ifNull(nullIf(a.tracer_project_id, toUUID('{NIL_UUID}')), "
        f"if(a.trace_id IS NOT NULL, {trace_project}, "
        "annotation_subject_span.project_id))"
    )
    subject_expr = (
        "if(a.trace_id IS NOT NULL, toString(a.trace_id), "
        "annotation_subject_span.trace_id)"
    )
    return project_expr, subject_expr


@pytest.mark.unit
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "span_filter",
    [
        {
            "metric_type": "system_metric",
            "metric_name": "status",
            "operator": "equal_to",
            "value": "ERROR",
        },
        {
            "metric_type": "custom_attribute",
            "metric_name": "env",
            "attribute_type": "string",
            "operator": "equal_to",
            "value": "prod",
        },
    ],
    ids=["system-metric", "custom-attribute"],
)
def test_annotation_root_span_filter_scopes_by_project_and_trace(mode, span_filter):
    metric = {
        "id": LABEL_A,
        "name": "quality",
        "type": "annotation_metric",
        "label_id": LABEL_A,
        "output_type": "numeric",
        "aggregation": "sum",
    }
    sql, _ = _compile(_window_config(metric, filters=[span_filter]), mode)
    compact = _compact(sql)
    project_expr, subject_expr = _annotation_subject_exprs(mode)

    assert (
        f"({project_expr}, {subject_expr}) IN ( "
        "SELECT DISTINCT s.project_id, s.trace_id FROM"
    ) in compact
    assert "SELECT DISTINCT s.trace_id FROM" not in compact
    assert f"AND {subject_expr} IN (" not in compact


@pytest.mark.unit
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("operator", ("between", "not_between"))
@pytest.mark.parametrize(
    "case",
    ("system_legacy", "system_canonical", "custom_legacy_number"),
)
def test_eval_metric_range_filters_compile_predicate_and_root_span_guard(
    mode, operator, case
):
    metric = {
        "id": "eval-range",
        "name": TEMPLATE_MAIN,
        "type": "eval_metric",
        "config_id": TEMPLATE_MAIN,
        "output_type": "SCORE",
        "aggregation": "count",
    }
    if case == "system_legacy":
        config = _window_config(
            metric,
            filters=[
                {
                    "metric_type": "system_metric",
                    "metric_name": "latency",
                    "operator": operator,
                    "value": [0, 100],
                }
            ],
        )
        expected_expr = "s.latency_ms"
        expected_bounds = (0, 100)
    elif case == "system_canonical":
        config = _normalize_dashboard_query_filters(
            _window_config(
                metric,
                filters=[
                    {
                        "column_id": "latency",
                        "filter_config": {
                            "col_type": "SYSTEM_METRIC",
                            "filter_type": "number",
                            "filter_op": operator,
                            "filter_value": [0, 100],
                        },
                    }
                ],
            )
        )
        expected_expr = "s.latency_ms"
        expected_bounds = (0, 100)
    else:
        config = _window_config(
            metric,
            filters=[
                {
                    "metric_type": "custom_attribute",
                    "metric_name": "score_attr",
                    "attribute_type": "number",
                    "operator": operator,
                    "value": [0, 10],
                }
            ],
        )
        attr_map = "span_attr_num" if mode == "base" else "attrs_number"
        expected_expr = f"s.{attr_map}[%(_evf_0_attr_key)s]"
        expected_bounds = (0, 10)

    sql, params = _compile(config, mode)
    compact = _compact(sql)
    token = "NOT BETWEEN" if operator == "not_between" else "BETWEEN"

    assert f"{expected_expr} {token} %(_evf_0_lo)s AND %(_evf_0_hi)s" in compact
    assert "ifNull(s.span_matched, 0) = 1" in compact
    assert "LEFT JOIN ( SELECT *, toUInt8(1) AS span_matched" in compact
    assert (params["_evf_0_lo"], params["_evf_0_hi"]) == expected_bounds


@pytest.mark.unit
@pytest.mark.parametrize("mode", MODES)
def test_eval_metric_range_filter_validation_and_score_range(mode):
    metric = {
        "id": "eval-range",
        "name": TEMPLATE_MAIN,
        "type": "eval_metric",
        "config_id": TEMPLATE_MAIN,
        "output_type": "SCORE",
        "aggregation": "count",
    }
    for bad_filter in (
        {
            "metric_type": "system_metric",
            "metric_name": "latency",
            "operator": "between",
            "value": [1],
        },
        {
            "metric_type": "custom_attribute",
            "metric_name": "score_attr",
            "attribute_type": "number",
            "operator": "not_between",
            "value": "bad",
        },
        {
            "metric_type": "eval_metric",
            "metric_name": TEMPLATE_MAIN,
            "output_type": "PASS_FAIL",
            "operator": "between",
            "value": [0, 1],
        },
    ):
        with pytest.raises(InvalidMetricCombinationError):
            _compile(_window_config(metric, filters=[bad_filter]), mode)

    sql, params = _compile(
        _window_config(
            metric,
            filters=[
                {
                    "metric_type": "eval_metric",
                    "metric_name": TEMPLATE_OTHER,
                    "output_type": "SCORE",
                    "operator": "not_between",
                    "value": [0.2, 0.8],
                }
            ],
        ),
        mode,
    )
    compact = _compact(sql)
    assert "ifNull(ev_f0.eval_matched, 0) = 1" in compact
    assert "ev_f0.eval_score NOT BETWEEN %(_evf_0_lo)s AND %(_evf_0_hi)s" in compact
    assert params["_evf_0_lo"] == 0.2
    assert params["_evf_0_hi"] == 0.8


@pytest.mark.unit
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("operator", ("equal_to", "is_set", "is_not_set"))
def test_annotation_filter_matches_primary_annotation_project_ownership(mode, operator):
    metric = {
        "id": LABEL_A,
        "name": "primary",
        "type": "annotation_metric",
        "label_id": LABEL_A,
        "output_type": "numeric",
        "aggregation": "sum",
    }
    ann_filter = {
        "metric_type": "annotation_metric",
        "metric_name": LABEL_B,
        "output_type": "text",
        "operator": operator,
        "value": "match" if operator == "equal_to" else None,
        "source": "both",
    }
    sql, _ = _compile(_window_config(metric, filters=[ann_filter]), mode)
    compact = _compact(sql)
    project_expr, subject_expr = _annotation_subject_exprs(mode)
    membership = "NOT IN" if operator == "is_not_set" else "IN"

    assert (
        f"({project_expr}, {subject_expr}) {membership} ( "
        "WITH annotation_ann_metric_candidates_0 AS"
    ) in compact
    assert (
        "annotation_ann_metric_filter_0.tracer_project_id AS tracer_project_id"
        in compact
    )
    assert (
        "SELECT DISTINCT annotation_membership.project_id, "
        "annotation_membership.trace_id"
    ) in compact
    assert f"nullIf(span_annotation.tracer_project_id, toUUID('{NIL_UUID}'))" in compact
    assert "WHERE project_identity_count = 1" not in compact
    if mode == "base":
        assert compact.count("dictHas('trace_dict',") == 2
        assert (
            f"nullIf(direct_annotation.tracer_project_id, toUUID('{NIL_UUID}'))"
            in compact
        )
    else:
        assert compact.count("GROUP BY GROUPING SETS") == 2
        assert compact.count("OR uniqExact(trace_project_scan.project_id) = 1") == 2
        assert (
            "project_scoped_trace.recorded_project_id = "
            f"ifNull(direct_annotation.tracer_project_id, toUUID('{NIL_UUID}'))"
        ) in compact


@pytest.fixture(scope="module")
def ch_project_scope_rows():
    with (
        _ch_test_owned_database("test_dashboard_project_scope_") as db,
        _ch_test_native_client(database=db) as client,
    ):
        client.execute(
            f"CREATE TABLE spans ({_SPANS_DDL}) "
            "ENGINE=ReplacingMergeTree(_version, is_deleted) "
            "ORDER BY (project_id, observation_type, service_name, "
            "toStartOfHour(start_time), trace_id, id)"
        )
        client.execute(_TRACES_DDL)
        client.execute(_to_single_node_engine(CDC_USAGE_APICALLLOG))
        client.execute(_to_single_node_engine(CDC_MODEL_HUB_SCORE))

        # --- Gap 1 seed: shared trace across PROJECT_A and PROJECT_B ---
        gap1_ts = DAY_GAP1 + timedelta(minutes=5)
        gap1_trace = str(uuid4())
        client.execute(
            "INSERT INTO traces (id, project_id, _version) VALUES",
            [(gap1_trace, PROJECT_A, 1), (gap1_trace, PROJECT_B, 1)],
        )
        client.execute(
            "INSERT INTO spans "
            "(id, trace_id, project_id, start_time, status, latency_ms, "
            "attrs_string, _version) VALUES",
            [
                (
                    "gap1-root-a",
                    gap1_trace,
                    PROJECT_A,
                    gap1_ts,
                    "ERROR",
                    500,
                    {"env": "prod"},
                    1,
                ),
                (
                    "gap1-root-b",
                    gap1_trace,
                    PROJECT_B,
                    gap1_ts,
                    "OK",
                    10,
                    {"env": "dev"},
                    1,
                ),
            ],
        )
        client.execute(
            "INSERT INTO model_hub_score "
            "(id, label_id, organization_id, trace_id, observation_span_id, "
            "tracer_project_id, value, created_at, _peerdb_version) VALUES",
            [
                (
                    str(uuid4()),
                    LABEL_A,
                    ORG,
                    gap1_trace,
                    None,
                    PROJECT_A,
                    json.dumps({"value": 10}),
                    gap1_ts,
                    1,
                ),
                (
                    str(uuid4()),
                    LABEL_A,
                    ORG,
                    gap1_trace,
                    None,
                    PROJECT_B,
                    json.dumps({"value": 100}),
                    gap1_ts,
                    1,
                ),
                (
                    str(uuid4()),
                    LABEL_A,
                    ORG,
                    None,
                    "gap1-root-a",
                    PROJECT_A,
                    json.dumps({"value": 20}),
                    gap1_ts,
                    1,
                ),
                (
                    str(uuid4()),
                    LABEL_A,
                    ORG,
                    None,
                    "gap1-root-b",
                    PROJECT_B,
                    json.dumps({"value": 200}),
                    gap1_ts,
                    1,
                ),
            ],
        )

        # --- Gap 2 seed: matched vs unmatched eval rows ---
        gap2_ts = DAY_GAP2 + timedelta(minutes=5)
        gap2_in_range = str(uuid4())
        gap2_out_of_range = str(uuid4())
        gap2_missing_span = str(uuid4())
        gap2_shared_other_only = str(uuid4())
        gap2_unstamped = str(uuid4())
        client.execute(
            "INSERT INTO traces (id, project_id, _version) VALUES",
            [
                (gap2_in_range, PROJECT_A, 1),
                (gap2_out_of_range, PROJECT_A, 1),
                (gap2_missing_span, PROJECT_A, 1),
                (gap2_shared_other_only, PROJECT_A, 1),
                (gap2_shared_other_only, PROJECT_B, 1),
                (gap2_unstamped, PROJECT_A, 1),
            ],
        )
        client.execute(
            "INSERT INTO spans "
            "(id, trace_id, project_id, start_time, latency_ms, attrs_number, "
            "_version) VALUES",
            [
                (
                    "gap2-in",
                    gap2_in_range,
                    PROJECT_A,
                    gap2_ts,
                    50,
                    {"score_attr": 5.0},
                    1,
                ),
                (
                    "gap2-out",
                    gap2_out_of_range,
                    PROJECT_A,
                    gap2_ts,
                    250,
                    {"score_attr": 50.0},
                    1,
                ),
                (
                    "gap2-other-proj",
                    gap2_shared_other_only,
                    PROJECT_B,
                    gap2_ts,
                    50,
                    {"score_attr": 5.0},
                    1,
                ),
                (
                    "gap2-unstamped",
                    gap2_unstamped,
                    PROJECT_A,
                    gap2_ts,
                    50,
                    {"score_attr": 5.0},
                    1,
                ),
            ],
        )
        eval_payloads = [
            (1, {"trace_id": gap2_in_range, "project_id": PROJECT_A}),
            (2, {"trace_id": gap2_out_of_range, "project_id": PROJECT_A}),
            (3, {"trace_id": gap2_missing_span, "project_id": PROJECT_A}),
            (4, {"trace_id": gap2_shared_other_only, "project_id": PROJECT_A}),
            (5, {"trace_id": gap2_unstamped}),
            (6, {}),
        ]
        client.execute(
            "INSERT INTO usage_apicalllog "
            "(id, source_id, organization_id, status, created_at, config, "
            "_peerdb_version) VALUES",
            [
                (
                    row_id,
                    TEMPLATE_MAIN,
                    ORG,
                    "success",
                    gap2_ts,
                    json.dumps(json.dumps({**payload, "output": {"output": 1}})),
                    1,
                )
                for row_id, payload in eval_payloads
            ],
        )

        # --- Gap 3 seed: annotation filtered by annotation across shared trace ---
        gap3_ts = DAY_GAP3 + timedelta(minutes=5)
        gap3_shared = str(uuid4())
        gap3_sole = str(uuid4())
        client.execute(
            "INSERT INTO traces (id, project_id, _version) VALUES",
            [
                (gap3_shared, PROJECT_A, 1),
                (gap3_shared, PROJECT_B, 1),
                (gap3_sole, PROJECT_A, 1),
            ],
        )
        client.execute(
            "INSERT INTO spans (id, trace_id, project_id, start_time, _version) VALUES",
            [
                ("gap3-span-a-shared", gap3_shared, PROJECT_A, gap3_ts, 1),
                ("gap3-span-b-shared", gap3_shared, PROJECT_B, gap3_ts, 1),
                ("gap3-span-a-sole", gap3_sole, PROJECT_A, gap3_ts, 1),
            ],
        )
        gap3_scores = [
            # Primary LABEL_A scores
            (LABEL_A, gap3_shared, None, PROJECT_A, {"value": 1}),
            (LABEL_A, gap3_shared, None, PROJECT_B, {"value": 10}),
            (LABEL_A, gap3_shared, None, None, {"value": 100}),
            (LABEL_A, gap3_sole, None, None, {"value": 1000}),
            (LABEL_A, None, "gap3-span-a-shared", PROJECT_B, {"value": 10000}),
            # Filter LABEL_B scores
            (LABEL_B, gap3_shared, None, PROJECT_A, {"text": "match"}),
            (LABEL_B, gap3_shared, None, None, {"text": "ambiguous"}),
            (LABEL_B, gap3_sole, None, None, {"text": "sole"}),
            (LABEL_B, None, "gap3-span-b-shared", PROJECT_A, {"text": "conflict"}),
            (LABEL_B, None, "gap3-span-b-shared", PROJECT_B, {"text": "span_b"}),
            # Presence filter LABEL_C score only on (PROJECT_A, gap3_shared)
            (LABEL_C, gap3_shared, None, PROJECT_A, {"text": "only_a"}),
        ]
        client.execute(
            "INSERT INTO model_hub_score "
            "(id, label_id, organization_id, trace_id, observation_span_id, "
            "tracer_project_id, value, created_at, _peerdb_version) VALUES",
            [
                (
                    str(uuid4()),
                    label_id,
                    ORG,
                    trace_id,
                    span_id,
                    stamp,
                    json.dumps(payload),
                    gap3_ts,
                    1,
                )
                for label_id, trace_id, span_id, stamp, payload in gap3_scores
            ],
        )

        yield client


@pytest.mark.integration
@pytest.mark.parametrize("mode", ("v2-physical", "v2-latest"))
@pytest.mark.parametrize("join_use_nulls", (0, 1))
def test_annotation_root_span_filter_blocks_cross_project_shared_trace(
    ch_project_scope_rows, mode, join_use_nulls
):
    metric = {
        "id": LABEL_A,
        "name": "quality",
        "type": "annotation_metric",
        "label_id": LABEL_A,
        "output_type": "numeric",
        "aggregation": "sum",
    }
    cases = [
        (
            {
                "metric_type": "system_metric",
                "metric_name": "status",
                "operator": "equal_to",
                "value": "ERROR",
            },
            30.0,
        ),
        (
            {
                "metric_type": "system_metric",
                "metric_name": "status",
                "operator": "equal_to",
                "value": "OK",
            },
            300.0,
        ),
        (
            _normalize_dashboard_query_filters(
                {
                    "filters": [
                        {
                            "column_id": "env",
                            "filter_config": {
                                "col_type": "SPAN_ATTRIBUTE",
                                "filter_type": "text",
                                "filter_op": "equals",
                                "filter_value": "prod",
                            },
                        }
                    ],
                    "metrics": [],
                }
            )["filters"][0],
            30.0,
        ),
    ]
    for span_filter, expected in cases:
        sql, params = _compile(
            _window_config(metric, start=DAY_GAP1, filters=[span_filter]),
            mode,
        )
        rows = ch_project_scope_rows.execute(
            sql,
            params,
            settings={"join_use_nulls": join_use_nulls},
        )
        assert [value for _, value in rows] == [pytest.approx(expected)]


@pytest.mark.integration
@pytest.mark.parametrize("join_use_nulls", (0, 1))
def test_eval_range_filters_exclude_unmatched_evals_under_both_null_modes(
    ch_project_scope_rows, join_use_nulls
):
    metric = {
        "id": "eval-range",
        "name": TEMPLATE_MAIN,
        "type": "eval_metric",
        "config_id": TEMPLATE_MAIN,
        "output_type": "SCORE",
        "aggregation": "count",
    }
    unfiltered_sql, unfiltered_params = _compile(
        _window_config(metric, start=DAY_GAP2),
        "v2-latest",
    )
    unfiltered = ch_project_scope_rows.execute(
        unfiltered_sql,
        unfiltered_params,
        settings={"join_use_nulls": join_use_nulls},
    )
    assert [value for _, value in unfiltered] == [6]

    range_filters = [
        {
            "metric_type": "system_metric",
            "metric_name": "latency",
            "operator": "between",
            "value": [0, 100],
        },
        {
            "metric_type": "system_metric",
            "metric_name": "latency",
            "operator": "not_between",
            "value": [10, 100],
        },
        _normalize_dashboard_query_filters(
            {
                "filters": [
                    {
                        "column_id": "latency",
                        "filter_config": {
                            "col_type": "SYSTEM_METRIC",
                            "filter_type": "number",
                            "filter_op": "not_between",
                            "filter_value": [10, 100],
                        },
                    }
                ],
                "metrics": [],
            }
        )["filters"][0],
        {
            "metric_type": "custom_attribute",
            "metric_name": "score_attr",
            "attribute_type": "number",
            "operator": "between",
            "value": [0, 10],
        },
        {
            "metric_type": "custom_attribute",
            "metric_name": "score_attr",
            "attribute_type": "number",
            "operator": "not_between",
            "value": [1, 10],
        },
    ]
    for range_filter in range_filters:
        sql, params = _compile(
            _window_config(metric, start=DAY_GAP2, filters=[range_filter]),
            "v2-latest",
        )
        rows = ch_project_scope_rows.execute(
            sql,
            params,
            settings={"join_use_nulls": join_use_nulls},
        )
        assert [value for _, value in rows] == [1]


@pytest.mark.integration
@pytest.mark.parametrize("join_use_nulls", (0, 1))
def test_annotation_filtered_by_annotation_shares_project_ownership_rules(
    ch_project_scope_rows, join_use_nulls
):
    metric = {
        "id": LABEL_A,
        "name": "primary",
        "type": "annotation_metric",
        "label_id": LABEL_A,
        "output_type": "numeric",
        "aggregation": "sum",
    }

    def run_annotation(filters: list[dict]) -> list[float]:
        sql, params = _compile(
            _window_config(metric, start=DAY_GAP3, filters=filters),
            "v2-latest",
        )
        rows = ch_project_scope_rows.execute(
            sql,
            params,
            settings={"join_use_nulls": join_use_nulls},
        )
        return [value for _, value in rows]

    assert run_annotation([]) == [pytest.approx(1011.0)]
    for label_id, operator, value, expected in [
        (LABEL_B, "equal_to", "match", [pytest.approx(1.0)]),
        (LABEL_B, "equal_to", "ambiguous", []),
        (LABEL_B, "equal_to", "sole", [pytest.approx(1000.0)]),
        (LABEL_B, "equal_to", "conflict", []),
        (LABEL_B, "equal_to", "span_b", [pytest.approx(10.0)]),
        (LABEL_C, "is_set", None, [pytest.approx(1.0)]),
        (LABEL_C, "is_not_set", None, [pytest.approx(1010.0)]),
    ]:
        ann_filter = {
            "metric_type": "annotation_metric",
            "metric_name": label_id,
            "output_type": "text",
            "operator": operator,
            "value": value,
            "source": "both",
        }
        assert run_annotation([ann_filter]) == expected

    # A span metric filtered by LABEL_B="match" must also admit only PROJECT_A.
    span_metric = {
        "id": "span_count",
        "name": "span_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    sql, params = _compile(
        _window_config(
            span_metric,
            start=DAY_GAP3,
            filters=[
                {
                    "metric_type": "annotation_metric",
                    "metric_name": LABEL_B,
                    "output_type": "text",
                    "operator": "equal_to",
                    "value": "match",
                }
            ],
            breakdowns=[{"type": "system_metric", "name": "project"}],
        ),
        "v2-latest",
    )
    rows = ch_project_scope_rows.execute(
        sql,
        params,
        settings={"join_use_nulls": join_use_nulls},
    )
    assert [(str(project), value) for _, project, value in rows] == [(PROJECT_A, 1)]
