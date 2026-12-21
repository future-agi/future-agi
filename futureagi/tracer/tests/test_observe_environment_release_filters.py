"""End-to-end backend tests for Observe environment and release filters.

Covers:
1. Property catalog (`source_adapters._SYSTEM_PROPERTY_SPECS`) and dashboard
   metrics catalog (`dashboard_metrics_catalog.build_metrics_catalog`).
2. `filter_value_reads` (legacy + cursor pagination + URL source spec) via
   `ENVIRONMENT_READ_SQL` / `RELEASE_READ_SQL`, strict parameter binding,
   and fail-closed empty project scope.
3. `ClickHouseFilterBuilderV2` default `NORMAL` promotion vs explicit
   `SPAN_ATTRIBUTE`, and intentional v1 `SYSTEM_METRIC_MAP` scoping.
4. `DashboardQueryBuilder` and `DashboardQueryBuilderV2` filters, breakdowns,
   metrics, `is_set`/`is_not_set`, expression qualification, and exact replay.
5. 300-trace embedded ClickHouse (`chdb`) execution across two tenant projects
   verifying 039 columns, pre-039 `attrs_string` + `resource_attrs` fallbacks,
   soft-delete exclusion, and strict cross-tenant isolation.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from tracer.services.clickhouse.filter_value_reads import (
    SYSTEM_FILTER_VALUE_METRICS,
    read_span_system_filter_value_cursor_page,
    read_span_system_filter_values,
    system_metric_url_source_spec,
)
from tracer.services.clickhouse.query_builders.dashboard import (
    METRIC_UNITS,
    SYSTEM_METRICS,
    DashboardQueryBuilder,
)
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.v2.property_catalog.models import PropertyRole
from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
    canonical_system_definitions,
    system_property_value_adapter,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ENVIRONMENT_READ_SQL,
    RELEASE_READ_SQL,
    ClickHouseFilterBuilderV2,
)
from tracer.services.dashboard_metrics_catalog import build_metrics_catalog

TENANT_A_PROJECT = str(UUID(int=101))
TENANT_B_PROJECT = str(UUID(int=202))
BASE_TIME = datetime(2026, 12, 17, 0, 0, 0, tzinfo=UTC)

_PARAM_RE = re.compile(r"%\((?P<name>[A-Za-z0-9_]+)\)s")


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


def _render_chdb_sql(sql: str, params: dict[str, object]) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group("name")
        return _ch_literal(params[key])

    return _PARAM_RE.sub(_replace, sql)


def _chdb_query_rows(
    session: object, sql: str, params: dict[str, object]
) -> list[dict[str, object]]:
    rendered = _render_chdb_sql(sql, params)
    # Strip SETTINGS clauses unsupported by embedded chdb if needed? Keep real SQL first.
    raw = session.query(rendered, "JSONEachRow").bytes().decode("utf-8").strip()  # type: ignore[attr-defined]
    if not raw:
        return []
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


@pytest.mark.unit
def test_property_catalog_and_dashboard_metrics_catalog_include_environment_and_release():
    defs_by_id = {item.property_id: item for item in canonical_system_definitions()}
    for source in ("traces", "spans"):
        for name, label in (("environment", "Environment"), ("release", "Release")):
            prop_id = f"system_attribute:{source}:{name}"
            assert prop_id in defs_by_id
            definition = defs_by_id[prop_id]
            assert definition.display_name == label
            assert definition.value_type == "string"
            assert definition.role == PropertyRole.DIMENSION
            assert system_property_value_adapter(source, name) is not None

    catalog = build_metrics_catalog(
        workspace=SimpleNamespace(id=UUID(int=1), organization_id=UUID(int=2)),
        include_custom_attributes=False,
        category="system_metric",
        source="traces",
        _resolved_project_scope=([], False),
    )
    by_name = {entry["name"]: entry for entry in catalog}
    assert by_name["environment"]["display_name"] == "Environment"
    assert by_name["environment"]["category"] == "system_metric"
    assert by_name["environment"]["type"] == "string"
    assert (
        by_name["environment"]["property_id"] == "system_attribute:traces:environment"
    )
    assert by_name["release"]["display_name"] == "Release"
    assert by_name["release"]["category"] == "system_metric"
    assert by_name["release"]["type"] == "string"
    assert by_name["release"]["property_id"] == "system_attribute:traces:release"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("metric_name", "expected_expr"),
    [
        ("environment", ENVIRONMENT_READ_SQL),
        ("release", RELEASE_READ_SQL),
    ],
)
def test_filter_value_reads_use_read_expressions_and_bind_params(
    metric_name: str, expected_expr: str
):
    assert metric_name in SYSTEM_FILTER_VALUE_METRICS
    spec = system_metric_url_source_spec(metric_name)
    assert spec == (expected_expr, f"{expected_expr} != ''", False)

    hostile_search = "prod' OR 1=1 --"
    captured: list[tuple[str, dict[str, object]]] = []

    def execute(
        sql: str, params: dict[str, object], **_kwargs: object
    ) -> SimpleNamespace:
        captured.append((sql, dict(params)))
        return SimpleNamespace(data=[{"val": "prod"}])

    analytics = SimpleNamespace(execute_ch_query=execute)

    # Empty project scope fails closed without querying ClickHouse.
    empty_legacy = read_span_system_filter_values(
        analytics, project_ids=[], metric_name=metric_name, now=BASE_TIME
    )
    assert empty_legacy.values == ()
    empty_cursor = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[],
        metric_name=metric_name,
        window_start=BASE_TIME - timedelta(days=1),
        window_end=BASE_TIME,
        page_size=50,
    )
    assert empty_cursor.values == ()
    assert captured == []

    legacy = read_span_system_filter_values(
        analytics,
        project_ids=[TENANT_A_PROJECT],
        metric_name=metric_name,
        search=hostile_search,
        now=BASE_TIME,
    )
    assert legacy.values == ("prod",)
    legacy_sql, legacy_params = captured[-1]
    assert f"argMax(tuple({expected_expr}), _version).1 AS raw_value" in legacy_sql
    assert hostile_search not in legacy_sql
    assert legacy_params["filter_value_search"] == hostile_search
    assert legacy_params["project_ids"] == (TENANT_A_PROJECT,)

    cursor = read_span_system_filter_value_cursor_page(
        analytics,
        project_ids=[TENANT_A_PROJECT],
        metric_name=metric_name,
        search=hostile_search,
        window_start=BASE_TIME - timedelta(days=1),
        window_end=BASE_TIME,
        page_size=50,
    )
    assert cursor.values == ("prod",)
    cursor_sql, cursor_params = captured[-1]
    assert f"argMax(tuple({expected_expr}), _version).1 AS raw_value" in cursor_sql
    assert hostile_search not in cursor_sql
    assert cursor_params["filter_value_search"] == hostile_search
    assert cursor_params["project_ids"] == (TENANT_A_PROJECT,)


@pytest.mark.unit
def test_v2_filter_builder_promotes_normal_col_type_and_v1_map_excludes_v2_columns():
    assert "environment" not in ClickHouseFilterBuilder.SYSTEM_METRIC_MAP
    assert "release" not in ClickHouseFilterBuilder.SYSTEM_METRIC_MAP

    for col_id, expected_expr in (
        ("environment", ENVIRONMENT_READ_SQL),
        ("release", RELEASE_READ_SQL),
    ):
        normal_builder = ClickHouseFilterBuilderV2(query_mode="trace")
        normal_sql, normal_params = normal_builder.translate(
            [
                {
                    "column_id": col_id,
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "staging",
                    },
                }
            ]
        )
        assert expected_expr in normal_sql
        assert "staging" in normal_params.values()

        attr_builder = ClickHouseFilterBuilderV2(query_mode="span")
        attr_sql, attr_params = attr_builder.translate(
            [
                {
                    "column_id": col_id,
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "custom-val",
                    },
                }
            ]
        )
        assert expected_expr not in attr_sql
        assert "custom-val" in attr_params.values()


@pytest.mark.unit
def test_dashboard_maps_and_v2_queries_wire_environment_and_release():
    assert SYSTEM_METRICS["environment"] == ("spans", ENVIRONMENT_READ_SQL)
    assert SYSTEM_METRICS["release"] == ("spans", RELEASE_READ_SQL)
    assert METRIC_UNITS["environment"] == ""
    assert METRIC_UNITS["release"] == ""
    assert (
        DashboardQueryBuilder._BREAKDOWN_COL_MAP["environment"] == ENVIRONMENT_READ_SQL
    )
    assert DashboardQueryBuilder._BREAKDOWN_COL_MAP["release"] == RELEASE_READ_SQL
    assert (
        DashboardQueryBuilder._STRING_FILTER_COL["environment"] == ENVIRONMENT_READ_SQL
    )
    assert DashboardQueryBuilder._STRING_FILTER_COL["release"] == RELEASE_READ_SQL

    qualified_env = DashboardQueryBuilder._qualify_span_expression(
        ENVIRONMENT_READ_SQL, "s"
    )
    assert "trimBoth(toString(s.environment)," in qualified_env
    assert "NOT IN ('', 'default')" in qualified_env
    assert "s.attrs_string['langfuse.environment']" in qualified_env
    assert "s.resource_attrs.environment.:String" in qualified_env
    assert "s.resource_attrs.s.environment" not in qualified_env

    hostile = "prod'; DROP TABLE spans; --"
    base_config = {
        "project_ids": [TENANT_A_PROJECT],
        "start_date": (BASE_TIME - timedelta(hours=2)).isoformat(),
        "end_date": (BASE_TIME + timedelta(hours=2)).isoformat(),
        "granularity": "hour",
        "metrics": [
            {
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        ],
    }

    sql_eq, params_eq, _ = DashboardQueryBuilderV2(
        {
            **base_config,
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "environment",
                    "operator": "equal_to",
                    "value": hostile,
                },
                {
                    "metric_type": "system_metric",
                    "metric_name": "release",
                    "operator": "is_set",
                },
            ],
            "breakdowns": [{"type": "system_metric", "name": "release"}],
        }
    ).build_all_queries()[0]
    assert ENVIRONMENT_READ_SQL in sql_eq
    assert RELEASE_READ_SQL in sql_eq
    assert hostile not in sql_eq
    assert hostile in params_eq.values()

    sql_env_presence, _, _ = DashboardQueryBuilderV2(
        {
            **base_config,
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "environment",
                    "operator": "is_set",
                }
            ],
        }
    ).build_all_queries()[0]
    assert (
        f"({ENVIRONMENT_READ_SQL} != '' AND {ENVIRONMENT_READ_SQL} != 'default')"
        in sql_env_presence
    )

    sql_env_unset, _, _ = DashboardQueryBuilderV2(
        {
            **base_config,
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "environment",
                    "operator": "is_not_set",
                }
            ],
        }
    ).build_all_queries()[0]
    assert (
        f"({ENVIRONMENT_READ_SQL} = '' OR {ENVIRONMENT_READ_SQL} = 'default')"
        in sql_env_unset
    )


@pytest.mark.unit
def test_dashboard_v2_exact_replay_packs_env_release_only_when_referenced():
    custom_filter = {
        "metric_type": "custom_attribute",
        "metric_name": "customer.tier",
        "operator": "equal_to",
        "value": "enterprise",
        "canonical_filter": {
            "column_id": "customer.tier",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "enterprise",
            },
        },
    }
    base_config = {
        "project_ids": [TENANT_A_PROJECT],
        "start_date": (BASE_TIME - timedelta(hours=2)).isoformat(),
        "end_date": (BASE_TIME + timedelta(hours=2)).isoformat(),
        "granularity": "hour",
        "metrics": [
            {
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        ],
    }

    without_env_builder = DashboardQueryBuilderV2(
        {**base_config, "filters": [custom_filter]}
    )
    without_env_sql, _ = without_env_builder._build_metric_query_for_snapshot_mode(
        without_env_builder.metrics[0], latest_state=True
    )
    assert "dashboard_candidate_source.resource_attrs" not in without_env_sql
    assert "dashboard_candidate_source.environment" not in without_env_sql

    with_env_builder = DashboardQueryBuilderV2(
        {
            **base_config,
            "filters": [
                custom_filter,
                {
                    "metric_type": "system_metric",
                    "metric_name": "environment",
                    "operator": "equal_to",
                    "value": "prod",
                },
            ],
            "breakdowns": [{"type": "system_metric", "name": "release"}],
        }
    )
    with_env_sql, _ = with_env_builder._build_metric_query_for_snapshot_mode(
        with_env_builder.metrics[0], latest_state=True
    )
    assert "dashboard_candidate_source.resource_attrs" in with_env_sql
    assert "dashboard_candidate_source.environment" in with_env_sql
    assert "dashboard_candidate_source.release" in with_env_sql
    assert "'deployment.environment.name'" in with_env_sql
    assert "'service.version'" in with_env_sql


@pytest.mark.unit
def test_300_trace_chdb_end_to_end_environment_and_release_queries():
    chdb = pytest.importorskip("chdb")
    session = chdb.session.Session()
    session.query(
        """
        CREATE TABLE spans (
            project_id UUID,
            org_id UUID DEFAULT toUUID('00000000-0000-0000-0000-000000000000'),
            project_version_id Nullable(UUID) DEFAULT NULL,
            trace_id String,
            id String,
            parent_span_id Nullable(String),
            trace_session_id Nullable(UUID),
            end_user_id Nullable(UUID),
            prompt_version_id Nullable(UUID),
            prompt_label_id Nullable(UUID),
            custom_eval_config_id Nullable(UUID) DEFAULT NULL,
            name String DEFAULT '',
            observation_type LowCardinality(String),
            service_name LowCardinality(String),
            status LowCardinality(String) DEFAULT 'OK',
            status_message String DEFAULT '',
            model LowCardinality(String) DEFAULT '',
            provider LowCardinality(String) DEFAULT '',
            gen_ai_system LowCardinality(String) DEFAULT '',
            gen_ai_operation LowCardinality(String) DEFAULT '',
            operation_name LowCardinality(String) DEFAULT '',
            start_time DateTime64(6, 'UTC'),
            end_time DateTime64(6, 'UTC'),
            latency_ms Float64 DEFAULT 10.0,
            cost Float64 DEFAULT 0.01,
            prompt_tokens UInt32 DEFAULT 0,
            completion_tokens UInt32 DEFAULT 0,
            total_tokens UInt32 DEFAULT 0,
            input String DEFAULT '',
            output String DEFAULT '',
            input_gcs_url String DEFAULT '',
            output_gcs_url String DEFAULT '',
            tags String DEFAULT '[]',
            eval_status LowCardinality(String) DEFAULT '',
            semconv_source LowCardinality(String) DEFAULT '',
            attrs_string Map(String, String),
            attrs_number Map(String, Float64),
            attrs_bool Map(String, UInt8),
            attributes_extra String DEFAULT '{}',
            span_events String DEFAULT '[]',
            resource_attrs JSON,
            metadata String DEFAULT '{}',
            created_at DateTime64(6, 'UTC') DEFAULT now64(6),
            updated_at DateTime64(6, 'UTC') DEFAULT now64(6),
            environment LowCardinality(String) DEFAULT 'default',
            release LowCardinality(String) DEFAULT '',
            is_deleted UInt8 DEFAULT 0,
            _version UInt64 DEFAULT 1
        ) ENGINE = ReplacingMergeTree(_version)
        ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time), trace_id, id)
        """
    )

    # Seed 300 traces: 240 in TENANT_A_PROJECT + 60 in TENANT_B_PROJECT.
    # Breakdown of TENANT_A_PROJECT (240 traces):
    # - 80 live traces with 039 populated columns: environment='prod', release='v2.1.0'
    # - 60 live traces (pre-039 columns 'default'/'') with attrs_string fallback:
    #     deployment.environment.name='staging', service.version='v2.2.0'
    # - 50 live traces (pre-039 columns 'default'/'') with resource_attrs JSON fallback:
    #     deployment.environment='canary', langfuse.release='r-2026.12'
    # - 30 live traces with unset environment ('default') and unset release ('')
    # - 20 traces written then tombstoned at _version=2 (environment='deleted-env', release='deleted-rel')
    # Breakdown of TENANT_B_PROJECT (60 traces):
    # - 60 live traces with environment='tenant-b-secret-env', release='tenant-b-secret-rel'
    rows_sql: list[str] = []

    def add_row(
        *,
        project_id: str,
        trace_idx: int,
        env_col: str = "default",
        rel_col: str = "",
        attrs_str: dict[str, str] | None = None,
        resource_json: dict[str, str] | None = None,
        is_deleted: int = 0,
        version: int = 1,
    ) -> None:
        ts = (BASE_TIME + timedelta(seconds=trace_idx)).strftime(
            "%Y-%m-%d %H:%M:%S.000000"
        )
        map_items = ", ".join(
            f"{_ch_literal(k)}: {_ch_literal(v)}" for k, v in (attrs_str or {}).items()
        )
        res_lit = _ch_literal(json.dumps(resource_json or {}))
        rows_sql.append(
            f"('{project_id}', 'trace-{trace_idx}', 'span-{trace_idx}', NULL, NULL, NULL, NULL, NULL, "
            f"'root', 'llm', 'api', 'OK', '', 'gpt-4o', 'openai', '{ts}', '{ts}', 10.0, 0.01, "
            f"10, 5, 15, '', '', '[]', {{{map_items}}}, {{}}, {{}}, '{{}}', '[]', {res_lit}, '{{}}', "
            f"{_ch_literal(env_col)}, {_ch_literal(rel_col)}, {is_deleted}, {version})"
        )

    for i in range(80):
        add_row(
            project_id=TENANT_A_PROJECT,
            trace_idx=i,
            env_col="prod",
            rel_col="v2.1.0",
            attrs_str={"customer.tier": "enterprise"},
        )
    for i in range(80, 140):
        add_row(
            project_id=TENANT_A_PROJECT,
            trace_idx=i,
            attrs_str={
                "deployment.environment.name": "staging",
                "service.version": "v2.2.0",
                "customer.tier": "enterprise",
            },
        )
    for i in range(140, 190):
        add_row(
            project_id=TENANT_A_PROJECT,
            trace_idx=i,
            resource_json={
                "deployment.environment": "canary",
                "langfuse.release": "r-2026.12",
            },
        )
    for i in range(190, 220):
        add_row(project_id=TENANT_A_PROJECT, trace_idx=i)
    for i in range(220, 240):
        add_row(
            project_id=TENANT_A_PROJECT,
            trace_idx=i,
            env_col="deleted-env",
            rel_col="deleted-rel",
            is_deleted=0,
            version=1,
        )
        add_row(
            project_id=TENANT_A_PROJECT,
            trace_idx=i,
            env_col="deleted-env",
            rel_col="deleted-rel",
            is_deleted=1,
            version=2,
        )
    for i in range(240, 300):
        add_row(
            project_id=TENANT_B_PROJECT,
            trace_idx=i,
            env_col="tenant-b-secret-env",
            rel_col="tenant-b-secret-rel",
            attrs_str={"customer.tier": "enterprise"},
        )

    insert_prefix = (
        "INSERT INTO spans (project_id, trace_id, id, parent_span_id, "
        "trace_session_id, end_user_id, prompt_version_id, prompt_label_id, "
        "name, observation_type, service_name, status, status_message, model, "
        "provider, start_time, end_time, latency_ms, cost, prompt_tokens, "
        "completion_tokens, total_tokens, input, output, tags, attrs_string, "
        "attrs_number, attrs_bool, attributes_extra, span_events, resource_attrs, "
        "metadata, environment, release, is_deleted, _version) VALUES "
    )
    session.query("".join((insert_prefix, ", ".join(rows_sql))))

    def execute_ch(
        sql: str, params: dict[str, object], **_kwargs: object
    ) -> SimpleNamespace:
        return SimpleNamespace(data=_chdb_query_rows(session, sql, params))

    analytics = SimpleNamespace(execute_ch_query=execute_ch)

    # 1. filter_value_reads (legacy + cursor) — exact values & tenant/delete exclusion.
    env_legacy = read_span_system_filter_values(
        analytics,
        project_ids=[TENANT_A_PROJECT],
        metric_name="environment",
        now=BASE_TIME + timedelta(hours=1),
    )
    assert env_legacy.values == ("canary", "default", "prod", "staging")
    assert "tenant-b-secret-env" not in env_legacy.values
    assert "deleted-env" not in env_legacy.values

    rel_legacy = read_span_system_filter_values(
        analytics,
        project_ids=[TENANT_A_PROJECT],
        metric_name="release",
        now=BASE_TIME + timedelta(hours=1),
    )
    assert rel_legacy.values == ("r-2026.12", "v2.1.0", "v2.2.0")
    assert "tenant-b-secret-rel" not in rel_legacy.values
    assert "deleted-rel" not in rel_legacy.values

    def drain_cursor(metric_name: str, *, search: str = "") -> tuple[str, ...]:
        collected: list[str] = []
        seg_end = None
        seg_start = None
        val_after = None
        seen_digests: tuple[str, ...] = ()
        for _ in range(10):
            page = read_span_system_filter_value_cursor_page(
                analytics,
                project_ids=[TENANT_A_PROJECT],
                metric_name=metric_name,
                search=search,
                window_start=BASE_TIME,
                window_end=BASE_TIME + timedelta(seconds=305),
                page_size=50,
                segment_end=seg_end,
                segment_start=seg_start,
                value_after=val_after,
                seen_value_digests=seen_digests,
            )
            collected.extend(page.values)
            if page.browse_status == "exhausted":
                return tuple(sorted(collected))
            seg_end = page.next_segment_end
            seg_start = page.next_segment_start
            val_after = page.next_value_after
            seen_digests = page.seen_value_digests
        raise AssertionError("cursor pagination did not exhaust within 10 pages")

    assert drain_cursor("environment", search="stag") == ("staging",)
    assert drain_cursor("release") == ("r-2026.12", "v2.1.0", "v2.2.0")

    # 2. ClickHouseFilterBuilderV2 span/trace filtering on real CH SQL.
    for target_env, expected_count in (
        ("prod", 80),
        ("staging", 60),
        ("canary", 50),
        ("default", 30),
        ("tenant-b-secret-env", 0),
        ("deleted-env", 0),
    ):
        fb = ClickHouseFilterBuilderV2(query_mode="span")
        where_sql, fb_params = fb.translate(
            [
                {
                    "column_id": "environment",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": target_env,
                    },
                }
            ]
        )
        count_query = " ".join(
            (
                "SELECT count() AS cnt FROM spans FINAL",
                "WHERE project_id = %(pid)s AND is_deleted = 0 AND",
                where_sql,
            )
        )
        rows = _chdb_query_rows(
            session,
            count_query,
            {"pid": TENANT_A_PROJECT, **fb_params},
        )
        assert int(str(rows[0]["cnt"])) == expected_count

    # 3. DashboardQueryBuilderV2 breakdown by environment & release + combined exact replay.
    dashboard_base = {
        "project_ids": [TENANT_A_PROJECT],
        "start_date": (BASE_TIME - timedelta(hours=1)).isoformat(),
        "end_date": (BASE_TIME + timedelta(hours=1)).isoformat(),
        "granularity": "hour",
        "metrics": [
            {
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        ],
    }
    bd_builder = DashboardQueryBuilderV2(
        {
            **dashboard_base,
            "breakdowns": [{"type": "system_metric", "name": "environment"}],
        }
    )
    bd_sql, bd_params = bd_builder._build_metric_query_for_snapshot_mode(
        bd_builder.metrics[0], latest_state=True
    )
    bd_rows = _chdb_query_rows(session, bd_sql, bd_params)
    env_counts = {str(r["breakdown_value"]): int(str(r["value"])) for r in bd_rows}
    assert env_counts == {"prod": 80, "staging": 60, "canary": 50, "default": 30}
    assert "tenant-b-secret-env" not in env_counts
    assert "deleted-env" not in env_counts

    # Combined custom_attribute + environment filter hits exact replay path!
    replay_builder = DashboardQueryBuilderV2(
        {
            **dashboard_base,
            "filters": [
                {
                    "metric_type": "custom_attribute",
                    "metric_name": "customer.tier",
                    "operator": "equal_to",
                    "value": "enterprise",
                    "canonical_filter": {
                        "column_id": "customer.tier",
                        "filter_config": {
                            "col_type": "SPAN_ATTRIBUTE",
                            "filter_type": "text",
                            "filter_op": "equals",
                            "filter_value": "enterprise",
                        },
                    },
                },
                {
                    "metric_type": "system_metric",
                    "metric_name": "environment",
                    "operator": "equal_to",
                    "value": "staging",
                },
            ],
            "breakdowns": [{"type": "system_metric", "name": "release"}],
        }
    )
    replay_sql, replay_params = replay_builder._build_metric_query_for_snapshot_mode(
        replay_builder.metrics[0], latest_state=True
    )
    replay_rows = _chdb_query_rows(session, replay_sql, replay_params)
    assert {str(r["breakdown_value"]): int(str(r["value"])) for r in replay_rows} == {
        "v2.2.0": 60
    }


def test_fresh_interpreter_imports_without_circular_import_error():
    """Importing v2 filters or bulk_selection first must not trigger an import cycle."""
    backend_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["DJANGO_SETTINGS_MODULE"] = "tfc.settings.test"
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{backend_root}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else str(backend_root)
    )

    for target_module in (
        "tracer.services.clickhouse.v2.query_builders.filters",
        "model_hub.services.bulk_selection",
        "tracer.services.clickhouse.query_builders.dashboard",
    ):
        script = (
            "import django; django.setup(); "
            f"import {target_module}; "
            "from tracer.services.clickhouse.v2.query_builders import env_release_sql, filters; "
            "assert filters.ENVIRONMENT_READ_SQL == env_release_sql.ENVIRONMENT_READ_SQL; "
            "assert filters.RELEASE_READ_SQL == env_release_sql.RELEASE_READ_SQL; "
            "assert filters.ENVIRONMENT_FROM_ATTRS_SQL == env_release_sql.ENVIRONMENT_FROM_ATTRS_SQL; "
            "assert filters.RELEASE_FROM_ATTRS_SQL == env_release_sql.RELEASE_FROM_ATTRS_SQL"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(backend_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert proc.returncode == 0, (
            f"Fresh-interpreter import of {target_module} failed "
            f"(exit={proc.returncode}):\n{proc.stderr}"
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("expr", "resource_keys"),
    [
        (
            ENVIRONMENT_READ_SQL,
            (
                "`langfuse.environment`",
                "`deployment.environment.name`",
                "`deployment.environment`",
                "environment",
            ),
        ),
        (
            RELEASE_READ_SQL,
            ("`langfuse.release`", "release", "`service.version`"),
        ),
    ],
)
def test_env_release_read_sql_trims_ascii_whitespace_and_reads_typed_dates_only(
    expr, resource_keys
):
    # Every trimBoth call must pass the full ASCII whitespace character set.
    trim_count = expr.count("trimBoth(")
    assert trim_count > 0
    assert expr.count(r", ' \t\n\r\v\f')") == trim_count

    # Every resource key has typed String + Date/Date32/DateTime/DateTime64(9)
    # arms and never falls back to a blanket toString(resource_attrs.<key>).
    for key in resource_keys:
        assert f"resource_attrs.{key}.:String" in expr
        assert f"resource_attrs.{key}.:Date)" in expr
        assert f"resource_attrs.{key}.:Date32)" in expr
        assert f"resource_attrs.{key}.:DateTime)" in expr
        assert f"resource_attrs.{key}.:`DateTime64(9)`)" in expr
        assert f"toString(resource_attrs.{key})" not in expr

    for forbidden in (":Int64", ":Float64", ":Bool"):
        assert forbidden not in expr

    qualified = DashboardQueryBuilder._qualify_span_expression(expr, "s")
    assert "s.s." not in qualified
    assert r"' \t\n\r\v\f'" in qualified
    for key in resource_keys:
        assert f"s.resource_attrs.{key}.:Date32" in qualified
        assert f"s.resource_attrs.{key}.:`DateTime64(9)`" in qualified


@pytest.mark.unit
def test_chdb_env_release_read_whitespace_and_date_typed_resource_values():
    chdb = pytest.importorskip("chdb")
    session = chdb.session.Session()
    session.query(
        "CREATE TABLE spans_env_release_edge ("
        "id String, "
        "environment LowCardinality(String) DEFAULT 'default', "
        "release LowCardinality(String) DEFAULT '', "
        "attrs_string Map(String, String) DEFAULT map(), "
        "resource_attrs JSON DEFAULT '{}'"
        ") ENGINE = Memory"
    )

    rows = [
        (
            "span-ws",
            "default",
            "",
            {
                "langfuse.environment": "\t\n staging \r\v\f",
                "release": "\f\v\r v2.1.0 \n\t",
            },
            {},
        ),
        (
            "ws-fallthrough",
            "default",
            "",
            {
                "langfuse.environment": " \t\n\r\v\f ",
                "langfuse.release": "\t\r\n",
            },
            {
                "deployment.environment": "\n\t prod \v\f",
                "service.version": "\r\t v3.0.0 \n",
            },
        ),
        (
            "res-date",
            "default",
            "",
            {},
            {
                "deployment.environment": "2025-05-01",
                "service.version": "2025-05-02",
            },
        ),
        (
            "res-datetime",
            "default",
            "",
            {},
            {
                "environment": "2025-05-01 12:30:00",
                "release": "2025-05-02 08:15:00",
            },
        ),
        (
            "res-datetime64",
            "default",
            "",
            {},
            {
                "langfuse.environment": "2025-05-01T12:30:00.123",
                "langfuse.release": "2025-05-02 08:15:00.456",
            },
        ),
        (
            "res-num-bool",
            "default",
            "",
            {},
            {
                "langfuse.environment": 42,
                "deployment.environment": True,
                "release": 3.14,
                "service.version": False,
            },
        ),
        (
            "stored-ws",
            "\n\t staging-stored \t",
            "\t\r v4.2.0 \n",
            {},
            {},
        ),
        (
            "stored-ws-fallback",
            "\t\n default \r",
            "\t\n\f",
            {
                "langfuse.environment": "prod-fallback",
                "release": "v5.0.0",
            },
            {},
        ),
    ]

    for row_id, env_val, rel_val, attrs_str, res_attrs in rows:
        attrs_pairs = ", ".join(
            f"{_ch_literal(k)}, {_ch_literal(v)}" for k, v in attrs_str.items()
        )
        res_literal = _ch_literal(json.dumps(res_attrs))
        session.query(
            f"INSERT INTO spans_env_release_edge VALUES ("
            f"{_ch_literal(row_id)}, {_ch_literal(env_val)}, {_ch_literal(rel_val)}, "
            f"map({attrs_pairs}), {res_literal})"
        )

    out = _chdb_query_rows(
        session,
        f"SELECT id, {ENVIRONMENT_READ_SQL} AS env, {RELEASE_READ_SQL} AS rel "
        "FROM spans_env_release_edge ORDER BY id",
        {},
    )
    by_id = {str(r["id"]): (str(r["env"]), str(r["rel"])) for r in out}

    assert by_id["span-ws"] == ("staging", "v2.1.0")
    assert by_id["ws-fallthrough"] == ("prod", "v3.0.0")
    assert by_id["res-date"] == ("2025-05-01", "2025-05-02")
    assert by_id["res-datetime"] == ("2025-05-01 12:30:00", "2025-05-02 08:15:00")
    assert by_id["res-datetime64"][0].startswith("2025-05-01 12:30:00.123")
    assert by_id["res-datetime64"][1].startswith("2025-05-02 08:15:00.456")
    assert by_id["res-num-bool"] == ("default", "")
    assert by_id["stored-ws"] == ("staging-stored", "v4.2.0")
    assert by_id["stored-ws-fallback"] == ("prod-fallback", "v5.0.0")

    # Insert a row whose JSON subcolumns have actual DateTime dynamic types
    # (not DateTime64(9) or String), proving the :DateTime arm is required.
    session.query(
        "INSERT INTO spans_env_release_edge "
        "SELECT 'res-typed-datetime', 'default', '', map(), "
        "CAST("
        "tuple(toDateTime('2025-05-01 12:30:00', 'UTC'), toDateTime('2025-05-02 08:15:00', 'UTC')) "
        "AS Tuple(`langfuse.environment` DateTime('UTC'), release DateTime('UTC'))"
        ")::JSON"
    )
    typed_dt_rows = _chdb_query_rows(
        session,
        f"SELECT id, dynamicType(resource_attrs.`langfuse.environment`) AS env_type, "
        f"dynamicType(resource_attrs.release) AS rel_type, "
        f"{ENVIRONMENT_READ_SQL} AS env, {RELEASE_READ_SQL} AS rel "
        "FROM spans_env_release_edge WHERE id = 'res-typed-datetime'",
        {},
    )
    assert len(typed_dt_rows) == 1
    assert typed_dt_rows[0]["env_type"] == "DateTime"
    assert typed_dt_rows[0]["rel_type"] == "DateTime"
    assert (str(typed_dt_rows[0]["env"]), str(typed_dt_rows[0]["rel"])) == (
        "2025-05-01 12:30:00",
        "2025-05-02 08:15:00",
    )

    # Verify a typed Date32 resource subcolumn is also readable via :Date32 and
    # that both ENVIRONMENT_READ_SQL and RELEASE_READ_SQL emit :Date32 arms.
    assert "resource_attrs.`langfuse.environment`.:Date32" in ENVIRONMENT_READ_SQL
    assert "resource_attrs.release.:Date32" in RELEASE_READ_SQL
    session.query(
        "CREATE TABLE spans_env_release_date32 ("
        "id String, env_dyn Dynamic, rel_dyn Dynamic"
        ") ENGINE = Memory"
    )
    session.query(
        "INSERT INTO spans_env_release_date32 VALUES ("
        "'res-typed-date32', toDate32('1965-03-15'), toDate32('2025-05-02'))"
    )
    date32_rows = _chdb_query_rows(
        session,
        "SELECT dynamicType(env_dyn) AS env_type, dynamicType(rel_dyn) AS rel_type, "
        "ifNull(toString(env_dyn.Date32), '') AS env_d32, "
        "ifNull(toString(rel_dyn.Date32), '') AS rel_d32, "
        "ifNull(toString(env_dyn.Date), '') AS env_d, "
        "ifNull(toString(env_dyn.String), '') AS env_s "
        "FROM spans_env_release_date32",
        {},
    )
    assert date32_rows == [
        {
            "env_type": "Date32",
            "rel_type": "Date32",
            "env_d32": "1965-03-15",
            "rel_d32": "2025-05-02",
            "env_d": "",
            "env_s": "",
        }
    ]
