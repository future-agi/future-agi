"""Environment and release are first-class span dimensions.

Both are hot ``spans`` columns (schema 028) derived at write time:

* environment: ``langfuse.environment``, then ``deployment.environment.name``,
  then ``deployment.environment`` — span attributes first, then resource
  attributes; ``"default"`` when none is set.
* release: ``langfuse.release``, then ``service.version`` — same order;
  ``""`` when none is set.

They are dashboard dimensions (breakdown + filter) and trace/session list
filters, like ``service_name``.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from integrations.transformers.langfuse_transformer import LangfuseTransformer
from tracer.services.clickhouse.query_builders.dashboard import (
    SYSTEM_METRICS,
    DashboardQueryBuilder,
)
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.v2.adapter import (
    CH_INSERT_COLUMNS,
    adapt,
    row_to_tuple,
)
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
SCHEMA_DIR = (
    Path(__file__).resolve().parents[1] / "services" / "clickhouse" / "v2" / "schema"
)


def _pg_row(span_attributes=None, resource_attributes=None):
    now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    return {
        "project_id": PROJECT_ID,
        "id": "a1b2c3d4e5f60718",
        "trace_id": str(uuid.UUID(int=7)),
        "observation_type": "llm",
        "start_time": now,
        "created_at": now,
        "updated_at": now,
        "span_attributes": span_attributes or {},
        "resource_attributes": resource_attributes or {},
    }


# ─── Django OTLP / Langfuse write path: adapter derivation ──────────────────


class TestAdapterDerivesEnvironmentAndRelease:
    def test_columns_are_part_of_the_insert(self):
        assert "environment" in CH_INSERT_COLUMNS
        assert "release" in CH_INSERT_COLUMNS
        row = adapt(_pg_row())
        values = dict(zip(CH_INSERT_COLUMNS, row_to_tuple(row), strict=True))
        assert values["environment"] == "default"
        assert values["release"] == ""

    @pytest.mark.parametrize(
        ("span_attrs", "resource_attrs", "expected"),
        [
            ({}, {}, "default"),
            ({}, {"deployment.environment": "staging"}, "staging"),
            (
                {},
                {
                    "deployment.environment": "legacy",
                    "deployment.environment.name": "prod",
                },
                "prod",
            ),
            (
                {},
                {
                    "deployment.environment.name": "prod",
                    "langfuse.environment": "lf",
                },
                "lf",
            ),
            (
                {"langfuse.environment": "span-env"},
                {"langfuse.environment": "res-env"},
                "span-env",
            ),
            (
                {"deployment.environment": "span-legacy"},
                {"langfuse.environment": "res-lf"},
                "span-legacy",
            ),
            (
                {"langfuse.environment": ""},
                {"deployment.environment.name": "prod"},
                "prod",
            ),
        ],
    )
    def test_environment_precedence(self, span_attrs, resource_attrs, expected):
        assert adapt(_pg_row(span_attrs, resource_attrs)).environment == expected

    @pytest.mark.parametrize(
        ("span_attrs", "resource_attrs", "expected"),
        [
            ({}, {}, ""),
            ({}, {"service.version": "1.2.3"}, "1.2.3"),
            (
                {},
                {"service.version": "1.2.3", "langfuse.release": "rel-9"},
                "rel-9",
            ),
            ({"service.version": "span-v"}, {"langfuse.release": "res"}, "span-v"),
            ({"langfuse.release": "lf", "service.version": "v"}, {}, "lf"),
        ],
    )
    def test_release_precedence(self, span_attrs, resource_attrs, expected):
        assert adapt(_pg_row(span_attrs, resource_attrs)).release == expected


class TestLangfuseIngestedEnvironmentLandsInColumn:
    def _raw_trace(self, **trace_fields):
        return {
            "id": "lf-trace-1",
            "name": "t",
            "timestamp": "2026-11-18T12:00:00Z",
            **trace_fields,
            "observations": [
                {
                    "id": "lf-obs-1",
                    "traceId": "lf-trace-1",
                    "type": "GENERATION",
                    "name": "gen",
                    "startTime": "2026-11-18T12:00:00Z",
                    "endTime": "2026-11-18T12:00:01Z",
                    "environment": "lf-staging",
                    "model": "gpt-4o",
                }
            ],
        }

    def test_observation_environment_reaches_column(self):
        spans = LangfuseTransformer().transform_observations(
            self._raw_trace(release="lf-rel-1"), str(uuid.UUID(int=7)), PROJECT_ID
        )
        attrs = spans[0]["span_attributes"]
        assert attrs["langfuse.environment"] == "lf-staging"
        assert attrs["langfuse.release"] == "lf-rel-1"
        row = adapt({**_pg_row(), **spans[0], "span_attributes": attrs})
        assert row.environment == "lf-staging"
        assert row.release == "lf-rel-1"

    def test_trace_environment_is_the_observation_fallback(self):
        raw = self._raw_trace(environment="lf-prod")
        del raw["observations"][0]["environment"]
        spans = LangfuseTransformer().transform_observations(
            raw, str(uuid.UUID(int=7)), PROJECT_ID
        )
        attrs = spans[0]["span_attributes"]
        assert attrs["langfuse.environment"] == "lf-prod"
        assert "langfuse.release" not in attrs
        assert adapt({**_pg_row(), "span_attributes": attrs}).environment == "lf-prod"


# ─── ClickHouse schema ───────────────────────────────────────────────────────


def test_schema_migration_adds_hot_columns():
    files = sorted(SCHEMA_DIR.glob("028_*.sql"))
    assert files, "expected a 028_*.sql schema migration"
    sql = files[0].read_text()
    assert re.search(
        r"ADD COLUMN IF NOT EXISTS\s+environment\s+LowCardinality\(String\)\s+"
        r"DEFAULT\s+'default'",
        sql,
    )
    assert re.search(
        r"ADD COLUMN IF NOT EXISTS\s+release\s+LowCardinality\(String\)\s+DEFAULT\s+''",
        sql,
    )


# ─── Dashboard dimension map ─────────────────────────────────────────────────


def _dashboard_config(name, *, value="prod"):
    return {
        "project_ids": [PROJECT_ID],
        "granularity": "day",
        "time_range": {"preset": "7D"},
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
        "breakdowns": [{"type": "system_metric", "name": name}],
        "filters": [
            {
                "metric_type": "system_metric",
                "metric_name": name,
                "operator": "equal_to",
                "value": value,
            }
        ],
    }


@pytest.mark.parametrize("name", ["environment", "release"])
def test_dashboard_dimension_map_has_column(name):
    assert SYSTEM_METRICS[name] == ("spans", name)


@pytest.mark.parametrize(
    "builder_cls", [DashboardQueryBuilder, DashboardQueryBuilderV2]
)
@pytest.mark.parametrize("name", ["environment", "release"])
def test_dashboard_breakdown_and_filter(builder_cls, name):
    sql, params, _ = builder_cls(_dashboard_config(name)).build_all_queries()[0]
    assert re.search(rf"\b{name} AS breakdown_value\b", sql), sql
    filter_params = [key for key, value in params.items() if value == "prod"]
    assert filter_params, params
    assert any(f"{name} = %({key})s" in sql for key in filter_params), sql


def test_dashboard_environment_counts_distinct_like_other_dimensions():
    config = _dashboard_config("environment")
    config["metrics"] = [
        {
            "id": "environment",
            "name": "environment",
            "type": "system_metric",
            "aggregation": "avg",
        }
    ]
    config["breakdowns"] = []
    sql, _, _ = DashboardQueryBuilder(config).build_all_queries()[0]
    assert "uniq" in sql and "environment" in sql


def test_property_registry_lists_environment_and_release():
    from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
        _SYSTEM_PROPERTY_SPECS,
    )

    names = {(spec[0], spec[1]) for spec in _SYSTEM_PROPERTY_SPECS}
    for source in ("traces", "spans"):
        assert (source, "environment") in names
        assert (source, "release") in names


# ─── Trace / session list filter registry ────────────────────────────────────


def _env_filter(column="environment", value="prod"):
    return [
        {
            "column_id": column,
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": value,
            },
        }
    ]


@pytest.mark.parametrize("name", ["environment", "release"])
def test_filter_registry_maps_column(name):
    assert ClickHouseFilterBuilder.SYSTEM_METRIC_MAP[name] == name


@pytest.mark.parametrize("name", ["environment", "release"])
def test_trace_list_filters_on_hot_column(name):
    sql, params = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        page_number=0,
        page_size=10,
        filters=_env_filter(name),
        sort_params=[],
        eval_config_ids=[],
        annotation_label_ids=[],
    ).build()
    keys = [k for k, v in params.items() if v == "prod"]
    assert keys and all(k.startswith("col_") for k in keys), params
    # An exact equality on the hot column itself, not an attribute-map probe.
    assert re.search(rf"(?<![\w.]){name} = %\(col_\d+\)s", sql), sql


@pytest.mark.parametrize("name", ["environment", "release"])
def test_session_list_filters_on_hot_column(name):
    sql, params = SessionListQueryBuilderV2(
        project_id=PROJECT_ID, filters=_env_filter(name), page_size=25
    ).build()
    keys = [k for k, v in params.items() if v == "prod"]
    assert keys and all(k.startswith("col_") for k in keys), params
    # An exact equality on the hot column itself, not an attribute-map probe.
    assert re.search(rf"(?<![\w.]){name} = %\(col_\d+\)s", sql), sql


@pytest.mark.parametrize("name", ["environment", "release"])
def test_filter_values_read_serves_hot_column(name):
    # The Observe environment picker lists its options through this read.
    from tracer.services.clickhouse.filter_value_reads import (
        _SYSTEM_VALUE_SOURCE_COLUMNS,
        SYSTEM_FILTER_VALUE_METRICS,
    )

    assert name in SYSTEM_FILTER_VALUE_METRICS
    assert _SYSTEM_VALUE_SOURCE_COLUMNS[name] == name


@pytest.mark.parametrize("name", ["environment", "release"])
def test_users_list_answers_from_the_users_own_spans(name):
    # The picker also narrows the Users tab: a native span dimension, not an
    # attribute-map probe where every user would read NULL.
    from tracer.services.clickhouse.query_builders.user_list import (
        USER_NATIVE_SPAN_DIMENSIONS,
    )

    assert USER_NATIVE_SPAN_DIMENSIONS[name] == name


# ─── Value rendering parity with the collector (dimensionAttr) ───────────────


class TestDimensionValueRendering:
    """Mirrors fi-collector dimensionAttr: Go strconv.FormatFloat(v, 'f', -1,
    64) for floats, "true"/"false" for bools, maps/slices skipped, cut at 256
    characters."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (2.0, "2"),
            (1e16, "10000000000000000"),
            (1e21, "1000000000000000000000"),
            (1.5, "1.5"),
            (0.1, "0.1"),
            (1e-07, "0.0000001"),
            (-3.0, "-3"),
            (7, "7"),
            (True, "true"),
            (False, "false"),
            ("prod", "prod"),
        ],
    )
    def test_scalar_rendering(self, value, expected):
        from tracer.services.clickhouse.v2.adapter import dimension_value

        assert dimension_value(value) == expected
        row = adapt(_pg_row({}, {"deployment.environment": value}))
        assert row.environment == expected

    def test_integral_float_release(self):
        row = adapt(_pg_row({}, {"service.version": 2.0}))
        assert row.release == "2"

    @pytest.mark.parametrize("value", [{"name": "prod"}, ["prod"], None, ""])
    def test_non_scalar_values_are_skipped(self, value):
        row = adapt(
            _pg_row(
                {"langfuse.environment": value, "langfuse.release": value},
                {"deployment.environment": "fallback", "service.version": "1.0"},
            )
        )
        assert row.environment == "fallback"
        assert row.release == "1.0"

    def test_values_are_capped_at_256_characters(self):
        long_env = "e" * 300
        long_rel = "é" * 300  # multi-byte: cut by characters, not bytes
        row = adapt(
            _pg_row({"langfuse.environment": long_env}, {"service.version": long_rel})
        )
        assert row.environment == "e" * 256
        assert row.release == "é" * 256

    def test_langfuse_transformer_renders_like_the_adapter(self):
        raw = {
            "id": "lf-trace-1",
            "name": "t",
            "timestamp": "2026-11-18T12:00:00Z",
            "environment": "trace-env",
            "release": 3.0,
            "observations": [
                {
                    "id": "lf-obs-1",
                    "traceId": "lf-trace-1",
                    "type": "SPAN",
                    "name": "s",
                    "startTime": "2026-11-18T12:00:00Z",
                    "environment": "x" * 300,
                    "release": {"not": "a dimension"},
                }
            ],
        }
        spans = LangfuseTransformer().transform_observations(
            raw, str(uuid.UUID(int=7)), PROJECT_ID
        )
        attrs = spans[0]["span_attributes"]
        assert attrs["langfuse.environment"] == "x" * 256
        # A map is not a dimension: the trace's release is used, without ".0".
        assert attrs["langfuse.release"] == "3"


