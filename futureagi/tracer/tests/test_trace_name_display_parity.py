"""Tests that Instant Eval trace counts/selections follow the trace list
display-name rule for ``trace_name`` filters while Voice list/graph surfaces
continue filtering on the stored ``trace_name`` column."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tracer.services import instant_eval_rows as rows_service
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.clickhouse.query_builders.voice_call_list import (
    VoiceCallListQueryBuilder,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
    VoiceCallListQueryBuilderV2,
)

PROJECT_ID = "00000000-0000-4000-8000-000000000042"
DISPLAY_EXPR = "coalesce(nullIf(trace_name, ''), name, '')"


def _time_filter() -> dict:
    start = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)
    end = start + timedelta(days=1)
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                start.isoformat().replace("+00:00", "Z"),
                end.isoformat().replace("+00:00", "Z"),
            ],
        },
    }


def _trace_name_filter(op: str = "equals", value: object = "Checkout") -> dict:
    cfg: dict[str, object] = {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": op,
    }
    if op not in ("is_null", "is_not_null"):
        cfg["filter_value"] = value
    return {"column_id": "trace_name", "filter_config": cfg}


@pytest.mark.parametrize(
    "builder_cls", [TraceListQueryBuilder, TraceListQueryBuilderV2]
)
@pytest.mark.parametrize(
    ("op", "value"),
    [
        ("equals", "Checkout"),
        ("not_equals", "Checkout"),
        ("contains", "Check"),
        ("in", ["Checkout", "Orders"]),
        ("is_null", None),
        ("is_not_null", None),
    ],
)
def test_trace_count_and_id_queries_use_display_trace_name_on_root_spans(
    builder_cls, op, value
):
    filters = [_time_filter(), _trace_name_filter(op, value)]
    builder = builder_cls(project_id=PROJECT_ID, filters=filters)
    count_sql, _ = builder.build_count_query()
    id_sql, _ = builder.build_id_query()

    for sql in (count_sql, id_sql):
        assert DISPLAY_EXPR in sql
        # Must restrict display trace_name matching to root spans so child span
        # names cannot cause false positives.
        assert "parent_span_id IS NULL OR parent_span_id = ''" in sql


def test_instant_eval_count_and_pick_rows_pass_display_trace_name_sql(monkeypatch):
    captured: list[str] = []

    def fake_ch(sql: str, params: dict) -> list[dict]:
        captured.append(sql)
        if "AS total" in sql:
            return [{"total": 1}]
        return [{"rid": "trace-a", "h": 123}]

    monkeypatch.setattr(rows_service, "_ch", fake_ch)

    filters = [_time_filter(), _trace_name_filter("equals", "Checkout")]
    pop = rows_service.count_population(PROJECT_ID, "traces", filters)
    picked = rows_service.pick_rows(PROJECT_ID, "traces", filters, n=5, after=None)

    assert pop.count == 1
    assert picked == [("trace-a", 123)]
    assert len(captured) == 2
    for sql in captured:
        assert DISPLAY_EXPR in sql
        assert "parent_span_id IS NULL OR parent_span_id = ''" in sql


def test_filter_builder_defaults_to_stored_trace_name_and_respects_opt_in():
    filters = [_trace_name_filter("equals", "Checkout")]

    default_fb = ClickHouseFilterBuilder(project_id=PROJECT_ID)
    default_sql, _ = default_fb.translate(filters)
    assert DISPLAY_EXPR not in default_sql
    assert "lowerUTF8(toString(trace_name)) =" in default_sql

    display_fb = ClickHouseFilterBuilder(
        project_id=PROJECT_ID,
        use_display_trace_name=True,
    )
    display_sql, _ = display_fb.translate(filters)
    assert DISPLAY_EXPR in display_sql
    assert "parent_span_id IS NULL OR parent_span_id = ''" in display_sql


@pytest.mark.parametrize(
    "voice_cls", [VoiceCallListQueryBuilder, VoiceCallListQueryBuilderV2]
)
def test_voice_list_delegate_and_count_id_queries_keep_stored_trace_name(voice_cls):
    filters = [_time_filter(), _trace_name_filter("equals", "Checkout")]
    voice_builder = voice_cls(project_id=PROJECT_ID, filters=filters)

    delegate = voice_builder._bounded_delegate()
    assert delegate._use_display_trace_name is False
    delegate_count_sql, _ = delegate.build_count_query()
    delegate_id_sql, _ = delegate.build_id_query()
    voice_count_sql, _ = voice_builder.build_count_query()
    voice_id_sql, _ = voice_builder.build_id_query()

    for sql in (delegate_count_sql, delegate_id_sql, voice_count_sql, voice_id_sql):
        assert DISPLAY_EXPR not in sql
