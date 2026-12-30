"""Regression tests for the cataloged dashboard ``tags`` system filter."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from tracer.serializers.dashboard import DashboardQuerySerializer
from tracer.services.clickhouse.filter_value_counts import count_system_filter_values
from tracer.services.clickhouse.filter_value_reads import (
    SYSTEM_FILTER_VALUE_METRICS,
    read_span_system_filter_values,
    system_metric_url_source_spec,
)
from tracer.services.clickhouse.query_builders.dashboard import (
    DashboardQueryBuilder,
    InvalidMetricCombinationError,
    _prefix_spans_columns,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.views.dashboard import _normalize_dashboard_query_filters

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
EVAL_TEMPLATE_ID = "22222222-2222-4222-8222-222222222222"
ANNOTATION_LABEL_ID = "33333333-3333-4333-8333-333333333333"
BASE_TIME = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)
_PARAM_RE = re.compile(r"%\((?P<name>[A-Za-z0-9_]+)\)s")


def _tags_filter(
    *,
    filter_op: str = "contains",
    filter_value: object = None,
    include_source: bool = False,
) -> dict:
    config: dict[str, object] = {
        "filter_type": "array",
        "filter_op": filter_op,
        "col_type": "SYSTEM_METRIC",
    }
    if filter_op not in {"is_null", "is_not_null"} or filter_value is not None:
        config["filter_value"] = ["rag"] if filter_value is None else filter_value
    leaf: dict[str, object] = {
        "column_id": "tags",
        "property_id": "system_attribute:traces:tags",
        "output_type": "array",
        "filter_config": config,
    }
    if include_source:
        leaf["source"] = "traces"
    return leaf


def _validated_config(
    *,
    metrics: list[dict] | None = None,
    filters: list[dict] | None = None,
    breakdowns: list[dict] | None = None,
    time_range: dict | None = None,
) -> dict:
    payload: dict[str, object] = {
        "workflow": "observability",
        "project_ids": [PROJECT_ID],
        "time_range": time_range or {"preset": "7D"},
        "granularity": "day",
        "metrics": metrics
        or [
            {
                "name": "span_count",
                "type": "system_metric",
                "aggregation": "count",
            }
        ],
        "filters": filters or [],
        "breakdowns": breakdowns or [],
    }
    serializer = DashboardQuerySerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    config = _normalize_dashboard_query_filters(serializer.validated_data)
    config["organization_id"] = str(uuid4())
    config["workspace_id"] = str(uuid4())
    return config


def _bound_placeholders(sql: str) -> set[str]:
    return set(_PARAM_RE.findall(sql))


@pytest.mark.unit
@pytest.mark.parametrize(
    "builder_cls", [DashboardQueryBuilder, DashboardQueryBuilderV2]
)
@pytest.mark.parametrize("placement", ["global", "per-metric"])
@pytest.mark.parametrize(
    ("filter_op", "filter_value"),
    [
        ("contains", ["rag"]),
        ("contains", ["rag", "guardrail"]),
        ("not_contains", ["rag"]),
        ("is_not_null", None),
        ("is_null", None),
    ],
)
def test_cataloged_tags_filter_compiles_for_widget_editor_payload(
    builder_cls,
    placement,
    filter_op,
    filter_value,
):
    tags_leaf = _tags_filter(filter_op=filter_op, filter_value=filter_value)
    metric: dict[str, object] = {
        "name": "span_count",
        "type": "system_metric",
        "aggregation": "count",
    }
    if placement == "per-metric":
        metric["filters"] = [tags_leaf]
        config = _validated_config(metrics=[metric])
    else:
        config = _validated_config(metrics=[metric], filters=[tags_leaf])

    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=False,
    ):
        sql, params, _meta = builder_cls(config).build_all_queries()[0]

    assert "JSONExtractArrayRaw(tags)" in sql
    assert "arrayJoin(JSONExtract(tags" not in sql
    assert _bound_placeholders(sql) <= params.keys()
    if filter_op in {"contains", "not_contains"}:
        assert tuple(filter_value) in params.values()


@pytest.mark.unit
def test_multi_metric_widget_with_tags_filter_compiles_all_five_trace_metrics():
    metrics = [
        {"name": "trace_count", "type": "system_metric", "aggregation": "avg"},
        {"name": "span_count", "type": "system_metric", "aggregation": "avg"},
        {"name": "error_rate", "type": "system_metric", "aggregation": "avg"},
        {"name": "tokens", "type": "system_metric", "aggregation": "sum"},
        {"name": "session_count", "type": "system_metric", "aggregation": "avg"},
    ]
    config = _validated_config(
        metrics=metrics,
        filters=[_tags_filter(filter_op="contains", filter_value=["rag"])],
    )
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=False,
    ):
        queries = DashboardQueryBuilderV2(config).build_all_queries()

    assert len(queries) == 5
    for sql, params, _meta in queries:
        assert "JSONExtractArrayRaw(tags)" in sql
        assert ("rag",) in params.values()
        assert _bound_placeholders(sql) <= params.keys()


@pytest.mark.unit
@pytest.mark.parametrize(
    "builder_cls", [DashboardQueryBuilder, DashboardQueryBuilderV2]
)
def test_tags_filter_compiles_across_custom_eval_and_annotation_metrics(
    builder_cls,
    monkeypatch,
):
    tags_leaf = _tags_filter(
        filter_op="contains", filter_value=["rag"], include_source=True
    )
    metrics = [
        {
            "name": "customer.latency",
            "attribute_key": "customer.latency",
            "attribute_type": "number",
            "type": "custom_attribute",
            "aggregation": "avg",
        },
        {
            "name": EVAL_TEMPLATE_ID,
            "config_id": EVAL_TEMPLATE_ID,
            "type": "eval_metric",
            "output_type": "SCORE",
            "aggregation": "avg",
        },
        {
            "name": ANNOTATION_LABEL_ID,
            "label_id": ANNOTATION_LABEL_ID,
            "type": "annotation_metric",
            "output_type": "numeric",
            "aggregation": "avg",
        },
    ]
    config = _validated_config(metrics=metrics, filters=[tags_leaf])
    monkeypatch.setattr(
        DashboardQueryBuilder,
        "_resolve_eval_template_identity",
        lambda self, payload, fallback: fallback,
    )

    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=False,
    ):
        queries = builder_cls(config).build_all_queries()

    assert len(queries) == 3
    custom_sql, custom_params, _ = queries[0]
    eval_sql, eval_params, _ = queries[1]
    ann_sql, ann_params, _ = queries[2]

    assert "JSONExtractArrayRaw(tags)" in custom_sql
    assert ("rag",) in custom_params.values()
    assert _bound_placeholders(custom_sql) <= custom_params.keys()

    assert "JSONExtractArrayRaw(s.tags)" in eval_sql
    assert "ifNull(s.span_matched, 0) = 1" in eval_sql
    assert ("rag",) in eval_params.values()
    assert _bound_placeholders(eval_sql) <= eval_params.keys()

    assert "JSONExtractArrayRaw(s.tags)" in ann_sql
    assert ("rag",) in ann_params.values()
    assert _bound_placeholders(ann_sql) <= ann_params.keys()


@pytest.mark.unit
def test_tags_filter_qualifies_column_under_annotation_breakdown():
    config = _validated_config(
        filters=[_tags_filter(filter_op="contains", filter_value=["rag"])],
        breakdowns=[
            {
                "name": ANNOTATION_LABEL_ID,
                "label_id": ANNOTATION_LABEL_ID,
                "type": "annotation_metric",
                "output_type": "categorical",
                "source": "traces",
            }
        ],
    )
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=False,
    ):
        sql, params, _meta = DashboardQueryBuilderV2(config).build_all_queries()[0]

    assert "JSONExtractArrayRaw(s.tags)" in sql
    assert "toString(JSONType(s.tags)) = 'Array'" in sql
    assert "%(f_0_tags_string)s" in sql
    assert params["f_0_tags_string"] == ("rag",)
    assert _bound_placeholders(sql) <= params.keys()


@pytest.mark.unit
def test_prefix_spans_columns_qualifies_tags_without_rewriting_literals_or_params():
    clause = (
        "((toString(JSONType(tags)) = 'Array') AND "
        "arrayExists(item -> JSONExtractString(item) IN %(f_0_tags_string)s "
        "AND item != 'tags', JSONExtractArrayRaw(tags)))"
    )
    prefixed = _prefix_spans_columns(clause)
    assert "JSONType(s.tags)" in prefixed
    assert "JSONExtractArrayRaw(s.tags)" in prefixed
    assert "%(f_0_tags_string)s" in prefixed
    assert "item != 'tags'" in prefixed


@pytest.mark.unit
def test_dashboard_v2_tags_filter_overlays_saved_tags_when_enabled():
    config = _validated_config(
        filters=[_tags_filter(filter_op="contains", filter_value=["vip"])]
    )
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=True,
    ):
        builder = DashboardQueryBuilderV2(config)
        builder._latest_state_spans_required = True
        sql, params, _meta = builder.build_all_queries()[0]

    assert "FROM spans AS finalized FINAL" in sql
    assert "FROM saved_tags" in sql
    assert "AS sv_span" in sql
    assert "AS sv_trace" in sql
    assert "JSONExtractArrayRaw(tags)" in sql
    assert ("vip",) in params.values()
    assert _bound_placeholders(sql) <= params.keys()


@pytest.mark.unit
def test_multiple_tags_filters_use_distinct_params_and_lambda_aliases():
    config = _validated_config(
        filters=[
            _tags_filter(filter_op="contains", filter_value=["qa-1229"]),
            _tags_filter(filter_op="not_contains", filter_value=["error"]),
        ]
    )
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=False,
    ):
        sql, params, _meta = DashboardQueryBuilderV2(config).build_all_queries()[0]

    assert params["f_0_tags_string"] == ("qa-1229",)
    assert params["f_1_tags_string"] == ("error",)
    assert "latest_json_item_0" in sql
    assert "latest_json_item_1" in sql
    assert _bound_placeholders(sql) <= params.keys()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("operator", "value"),
    [
        ("greater_than", ["rag"]),
        ("str_contains", []),
        ("str_contains", None),
        ("str_contains", [""]),
        ("str_contains", "rag"),
    ],
)
def test_invalid_tags_filter_shapes_raise_invalid_metric_combination(operator, value):
    config = _validated_config(
        filters=[_tags_filter(filter_op="contains", filter_value=["rag"])]
    )
    config["filters"][0]["operator"] = operator
    config["filters"][0]["value"] = value

    with pytest.raises(InvalidMetricCombinationError):
        DashboardQueryBuilderV2(config).build_all_queries()


@pytest.mark.unit
def test_cataloged_tags_remains_rejected_as_metric_or_breakdown():
    metric_config = {
        "project_ids": [PROJECT_ID],
        "organization_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "granularity": "day",
        "time_range": {"preset": "7D"},
        "metrics": [
            {
                "id": "tags",
                "name": "tags",
                "property_id": "system_attribute:traces:tags",
                "type": "system_metric",
                "aggregation": "count",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }
    with pytest.raises(
        InvalidMetricCombinationError,
        match="Unsupported cataloged system metric: tags",
    ):
        DashboardQueryBuilder(metric_config).build_all_queries()

    breakdown_config = {
        **metric_config,
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
        "breakdowns": [
            {
                "name": "tags",
                "property_id": "system_attribute:traces:tags",
                "type": "system_metric",
                "source": "traces",
            }
        ],
    }
    with pytest.raises(
        InvalidMetricCombinationError,
        match="Unsupported cataloged system breakdown: tags",
    ):
        DashboardQueryBuilder(breakdown_config).build_all_queries()


@pytest.mark.unit
def test_tags_filter_value_suggestions_reuse_tag_reader_and_url_gate():
    assert "tags" in SYSTEM_FILTER_VALUE_METRICS
    assert system_metric_url_source_spec("tags") == ("", "", True)

    calls: list[tuple[str, dict]] = []

    def _execute(sql: str, params: dict, **_kwargs: object) -> SimpleNamespace:
        calls.append((sql, params))
        return SimpleNamespace(data=[{"val": "rag"}, {"val": "qa-1229"}])

    analytics = SimpleNamespace(execute_ch_query=_execute)
    with patch(
        "tracer.services.clickhouse.filter_value_reads.saved_tags_joinable",
        return_value=False,
    ):
        result = read_span_system_filter_values(
            analytics,
            project_ids=[PROJECT_ID],
            metric_name="tags",
            now=BASE_TIME,
        )

    assert result.values == ("rag", "qa-1229")
    assert len(calls) == 1
    assert "JSONExtract" in calls[0][0]
    assert (
        count_system_filter_values(
            analytics,
            project_ids=[PROJECT_ID],
            metric_name="tags",
            values=("rag",),
            now=BASE_TIME,
        )
        == {}
    )


def _ch_literal(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, datetime):
        utc_dt = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        return f"'{utc_dt.strftime('%Y-%m-%d %H:%M:%S.%f')}'"
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_ch_literal(item) for item in value)
        return f"[{inner}]"
    escaped = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _execute_chdb(session: object, sql: str, params: dict[str, object]) -> list[dict]:
    rendered = _PARAM_RE.sub(
        lambda match: _ch_literal(params[match.group("name")]), sql
    )
    raw = session.query(rendered, "JSONEachRow").bytes().decode("utf-8").strip()  # type: ignore[attr-defined]
    if not raw:
        return []
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


@pytest.mark.unit
def test_dashboard_tags_filter_executes_without_row_fanout_and_with_saved_tags():
    chdb = pytest.importorskip("chdb")
    session = chdb.session.Session()
    try:
        session.query(
            """
            CREATE TABLE spans (
                project_id UUID,
                observation_type LowCardinality(String),
                service_name LowCardinality(String) DEFAULT 'svc',
                start_time DateTime64(6, 'UTC'),
                trace_id String,
                id String,
                parent_span_id String DEFAULT '',
                status LowCardinality(String) DEFAULT 'OK',
                total_tokens Int32 DEFAULT 0,
                tags String DEFAULT '[]',
                is_deleted UInt8 DEFAULT 0,
                _version UInt64 DEFAULT 1
            ) ENGINE = ReplacingMergeTree(_version, is_deleted)
            ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time), trace_id, id)
            """
        )
        session.query(
            """
            CREATE TABLE saved_tags (
                project_id UUID,
                entity_type LowCardinality(String),
                entity_id String,
                tags String DEFAULT '[]',
                organization_id UUID,
                workspace_id Nullable(UUID),
                updated_by Nullable(UUID),
                version DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
                is_deleted UInt8 DEFAULT 0
            ) ENGINE = ReplacingMergeTree(version, is_deleted)
            ORDER BY (project_id, entity_type, entity_id)
            """
        )

        trace_rag = str(uuid4())
        trace_guardrail = str(uuid4())
        trace_empty = str(uuid4())
        trace_blank = str(uuid4())
        trace_object = str(uuid4())
        trace_saved_cleared = str(uuid4())
        org_id = str(uuid4())

        start_str = BASE_TIME.strftime("%Y-%m-%d %H:%M:%S.%f")
        session.query(
            f"""
            INSERT INTO spans (
                project_id, observation_type, service_name, start_time,
                trace_id, id, parent_span_id, status, total_tokens, tags, is_deleted, _version
            ) VALUES
                ('{PROJECT_ID}', 'llm', 'svc', '{start_str}', '{trace_rag}', 'sp-rag-1', '', 'OK', 100, '["qa-1229","rag","v1"]', 0, 1),
                ('{PROJECT_ID}', 'tool', 'svc', '{start_str}', '{trace_rag}', 'sp-rag-2', 'sp-rag-1', 'OK', 50, '["qa-1229","rag","v1"]', 0, 1),
                ('{PROJECT_ID}', 'llm', 'svc', '{start_str}', '{trace_guardrail}', 'sp-guard-1', '', 'OK', 200, '["qa-1229","guardrail"]', 0, 1),
                ('{PROJECT_ID}', 'llm', 'svc', '{start_str}', '{trace_empty}', 'sp-empty-1', '', 'OK', 10, '[]', 0, 1),
                ('{PROJECT_ID}', 'llm', 'svc', '{start_str}', '{trace_blank}', 'sp-blank-1', '', 'OK', 20, '', 0, 1),
                ('{PROJECT_ID}', 'llm', 'svc', '{start_str}', '{trace_object}', 'sp-obj-1', '', 'OK', 30, '[{{"name":"vip","color":"#7857FC"}}]', 0, 1),
                ('{PROJECT_ID}', 'llm', 'svc', '{start_str}', '{trace_saved_cleared}', 'sp-clr-1', '', 'OK', 40, '["rag"]', 0, 1)
            """
        )
        session.query(
            f"""
            INSERT INTO saved_tags (
                project_id, entity_type, entity_id, tags, organization_id,
                workspace_id, updated_by, version, is_deleted
            ) VALUES
                ('{PROJECT_ID}', 'span', 'sp-clr-1', '[]', '{org_id}', NULL, NULL, '{start_str}', 0),
                ('{PROJECT_ID}', 'trace', '{trace_empty}', '["saved-trace"]', '{org_id}', NULL, NULL, '{start_str}', 0)
            """
        )

        time_range = {
            "custom_start": (BASE_TIME - timedelta(hours=1)).isoformat(),
            "custom_end": (BASE_TIME + timedelta(hours=1)).isoformat(),
        }

        def _query_value(
            metric_name: str,
            aggregation: str,
            filter_op: str,
            filter_value: object = None,
            *,
            saved_tags: bool = False,
            latest_state: bool = True,
        ) -> int:
            config = _validated_config(
                metrics=[
                    {
                        "name": metric_name,
                        "type": "system_metric",
                        "aggregation": aggregation,
                    }
                ],
                filters=[_tags_filter(filter_op=filter_op, filter_value=filter_value)],
                time_range=time_range,
            )
            with patch(
                "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
                return_value=saved_tags,
            ):
                builder = DashboardQueryBuilderV2(config)
                builder._latest_state_spans_required = latest_state
                sql, params, _meta = builder.build_all_queries()[0]
            rows = _execute_chdb(session, sql, params)
            return sum(int(row["value"]) for row in rows)

        # Zero row fan-out: sp-rag-1 and sp-rag-2 each have 3 tags ["qa-1229","rag","v1"],
        # and matching two of them must still count each span and its tokens once.
        for latest_state in (False, True):
            assert (
                _query_value(
                    "span_count",
                    "count",
                    "contains",
                    ["rag", "v1"],
                    latest_state=latest_state,
                )
                == 3
            )
        assert _query_value("trace_count", "count", "contains", ["rag", "v1"]) == 2
        assert _query_value("tokens", "sum", "contains", ["rag", "v1"]) == 190

        # Multi-tag span carrying "rag" is excluded by not_contains ["rag"], while
        # empty/blank/non-matching spans are retained once each.
        assert _query_value("span_count", "count", "not_contains", ["rag"]) == 4
        assert _query_value("tokens", "sum", "not_contains", ["rag"]) == 260

        # Object tag matches by name only, never by color.
        assert _query_value("span_count", "count", "contains", ["vip"]) == 1
        assert _query_value("span_count", "count", "contains", ["#7857FC"]) == 0

        # Presence operators treat [] and '' as empty.
        assert _query_value("span_count", "count", "is_not_null") == 5
        assert _query_value("span_count", "count", "is_null") == 2

        # With saved_tags enabled: sp-clr-1 cleared to [], trace_empty gained "saved-trace".
        assert (
            _query_value("span_count", "count", "contains", ["rag"], saved_tags=True)
            == 2
        )
        assert (
            _query_value(
                "span_count", "count", "contains", ["saved-trace"], saved_tags=True
            )
            == 1
        )
        assert _query_value("span_count", "count", "is_null", saved_tags=True) == 2
    finally:
        session.cleanup()