# ─── Live Langfuse patches keep an observation's own environment ─────────────


def _saved_span(span_id, *, attributes, parent="root-lf-trace-1"):
    from types import SimpleNamespace

    start = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    return SimpleNamespace(
        id=span_id,
        observation_type="llm",
        parent_span_id=parent,
        name="gen",
        model="gpt-4o",
        input=None,
        output=None,
        metadata={},
        model_parameters={},
        start_time=start,
        end_time=start,
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        cost=0,
        status="OK",
        span_attributes=attributes,
    )


class TestSavedObservationKeepsEnvironmentAndRelease:
    def test_saved_observation_carries_stored_values(self):
        from tracer.utils.langfuse_upsert import _saved_observation

        span = _saved_span(
            "lf-obs-1",
            attributes={
                "langfuse.environment": "obs-env",
                "langfuse.release": "obs-rel",
            },
        )
        saved = _saved_observation(span, "root-lf-trace-1")
        assert saved["environment"] == "obs-env"
        assert saved["release"] == "obs-rel"

    def test_saved_observation_without_values_adds_no_keys(self):
        from tracer.utils.langfuse_upsert import _saved_observation

        saved = _saved_observation(_saved_span("lf-obs-1", attributes=None), "x")
        assert "environment" not in saved
        assert "release" not in saved

    def test_later_patch_does_not_fall_back_to_trace_value(self):
        from types import SimpleNamespace

        from tracer.utils.langfuse_upsert import _merge_live_trace

        root_id = "root-lf-trace-1"
        root = _saved_span(
            root_id,
            attributes={
                "langfuse.environment": "trace-env",
                "langfuse.release": "trace-rel",
            },
            parent=None,
        )
        obs = _saved_span(
            "lf-obs-1",
            attributes={
                "langfuse.environment": "obs-env",
                "langfuse.release": "obs-rel",
            },
        )
        trace = SimpleNamespace(name="t", input=None, output=None, metadata={}, tags=[])
        patch = {
            "id": "lf-trace-1",
            "observations": [{"id": "lf-obs-1", "output": "later"}],
        }
        merged = _merge_live_trace(
            patch, trace, {root_id: root, "lf-obs-1": obs}, root_id
        )
        assert merged["environment"] == "trace-env"
        spans = LangfuseTransformer().transform_observations(
            merged, str(uuid.UUID(int=7)), PROJECT_ID
        )
        attrs = spans[0]["span_attributes"]
        assert attrs["langfuse.environment"] == "obs-env"
        assert attrs["langfuse.release"] == "obs-rel"

    def test_trace_level_change_reaches_an_observation_that_inherited_it(self):
        from types import SimpleNamespace

        from tracer.utils.langfuse_upsert import _merge_live_trace

        root_id = "root-lf-trace-1"
        root = _saved_span(
            root_id,
            attributes={
                "langfuse.environment": "staging",
                "langfuse.release": "r1",
            },
            parent=None,
        )
        # The observation carries the value it inherited from the trace.
        obs = _saved_span(
            "lf-obs-1",
            attributes={
                "langfuse.environment": "staging",
                "langfuse.release": "r1",
            },
        )
        trace = SimpleNamespace(name="t", input=None, output=None, metadata={}, tags=[])
        patch = {
            "id": "lf-trace-1",
            "environment": "production",
            "release": "r2",
            "observations": [{"id": "lf-obs-1", "output": "later"}],
        }
        merged = _merge_live_trace(
            patch, trace, {root_id: root, "lf-obs-1": obs}, root_id
        )
        spans = LangfuseTransformer().transform_observations(
            merged, str(uuid.UUID(int=7)), PROJECT_ID
        )
        attrs = spans[0]["span_attributes"]
        assert attrs["langfuse.environment"] == "production"
        assert attrs["langfuse.release"] == "r2"

    def test_trace_only_patch_reaches_saved_observations_that_inherited_it(self):
        from types import SimpleNamespace

        from tracer.utils.langfuse_upsert import _merge_live_trace

        root_id = "root-lf-trace-1"
        root = _saved_span(
            root_id,
            attributes={
                "langfuse.environment": "staging",
                "langfuse.release": "r1",
            },
            parent=None,
        )
        inherited = _saved_span(
            "lf-obs-1",
            attributes={
                "langfuse.environment": "staging",
                "langfuse.release": "r1",
            },
        )
        own = _saved_span(
            "lf-obs-2",
            attributes={
                "langfuse.environment": "obs-env",
                "langfuse.release": "obs-rel",
            },
        )
        trace = SimpleNamespace(name="t", input=None, output=None, metadata={}, tags=[])
        # No observations in the patch: only the trace-level value changes.
        patch = {"id": "lf-trace-1", "environment": "production", "release": "r2"}
        merged = _merge_live_trace(
            patch,
            trace,
            {root_id: root, "lf-obs-1": inherited, "lf-obs-2": own},
            root_id,
        )
        spans = LangfuseTransformer().transform_observations(
            merged, str(uuid.UUID(int=7)), PROJECT_ID
        )
        by_id = {span["id"]: span["span_attributes"] for span in spans}
        assert by_id["lf-obs-1"]["langfuse.environment"] == "production"
        assert by_id["lf-obs-1"]["langfuse.release"] == "r2"
        # An observation's own value is not rewritten (and need not be).
        assert by_id.get("lf-obs-2", {}).get("langfuse.environment", "obs-env") == (
            "obs-env"
        )
        assert root_id not in by_id

    def test_observation_value_is_not_taken_as_inherited_without_root_value(self):
        from types import SimpleNamespace

        from tracer.utils.langfuse_upsert import _merge_live_trace

        root_id = "root-lf-trace-1"
        # The root carries no environment / release of its own.
        root = _saved_span(root_id, attributes={}, parent=None)
        obs = _saved_span(
            "lf-obs-1",
            attributes={
                "langfuse.environment": "obs-env",
                "langfuse.release": "obs-rel",
            },
        )
        trace = SimpleNamespace(name="t", input=None, output=None, metadata={}, tags=[])
        patch = {
            "id": "lf-trace-1",
            "environment": "production",
            "release": "r2",
            "observations": [{"id": "lf-obs-1", "output": "later"}],
        }
        merged = _merge_live_trace(
            patch, trace, {root_id: root, "lf-obs-1": obs}, root_id
        )
        spans = LangfuseTransformer().transform_observations(
            merged, str(uuid.UUID(int=7)), PROJECT_ID
        )
        attrs = spans[0]["span_attributes"]
        assert attrs["langfuse.environment"] == "obs-env"
        assert attrs["langfuse.release"] == "obs-rel"

    def test_an_observation_release_is_not_spread_to_the_trace(self):
        from types import SimpleNamespace

        from tracer.utils.langfuse_upsert import _merge_live_trace

        root_id = "root-lf-trace-1"
        # The trace has an environment but no release; A has its own release.
        root = _saved_span(
            root_id, attributes={"langfuse.environment": "production"}, parent=None
        )
        own_release = _saved_span(
            "lf-obs-a",
            attributes={
                "langfuse.environment": "production",
                "langfuse.release": "v1",
            },
        )
        inherited = _saved_span(
            "lf-obs-b", attributes={"langfuse.environment": "production"}
        )
        trace = SimpleNamespace(name="t", input=None, output=None, metadata={}, tags=[])
        patch = {"id": "lf-trace-1", "environment": "staging"}
        merged = _merge_live_trace(
            patch,
            trace,
            {root_id: root, "lf-obs-a": own_release, "lf-obs-b": inherited},
            root_id,
        )
        assert "release" not in merged
        spans = LangfuseTransformer().transform_observations(
            merged, str(uuid.UUID(int=7)), PROJECT_ID
        )
        by_id = {span["id"]: span["span_attributes"] for span in spans}
        assert by_id["lf-obs-b"]["langfuse.environment"] == "staging"
        assert "langfuse.release" not in by_id["lf-obs-b"]
        assert by_id["lf-obs-a"]["langfuse.release"] == "v1"

    def test_a_non_string_trace_value_is_recognised_as_inherited(self):
        from types import SimpleNamespace

        from tracer.utils.langfuse_upsert import _merge_live_trace

        root_id = "root-lf-trace-1"
        # The root keeps the raw value; observations store the rendered one.
        root = _saved_span(root_id, attributes={"langfuse.release": 2}, parent=None)
        obs = _saved_span("lf-obs-1", attributes={"langfuse.release": "2"})
        trace = SimpleNamespace(name="t", input=None, output=None, metadata={}, tags=[])
        merged = _merge_live_trace(
            {"id": "lf-trace-1", "release": 3},
            trace,
            {root_id: root, "lf-obs-1": obs},
            root_id,
        )
        spans = LangfuseTransformer().transform_observations(
            merged, str(uuid.UUID(int=7)), PROJECT_ID
        )
        assert spans[0]["span_attributes"]["langfuse.release"] == "3"

    def test_a_null_trace_value_does_not_rewrite_inherited_observations(self):
        from types import SimpleNamespace

        from tracer.utils.langfuse_upsert import _merge_live_trace

        root_id = "root-lf-trace-1"
        root = _saved_span(
            root_id, attributes={"langfuse.environment": "prod"}, parent=None
        )
        obs = _saved_span("lf-obs-1", attributes={"langfuse.environment": "prod"})
        trace = SimpleNamespace(name="t", input=None, output=None, metadata={}, tags=[])
        merged = _merge_live_trace(
            {"id": "lf-trace-1", "environment": None},
            trace,
            {root_id: root, "lf-obs-1": obs},
            root_id,
        )
        assert merged["observations"] == []
