"""Project-scoped trace filters across annotation and eval dashboard metrics."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.cache import caches
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from conftest import _ch_test_native_client, _ch_test_owned_database
from model_hub.models.ai_model import AIModel
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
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
DAY_SCORES = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)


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


@pytest.fixture
def widget_query_cache(settings):
    # Isolate HTTP reads, including the two join modes, from other test caches.
    settings.CACHES = {
        **settings.CACHES,
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"widget-query-{uuid4()}",
        },
    }
    return caches["default"]


def _eval_metric() -> dict:
    return {
        "id": "eval-range",
        "name": TEMPLATE_MAIN,
        "type": "eval_metric",
        "config_id": TEMPLATE_MAIN,
        "output_type": "SCORE",
        "aggregation": "count",
    }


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
    if case == "custom_legacy_number":
        assert f"mapContains(s.{attr_map}, %(_evf_0_attr_key)s)" in compact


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
@pytest.mark.parametrize(
    ("template", "alias", "scan"),
    [
        (TEMPLATE_MAIN, "e", "usage_main_scan"),
        (TEMPLATE_OTHER, "ev_f0", "usage_cross_ev_f0_scan"),
    ],
)
@pytest.mark.parametrize(
    ("operator", "value"),
    [
        ("between", [0, 1]),
        ("not_between", [1, 2]),
        ("equal_to", 0),
        ("is_set", None),
        ("is_not_set", None),
    ],
)
def test_eval_filter_compares_typed_output_on_the_winner(
    mode, template, alias, scan, operator, value
):
    leaf = {
        "metric_type": "eval_metric",
        "metric_name": template,
        "output_type": "SCORE",
        "operator": operator,
        "value": value,
    }
    sql, _ = _compile(_window_config(_eval_metric(), filters=[leaf]), mode)
    compact = _compact(sql)
    path = f"JSONExtractString({scan}.config), 'output', 'output'"
    assert f"JSONType({path}) IN ('Double', 'Int64', 'UInt64')" in compact
    assert f"JSONType({path}, 'score') IN ('Double', 'Int64', 'UInt64')" in compact
    present = 0 if operator == "is_not_set" else 1
    assert f"ifNull({alias}.eval_output_present, 0) = {present}" in compact
    if alias != "e":
        assert "selected_result.4 AS eval_output_present" in compact
        assert "usage_cross_ev_f0_latest.eval_output_present) AS result" in compact
        matched = "ifNull(ev_f0.eval_matched, 0) = 1" in compact
        assert matched == (operator != "is_not_set")


@pytest.mark.unit
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("bad", ["bad", "NaN", "inf", True, None])
def test_eval_filter_rejects_invalid_numeric_bounds(mode, bad):
    for leaf in (
        {"metric_type": "eval_metric", "metric_name": TEMPLATE_MAIN},
        {"metric_type": "eval_metric", "metric_name": TEMPLATE_OTHER},
        {"metric_type": "system_metric", "metric_name": "latency"},
        {
            "metric_type": "custom_attribute",
            "metric_name": "score_attr",
            "attribute_type": "number",
        },
    ):
        leaf.update(operator="between", value=[0, bad])
        with pytest.raises(InvalidMetricCombinationError, match="numeric"):
            _compile(_window_config(_eval_metric(), filters=[leaf]), mode)


@pytest.mark.unit
@pytest.mark.parametrize("mode", MODES)
def test_eval_filter_rejects_unknown_operator_and_resolves_missing_hint(
    mode, monkeypatch
):
    leaf = {
        "metric_type": "eval_metric",
        "metric_name": TEMPLATE_MAIN,
        "operator": "unknown_op",
        "value": "Ready",
        "canonical_filter": {"column_id": TEMPLATE_MAIN},
    }
    monkeypatch.setattr(
        "tracer.services.clickhouse.query_builders.dashboard."
        "resolve_eval_filter_metadata",
        lambda *_: SimpleNamespace(output_type="CHOICE"),
    )
    with pytest.raises(InvalidMetricCombinationError, match="unknown_op"):
        _compile(_window_config(_eval_metric(), filters=[leaf]), mode)
    leaf["operator"] = "equal_to"
    sql, params = _compile(_window_config(_eval_metric(), filters=[leaf]), mode)
    assert "e.eval_output_str = %(_evf_0_val)s" in sql
    assert params["_evf_0_val"] == "Ready"


@pytest.mark.unit
@pytest.mark.parametrize("mode", MODES)
def test_eval_chain_retains_annotation_membership(mode):
    leaf = {
        "metric_type": "annotation_metric",
        "metric_name": LABEL_B,
        "output_type": "text",
        "operator": "is_not_set",
    }
    sql, params = _compile(_window_config(_eval_metric(), filters=[leaf]), mode)
    assert "(e.eval_project_id, e.eval_trace_id) NOT IN (" in _compact(sql)
    assert params["eval_ann_0_label_id_0"] == LABEL_B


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
                    {"env": "dev", "region": "west"},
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
                (
                    str(uuid4()),
                    LABEL_B,
                    ORG,
                    gap1_trace,
                    None,
                    PROJECT_B,
                    json.dumps({"text": "west"}),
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

        # One trace per result so the latest-row election keeps all cases.
        score_ts = DAY_SCORES + timedelta(minutes=5)
        outputs = [
            {},
            {"output": None},
            {"output": "unknown"},
            {"output": 0},
            {"output": {"score": 0.5}},
            {"output": 2},
        ]
        score_traces = [str(uuid4()) for _ in outputs]
        client.execute(
            "INSERT INTO traces (id, project_id, _version) VALUES",
            [(tid, PROJECT_A, 1) for tid in score_traces],
        )
        client.execute(
            "INSERT INTO spans "
            "(id, trace_id, project_id, start_time, attrs_number, _version) VALUES",
            [
                (
                    f"score-root-{i}",
                    tid,
                    PROJECT_A,
                    score_ts,
                    {"score_attr": 0.0} if i == 3 else {},
                    1,
                )
                for i, tid in enumerate(score_traces)
            ],
        )
        score_rows = []
        for i, (tid, output) in enumerate(zip(score_traces, outputs, strict=True)):
            config = {"trace_id": tid, "project_id": PROJECT_A, "output": output}
            for template in (TEMPLATE_MAIN, TEMPLATE_OTHER):
                # The last trace has no companion in either join-null mode.
                if template == TEMPLATE_OTHER and i == len(outputs) - 1:
                    continue
                score_rows.append(
                    (
                        100 + len(score_rows),
                        template,
                        ORG,
                        "success",
                        score_ts,
                        json.dumps(json.dumps(config)),
                        1,
                    )
                )
        client.execute(
            "INSERT INTO usage_apicalllog "
            "(id, source_id, organization_id, status, created_at, config, "
            "_peerdb_version) VALUES",
            score_rows,
        )
        yield client


@pytest.mark.integration
@pytest.mark.parametrize("mode", ("v2-physical", "v2-latest"))
@pytest.mark.parametrize("join_use_nulls", (0, 1))
@pytest.mark.parametrize("path", ("root", "membership"))
@pytest.mark.parametrize("operator", ("equal_to", "is_not_set"))
def test_single_selected_project_excludes_other_project_score(
    ch_project_scope_rows, mode, join_use_nulls, path, operator
):
    # Both projects own the same trace. Only B has region=west and a
    # matching label B. A has two primary scores, worth 10 and 20.
    metric = {
        "id": LABEL_A,
        "name": "quality",
        "type": "annotation_metric",
        "label_id": LABEL_A,
        "output_type": "numeric",
        "aggregation": "sum",
    }
    leaf = {
        "metric_type": "custom_attribute" if path == "root" else "annotation_metric",
        "metric_name": "region" if path == "root" else LABEL_B,
        "output_type": "text",
        "operator": operator,
        "value": "west" if operator == "equal_to" else None,
    }
    sql, params = _compile(
        _window_config(metric, project_ids=[PROJECT_A], filters=[leaf]), mode
    )
    project_expr, trace_expr = _annotation_subject_exprs(mode)
    assert f"({project_expr}, {trace_expr})" in _compact(sql)
    rows = ch_project_scope_rows.execute(
        sql, params, settings={"join_use_nulls": join_use_nulls}
    )
    expected = [] if operator == "equal_to" else [pytest.approx(30.0)]
    assert [value for _, value in rows] == expected


@pytest.mark.integration
@pytest.mark.parametrize("join_use_nulls", (0, 1))
@pytest.mark.parametrize("template", (TEMPLATE_MAIN, TEMPLATE_OTHER))
def test_score_range_counts_zero_but_excludes_missing_output(
    ch_project_scope_rows, join_use_nulls, template
):
    companion = template == TEMPLATE_OTHER
    for operator, value, expected in (
        ("between", [0, 1], 2),
        ("not_between", [1, 3], 2),
        ("equal_to", 0, 1),
        ("is_set", None, 2 if companion else 3),
        ("is_not_set", None, 4 if companion else 3),
    ):
        leaf = {
            "metric_type": "eval_metric",
            "metric_name": template,
            "output_type": "SCORE",
            "operator": operator,
            "value": value,
        }
        config = _window_config(
            _eval_metric(), project_ids=[PROJECT_A], start=DAY_SCORES, filters=[leaf]
        )
        sql, params = _compile(config, "v2-latest")
        rows = ch_project_scope_rows.execute(
            sql, params, settings={"join_use_nulls": join_use_nulls}
        )
        assert [count for _, count in rows] == [expected], operator


@pytest.mark.integration
@pytest.mark.parametrize("join_use_nulls", (0, 1))
def test_legacy_numeric_range_requires_an_attribute_key(
    ch_project_scope_rows, join_use_nulls
):
    leaf = {
        "metric_type": "custom_attribute",
        "metric_name": "score_attr",
        "attribute_type": "number",
        "operator": "between",
        "value": [0, 1],
    }
    config = _window_config(
        _eval_metric(), project_ids=[PROJECT_A], start=DAY_SCORES, filters=[leaf]
    )
    sql, params = _compile(config, "v2-latest")
    rows = ch_project_scope_rows.execute(
        sql, params, settings={"join_use_nulls": join_use_nulls}
    )
    assert [count for _, count in rows] == [1]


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


def _sign_in_workspace_client(user, workspace) -> APIClient:
    clear_workspace_context()
    client = APIClient()
    response = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert response.status_code == 200, response.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {response.data['access']}",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _create_observe_projects(user, workspace) -> tuple[Project, Project]:
    project_a = Project.objects.create(
        name="Scoped Dashboard Project A",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    project_b = Project.objects.create(
        name="Scoped Dashboard Project B",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    return project_a, project_b


def _series_total_values(response) -> list[float]:
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["query_complete"] is True
    assert result["query_status"] == "complete"
    assert result["query_exact"] is True
    points = result["metrics"][0]["series"][0]["data"]
    return [point["value"] for point in points if point["value"] is not None]


def _http_query_body(
    project_ids: list[str],
    metric: dict,
    *,
    start: datetime,
    filters: list[dict] | None = None,
) -> dict:
    return {
        "project_ids": project_ids,
        "granularity": "day",
        "time_range": {
            "custom_start": start.isoformat(),
            "custom_end": (start + timedelta(hours=1)).isoformat(),
        },
        "metrics": [metric],
        "filters": list(filters or []),
        "breakdowns": [],
    }


class _RecordingDashboardAnalytics:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute_ch_query(
        self,
        query: str,
        params: dict | None = None,
        *,
        timeout_ms: int | None = None,
        settings: dict | None = None,
    ) -> SimpleNamespace:
        del timeout_ms, settings
        if query.lstrip().upper().startswith("EXPLAIN"):
            return SimpleNamespace(data=[{"rows": 1}], columns=["rows"])
        bound = dict(params or {})
        self.calls.append((query, bound))
        start_value = bound.get("start_date")
        if isinstance(start_value, str):
            bucket = datetime.fromisoformat(start_value.replace("Z", "+00:00"))
        elif isinstance(start_value, datetime):
            bucket = start_value
        else:
            bucket = DAY_GAP1
        bucket = bucket.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=UTC)
        return SimpleNamespace(
            data=[{"time_bucket": bucket, "value": 1.0}],
            columns=["time_bucket", "value"],
        )


class _LiveDashboardAnalytics:
    def __init__(self, client, *, join_use_nulls: int = 0) -> None:
        self._client = client
        self.join_use_nulls = join_use_nulls

    def execute_ch_query(
        self,
        query: str,
        params: dict | None = None,
        *,
        timeout_ms: int | None = None,
        settings: dict | None = None,
    ) -> SimpleNamespace:
        del timeout_ms, settings
        bound = {
            key: tuple(value) if isinstance(value, list) else value
            for key, value in (params or {}).items()
        }
        exec_settings = (
            None
            if query.lstrip().upper().startswith("EXPLAIN")
            else {"join_use_nulls": self.join_use_nulls}
        )
        rows, columns = self._client.execute(
            query,
            bound,
            settings=exec_settings,
            with_column_types=True,
        )
        names = [name for name, _col_type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows],
            columns=names,
        )


def _seed_http_project_scope_tables(
    client,
    *,
    org_id: str,
    workspace_id: str,
    project_a: str,
    project_b: str,
) -> None:
    client.execute(
        f"CREATE TABLE spans ({_SPANS_DDL}) "
        "ENGINE=ReplacingMergeTree(_version, is_deleted) "
        "ORDER BY (project_id, observation_type, service_name, "
        "toStartOfHour(start_time), trace_id, id)"
    )
    client.execute(_TRACES_DDL)
    client.execute(_to_single_node_engine(CDC_USAGE_APICALLLOG))
    client.execute(_to_single_node_engine(CDC_MODEL_HUB_SCORE))

    gap1_ts = DAY_GAP1 + timedelta(minutes=5)
    gap1_trace = str(uuid4())
    client.execute(
        "INSERT INTO traces (id, project_id, _version) VALUES",
        [(gap1_trace, project_a, 1), (gap1_trace, project_b, 1)],
    )
    client.execute(
        "INSERT INTO spans "
        "(id, trace_id, project_id, start_time, status, latency_ms, "
        "attrs_string, _version) VALUES",
        [
            (
                "http-gap1-root-a",
                gap1_trace,
                project_a,
                gap1_ts,
                "ERROR",
                500,
                {"env": "prod"},
                1,
            ),
            (
                "http-gap1-root-b",
                gap1_trace,
                project_b,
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
                org_id,
                gap1_trace,
                None,
                project_a,
                json.dumps({"value": 10}),
                gap1_ts,
                1,
            ),
            (
                str(uuid4()),
                LABEL_A,
                org_id,
                gap1_trace,
                None,
                project_b,
                json.dumps({"value": 100}),
                gap1_ts,
                1,
            ),
            (
                str(uuid4()),
                LABEL_A,
                org_id,
                None,
                "http-gap1-root-a",
                project_a,
                json.dumps({"value": 20}),
                gap1_ts,
                1,
            ),
            (
                str(uuid4()),
                LABEL_A,
                org_id,
                None,
                "http-gap1-root-b",
                project_b,
                json.dumps({"value": 200}),
                gap1_ts,
                1,
            ),
        ],
    )

    gap2_ts = DAY_GAP2 + timedelta(minutes=5)
    gap2_in_range = str(uuid4())
    gap2_out_of_range = str(uuid4())
    gap2_missing_span = str(uuid4())
    gap2_shared_other_only = str(uuid4())
    gap2_unstamped = str(uuid4())
    client.execute(
        "INSERT INTO traces (id, project_id, _version) VALUES",
        [
            (gap2_in_range, project_a, 1),
            (gap2_out_of_range, project_a, 1),
            (gap2_missing_span, project_a, 1),
            (gap2_shared_other_only, project_a, 1),
            (gap2_shared_other_only, project_b, 1),
            (gap2_unstamped, project_a, 1),
        ],
    )
    client.execute(
        "INSERT INTO spans "
        "(id, trace_id, project_id, start_time, latency_ms, attrs_number, "
        "_version) VALUES",
        [
            (
                "http-gap2-in",
                gap2_in_range,
                project_a,
                gap2_ts,
                50,
                {"score_attr": 5.0},
                1,
            ),
            (
                "http-gap2-out",
                gap2_out_of_range,
                project_a,
                gap2_ts,
                250,
                {"score_attr": 50.0},
                1,
            ),
            (
                "http-gap2-other-proj",
                gap2_shared_other_only,
                project_b,
                gap2_ts,
                50,
                {"score_attr": 5.0},
                1,
            ),
            (
                "http-gap2-unstamped",
                gap2_unstamped,
                project_a,
                gap2_ts,
                50,
                {"score_attr": 5.0},
                1,
            ),
        ],
    )
    eval_payloads = [
        (1, {"trace_id": gap2_in_range, "project_id": project_a}),
        (2, {"trace_id": gap2_out_of_range, "project_id": project_a}),
        (3, {"trace_id": gap2_missing_span, "project_id": project_a}),
        (4, {"trace_id": gap2_shared_other_only, "project_id": project_a}),
        (5, {"trace_id": gap2_unstamped}),
        (6, {}),
    ]
    client.execute(
        "INSERT INTO usage_apicalllog "
        "(id, source_id, organization_id, workspace_id, status, created_at, "
        "config, _peerdb_version) VALUES",
        [
            (
                row_id,
                TEMPLATE_MAIN,
                org_id,
                workspace_id,
                "success",
                gap2_ts,
                json.dumps(json.dumps({**payload, "output": {"output": 1}})),
                1,
            )
            for row_id, payload in eval_payloads
        ],
    )

    gap3_ts = DAY_GAP3 + timedelta(minutes=5)
    gap3_shared = str(uuid4())
    gap3_sole = str(uuid4())
    client.execute(
        "INSERT INTO traces (id, project_id, _version) VALUES",
        [
            (gap3_shared, project_a, 1),
            (gap3_shared, project_b, 1),
            (gap3_sole, project_a, 1),
        ],
    )
    client.execute(
        "INSERT INTO spans (id, trace_id, project_id, start_time, _version) VALUES",
        [
            ("http-gap3-span-a-shared", gap3_shared, project_a, gap3_ts, 1),
            ("http-gap3-span-b-shared", gap3_shared, project_b, gap3_ts, 1),
            ("http-gap3-span-a-sole", gap3_sole, project_a, gap3_ts, 1),
        ],
    )
    gap3_scores = [
        (LABEL_A, gap3_shared, None, project_a, {"value": 1}),
        (LABEL_A, gap3_shared, None, project_b, {"value": 10}),
        (LABEL_A, gap3_shared, None, None, {"value": 100}),
        (LABEL_A, gap3_sole, None, None, {"value": 1000}),
        (LABEL_A, None, "http-gap3-span-a-shared", project_b, {"value": 10000}),
        (LABEL_B, gap3_shared, None, project_a, {"text": "match"}),
        (LABEL_B, gap3_shared, None, None, {"text": "ambiguous"}),
        (LABEL_B, gap3_sole, None, None, {"text": "sole"}),
        (LABEL_B, None, "http-gap3-span-b-shared", project_a, {"text": "conflict"}),
        (LABEL_B, None, "http-gap3-span-b-shared", project_b, {"text": "span_b"}),
        (LABEL_C, gap3_shared, None, project_a, {"text": "only_a"}),
    ]
    client.execute(
        "INSERT INTO model_hub_score "
        "(id, label_id, organization_id, trace_id, observation_span_id, "
        "tracer_project_id, value, created_at, _peerdb_version) VALUES",
        [
            (
                str(uuid4()),
                label_id,
                org_id,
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


@pytest.mark.api
@pytest.mark.django_db
def test_dashboard_widget_http_query_emits_project_scoped_trace_filters(
    user, workspace, monkeypatch, widget_query_cache
):
    project_a, project_b = _create_observe_projects(user, workspace)
    project_ids = [str(project_a.id), str(project_b.id)]

    clear_workspace_context()
    foreign_org = Organization.objects.create(name="Foreign Dashboard Org")
    foreign_user = User.objects.create_user(
        email=f"foreign-{uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Foreign User",
        organization=foreign_org,
        organization_role=OrganizationRoles.OWNER,
    )
    foreign_workspace = Workspace.no_workspace_objects.create(
        name="Foreign Dashboard Workspace",
        organization=foreign_org,
        is_default=True,
        is_active=True,
        created_by=foreign_user,
    )
    foreign_project = Project.no_workspace_objects.create(
        name="Foreign Dashboard Project",
        organization=foreign_org,
        workspace=foreign_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )

    client = _sign_in_workspace_client(user, workspace)
    analytics = _RecordingDashboardAnalytics()
    monkeypatch.setattr("tracer.views.dashboard.is_clickhouse_enabled", lambda: True)
    monkeypatch.setattr(
        "tracer.views.dashboard.V2AnalyticsQueryService",
        lambda *_args, **_kwargs: analytics,
    )

    widget_query_cache.clear()
    try:
        dashboard_resp = client.post(
            "/tracer/dashboard/",
            {"name": "Project Scoped Dashboard", "description": "HTTP scope checks"},
            format="json",
        )
        assert dashboard_resp.status_code == 200, dashboard_resp.content
        dashboard_id = dashboard_resp.json()["result"]["id"]

        annotation_metric = {
            "id": LABEL_A,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": LABEL_A,
            "output_type": "numeric",
            "aggregation": "sum",
        }
        widget_resp = client.post(
            f"/tracer/dashboard/{dashboard_id}/widgets/",
            {
                "name": "Scoped Annotation Widget",
                "position": 0,
                "width": 6,
                "height": 4,
                "query_config": _http_query_body(
                    project_ids,
                    annotation_metric,
                    start=DAY_GAP1,
                    filters=[
                        {
                            "column_id": "status",
                            "filter_config": {
                                "col_type": "SYSTEM_METRIC",
                                "filter_type": "text",
                                "filter_op": "equals",
                                "filter_value": "ERROR",
                            },
                        }
                    ],
                ),
                "chart_config": {"chart_type": "line"},
            },
            format="json",
        )
        assert widget_resp.status_code == 200, widget_resp.content
        widget_id = widget_resp.json()["result"]["id"]

        # Saved widget query: annotation metric + root-span status filter.
        saved_resp = client.post(
            f"/tracer/dashboard/{dashboard_id}/widgets/{widget_id}/query/",
            {},
            format="json",
        )
        assert _series_total_values(saved_resp) == [1.0]
        assert len(analytics.calls) == 1
        sql_gap1, params_gap1 = analytics.calls[0]
        compact_gap1 = _compact(sql_gap1)
        project_expr, subject_expr = _annotation_subject_exprs("v2-latest")
        assert set(params_gap1["project_ids"]) == set(project_ids)
        assert str(user.organization_id) in params_gap1.values()
        assert (
            f"({project_expr}, {subject_expr}) IN ( "
            "SELECT DISTINCT s.project_id, s.trace_id FROM"
        ) in compact_gap1
        assert "SELECT DISTINCT s.trace_id FROM" not in compact_gap1

        # Ad-hoc query: eval metric + not_between latency range filter.
        eval_resp = client.post(
            "/tracer/dashboard/query/",
            _http_query_body(
                project_ids,
                {
                    "id": "eval-range",
                    "name": TEMPLATE_MAIN,
                    "type": "eval_metric",
                    "config_id": TEMPLATE_MAIN,
                    "output_type": "SCORE",
                    "aggregation": "count",
                },
                start=DAY_GAP2,
                filters=[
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
            ),
            format="json",
        )
        assert _series_total_values(eval_resp) == [1.0]
        assert len(analytics.calls) == 2
        sql_gap2, params_gap2 = analytics.calls[1]
        compact_gap2 = _compact(sql_gap2)
        assert (
            "s.latency_ms NOT BETWEEN %(_evf_0_lo)s AND %(_evf_0_hi)s" in compact_gap2
        )
        assert "ifNull(s.span_matched, 0) = 1" in compact_gap2
        assert (params_gap2["_evf_0_lo"], params_gap2["_evf_0_hi"]) == (10, 100)

        # Ad-hoc query: annotation metric + annotation filter on shared trace.
        ann_resp = client.post(
            "/tracer/dashboard/query/",
            _http_query_body(
                project_ids,
                annotation_metric,
                start=DAY_GAP3,
                filters=[
                    {
                        "column_id": LABEL_B,
                        "output_type": "text",
                        "source": "both",
                        "filter_config": {
                            "col_type": "ANNOTATION",
                            "filter_type": "text",
                            "filter_op": "equals",
                            "filter_value": "match",
                        },
                    }
                ],
            ),
            format="json",
        )
        assert _series_total_values(ann_resp) == [1.0]
        assert len(analytics.calls) == 3
        sql_gap3, _ = analytics.calls[2]
        compact_gap3 = _compact(sql_gap3)
        assert (
            f"({project_expr}, {subject_expr}) IN ( "
            "WITH annotation_ann_metric_candidates_0 AS"
        ) in compact_gap3
        assert (
            "annotation_ann_metric_filter_0.tracer_project_id AS tracer_project_id"
            in compact_gap3
        )
        assert (
            "SELECT DISTINCT annotation_membership.project_id, "
            "annotation_membership.trace_id"
        ) in compact_gap3

        # Out-of-workspace project fails before issuing any ClickHouse query.
        foreign_resp = client.post(
            "/tracer/dashboard/query/",
            _http_query_body(
                [str(project_a.id), str(foreign_project.id)],
                annotation_metric,
                start=DAY_GAP1,
            ),
            format="json",
        )
        assert foreign_resp.status_code == 400
        assert len(analytics.calls) == 3
    finally:
        widget_query_cache.clear()


@pytest.mark.integration
@pytest.mark.django_db
def test_dashboard_widget_http_query_returns_scoped_values_from_clickhouse(
    user, workspace, monkeypatch, widget_query_cache
):
    project_a, project_b = _create_observe_projects(user, workspace)
    project_ids = [str(project_a.id), str(project_b.id)]
    client = _sign_in_workspace_client(user, workspace)

    with (
        _ch_test_owned_database("test_dashboard_http_scope_") as db,
        _ch_test_native_client(database=db) as ch_client,
    ):
        _seed_http_project_scope_tables(
            ch_client,
            org_id=str(user.organization_id),
            workspace_id=str(workspace.id),
            project_a=str(project_a.id),
            project_b=str(project_b.id),
        )
        live_analytics = _LiveDashboardAnalytics(ch_client)
        monkeypatch.setattr(
            "tracer.views.dashboard.is_clickhouse_enabled",
            lambda: True,
        )
        monkeypatch.setattr(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            lambda *_args, **_kwargs: live_analytics,
        )

        dashboard_resp = client.post(
            "/tracer/dashboard/",
            {"name": "Live Scoped Dashboard", "description": "Live CH HTTP checks"},
            format="json",
        )
        assert dashboard_resp.status_code == 200, dashboard_resp.content
        dashboard_id = dashboard_resp.json()["result"]["id"]

        annotation_metric = {
            "id": LABEL_A,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": LABEL_A,
            "output_type": "numeric",
            "aggregation": "sum",
        }
        widget_resp = client.post(
            f"/tracer/dashboard/{dashboard_id}/widgets/",
            {
                "name": "Live Scoped Annotation Widget",
                "position": 0,
                "width": 6,
                "height": 4,
                "query_config": _http_query_body(
                    project_ids,
                    annotation_metric,
                    start=DAY_GAP1,
                    filters=[
                        {
                            "column_id": "status",
                            "filter_config": {
                                "col_type": "SYSTEM_METRIC",
                                "filter_type": "text",
                                "filter_op": "equals",
                                "filter_value": "ERROR",
                            },
                        }
                    ],
                ),
                "chart_config": {"chart_type": "line"},
            },
            format="json",
        )
        assert widget_resp.status_code == 200, widget_resp.content
        widget_id = widget_resp.json()["result"]["id"]

        eval_metric = {
            "id": "eval-range",
            "name": TEMPLATE_MAIN,
            "type": "eval_metric",
            "config_id": TEMPLATE_MAIN,
            "output_type": "SCORE",
            "aggregation": "count",
        }

        try:
            for join_use_nulls in (0, 1):
                widget_query_cache.clear()
                live_analytics.join_use_nulls = join_use_nulls

                # Gap 1: saved widget status=ERROR admits only project_a (10 + 20).
                error_resp = client.post(
                    f"/tracer/dashboard/{dashboard_id}/widgets/{widget_id}/query/",
                    {},
                    format="json",
                )
                assert _series_total_values(error_resp) == [pytest.approx(30.0)]

                # Gap 1: ad-hoc status=OK admits only project_b (100 + 200).
                ok_resp = client.post(
                    "/tracer/dashboard/query/",
                    _http_query_body(
                        project_ids,
                        annotation_metric,
                        start=DAY_GAP1,
                        filters=[
                            {
                                "column_id": "status",
                                "filter_config": {
                                    "col_type": "SYSTEM_METRIC",
                                    "filter_type": "text",
                                    "filter_op": "equals",
                                    "filter_value": "OK",
                                },
                            }
                        ],
                    ),
                    format="json",
                )
                assert _series_total_values(ok_resp) == [pytest.approx(300.0)]

                # Gap 2: eval latency not_between [10, 100] excludes unmatched rows.
                eval_resp = client.post(
                    "/tracer/dashboard/query/",
                    _http_query_body(
                        project_ids,
                        eval_metric,
                        start=DAY_GAP2,
                        filters=[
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
                    ),
                    format="json",
                )
                assert _series_total_values(eval_resp) == [1]

                # Gap 3: annotation filtered by annotation enforces project ownership.
                for label_id, filter_op, filter_value, expected in (
                    (LABEL_B, "equals", "match", [pytest.approx(1.0)]),
                    (LABEL_B, "equals", "ambiguous", []),
                    (LABEL_B, "equals", "conflict", []),
                    (LABEL_C, "is_not_null", None, [pytest.approx(1.0)]),
                    (LABEL_C, "is_null", None, [pytest.approx(1010.0)]),
                ):
                    filter_config: dict[str, object] = {
                        "col_type": "ANNOTATION",
                        "filter_type": "text",
                        "filter_op": filter_op,
                    }
                    if filter_value is not None:
                        filter_config["filter_value"] = filter_value
                    ann_resp = client.post(
                        "/tracer/dashboard/query/",
                        _http_query_body(
                            project_ids,
                            annotation_metric,
                            start=DAY_GAP3,
                            filters=[
                                {
                                    "column_id": label_id,
                                    "output_type": "text",
                                    "source": "both",
                                    "filter_config": filter_config,
                                }
                            ],
                        ),
                        format="json",
                    )
                    assert _series_total_values(ann_resp) == expected
        finally:
            widget_query_cache.clear()
