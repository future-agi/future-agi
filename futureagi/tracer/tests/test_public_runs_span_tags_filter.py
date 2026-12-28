"""Unit tests for span-level tags filtering on the public runs API."""

from __future__ import annotations

import pytest

from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.services.public_query.fields import RUNS, SPAN_OWN_TAGS_COLUMN, TRACES
from tracer.services.public_query.translator import compile_public_filter

pytestmark = pytest.mark.unit

PROJECT_ID = "00000000-0000-4000-8000-000000000001"


def test_public_runs_tags_compiles_to_span_tags_while_traces_keeps_native_tags():
    run_filters = compile_public_filter(RUNS, 'contains(tags, "vip")')
    trace_filters = compile_public_filter(TRACES, 'contains(tags, "vip")')

    assert run_filters[0]["column_id"] == SPAN_OWN_TAGS_COLUMN
    assert trace_filters[0]["column_id"] == "tags"


def test_public_runs_builder_filters_span_own_tags_not_trace_tags(monkeypatch):
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_builders.filters.saved_tags_joinable",
        lambda: False,
    )
    run_filters = compile_public_filter(RUNS, 'contains(tags, "vip")')
    runs_builder = PublicObserveQueryBuilder(project_id=PROJECT_ID, filters=run_filters)
    runs_where = runs_builder._filter_sql(trace_mode=False)

    assert "JSONExtractArrayRaw(tags)" in runs_where
    assert "latest_native_trace_tags" not in runs_where
    assert "saved_tags" not in runs_where
    assert any(v == ("vip",) for v in runs_builder.params.values())

    trace_filters = compile_public_filter(TRACES, 'contains(tags, "vip")')
    traces_builder = PublicObserveQueryBuilder(
        project_id=PROJECT_ID, filters=trace_filters
    )
    traces_where = traces_builder._filter_sql(trace_mode=True)
    assert "latest_native_trace_tags" in traces_where


def test_public_runs_tags_honors_saved_tags_span_override_when_enabled(monkeypatch):
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_builders.filters.saved_tags_joinable",
        lambda: True,
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.query_builders.filters._saved_tags_enabled",
        lambda: True,
    )
    run_filters = compile_public_filter(RUNS, 'contains(tags, "vip")')
    runs_builder = PublicObserveQueryBuilder(project_id=PROJECT_ID, filters=run_filters)
    runs_where = runs_builder._filter_sql(trace_mode=False)

    assert "saved_tags" in runs_where
    assert "entity_type = 'span'" in runs_where
    assert "NOT IN (SELECT entity_id FROM" in runs_where
    assert "JSONExtractString(latest_json_item_0, 'name')" in runs_where
    assert "JSONExtractArrayRaw(latest_tags)" in runs_where
    assert "JSONExtractArrayRaw(tags)" in runs_where


@pytest.mark.parametrize(
    "builder_cls",
    [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2],
)
@pytest.mark.parametrize("bad_op", ["not_contains", "equals", "in", "is_null"])
def test_span_tags_rejects_non_contains_operators(builder_cls, bad_op):
    fb = builder_cls(
        query_mode=builder_cls.QUERY_MODE_SPAN,
        project_id=PROJECT_ID,
    )
    leaf = {
        "column_id": SPAN_OWN_TAGS_COLUMN,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "array",
            "filter_op": bad_op,
            "filter_value": ["vip"],
        },
    }
    with pytest.raises(ValueError, match="span tags supports only"):
        fb.translate([leaf])
