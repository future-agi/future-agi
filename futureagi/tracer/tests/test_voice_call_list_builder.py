"""Unit tests for VoiceCallListQueryBuilder (query-string building, no DB).

Covers the multi-phase voice-call list query strategy:
  build() (root conversation spans, project scope, ORDER BY, pagination),
  build_count_query, build_id_query, build_content_query, build_eval_query,
  build_annotation_query, build_child_spans_query, empty-input guards,
  the simulation-filter no-op, and filters embedded via the filter builder.

The builder builds SQL STRINGS only — nothing here touches ClickHouse.
"""

import re
from datetime import datetime, timedelta

import pytest

from tracer.services.trajectdb.query_builders.base import datetime_to_ns
from tracer.services.trajectdb.query_builders.voice_call_list import (
    VoiceCallListQueryBuilder,
)
from tracer.tests.test_trace_root_physical_replay import complete_root_row

PROJECT_ID = "proj-123"


def _voice_root_row(row: dict) -> dict:
    return complete_root_row(
        {"_root_observation_type": "conversation", **row}, project_id=PROJECT_ID
    )


def _squash(sql: str) -> str:
    """Collapse whitespace so multi-line SQL substrings match reliably."""
    return re.sub(r"\s+", " ", sql).strip()


def _voice_multi_filters(end: datetime) -> list[dict]:
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [end - timedelta(days=365), end],
            },
        },
        {
            "column_id": "call.total_turns",
            "filter_config": {
                "filter_type": "number",
                "filter_op": "equals",
                "filter_value": 2,
                "col_type": "SPAN_ATTRIBUTE",
            },
        },
        {
            "column_id": "conversation.transcript.16.message.role",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["assistant"],
                "col_type": "SPAN_ATTRIBUTE",
            },
        },
    ]


# ---------------------------------------------------------------------------
# build() — Phase 1 paginated root conversation spans
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_build_selects_from_spans_table():
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID)
    sql, _ = qb.build()
    assert "FROM spans" in _squash(sql)


@pytest.mark.unit
def test_build_pagination_computes_offset_from_page():
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID, page_number=3, page_size=25)
    _, params = qb.build()
    assert params["offset"] == 75  # page_number * page_size
    assert params["limit"] == 25


@pytest.mark.unit
def test_build_no_filters_omits_filter_fragment():
    """With no frontend filters there must be no dangling `AND` fragment."""
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID, filters=[])
    sql, _ = qb.build()
    s = _squash(sql)
    assert "AND  ORDER BY" not in s
    assert "AND ORDER BY" not in s


# ---------------------------------------------------------------------------
# Simulation filter — SQL is a no-op (filtering happens in Python)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_is_simulator_call_vapi_non_match():
    raw_log = {"customer": {"number": "+10000000000"}}
    assert VoiceCallListQueryBuilder.is_simulator_call(raw_log, "vapi") is False


@pytest.mark.unit
def test_is_simulator_call_missing_raw_log():
    assert VoiceCallListQueryBuilder.is_simulator_call({}, "vapi") is False


@pytest.mark.unit
@pytest.mark.parametrize("customer", ["+18568806998", ["+18568806998"], 7])
def test_is_simulator_call_non_object_customer_is_not_a_simulator(customer):
    # SQL's JSONExtractString(raw_log, 'customer', 'number') reads '' for these
    # and keeps the row, so the Python check sees them and must not raise.
    raw_log = {"customer": customer}
    assert VoiceCallListQueryBuilder.is_simulator_call(raw_log, "vapi") is False


# ---------------------------------------------------------------------------
# build_count_query — Phase-1 total
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_count_query_respects_project_scope():
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID)
    qb.build()
    _, params = qb.build_count_query()
    assert params["project_id"] == PROJECT_ID


# ---------------------------------------------------------------------------
# build_id_query — same predicate/window, no pagination/order limit params
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# build_content_query — heavy attribute columns for a page of span ids
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# build_eval_query — Phase 2 eval scores (NOT rewritten by v2)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_eval_query_empty_trace_ids_returns_empty():
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID, eval_config_ids=["c1"])
    sql, params = qb.build_eval_query([])
    assert sql == ""
    assert params == {}


@pytest.mark.unit
def test_eval_query_no_eval_configs_returns_empty():
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID, eval_config_ids=[])
    sql, params = qb.build_eval_query(["t1"])
    assert sql == ""
    assert params == {}


# ---------------------------------------------------------------------------
# build_annotation_query — Phase 3
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_annotation_query_empty_trace_ids_returns_empty():
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID)
    sql, params = qb.build_annotation_query([], annotation_label_ids=["l1"])
    assert sql == ""
    assert params == {}


@pytest.mark.unit
def test_annotation_query_no_label_ids_returns_empty():
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID)
    sql, params = qb.build_annotation_query(["t1"], annotation_label_ids=[])
    assert sql == ""
    assert params == {}


@pytest.mark.unit
def test_annotation_query_none_label_ids_returns_empty():
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID)
    sql, params = qb.build_annotation_query(["t1"], annotation_label_ids=None)
    assert sql == ""
    assert params == {}


# ---------------------------------------------------------------------------
# build_child_spans_query — Phase 4
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Filters embedded via ClickHouseFilterBuilder
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_count_query_embeds_same_filter():
    filters = [
        {
            "column_id": "status",
            "filter_config": {
                "filter_type": "string",
                "filter_op": "equals",
                "filter_value": "error",
                "col_type": "ATTRIBUTE",
            },
        }
    ]
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID, filters=filters)
    qb.build()
    _, params = qb.build_count_query()
    assert any(v == "error" for v in params.values())


@pytest.mark.unit
def test_time_range_filter_narrows_window_params():
    filters = [
        {
            "column_id": "start_time",
            "filter_config": {
                "filter_op": "between",
                "filter_value": [
                    "2026-01-01T00:00:00Z",
                    "2026-01-31T00:00:00Z",
                ],
            },
        }
    ]
    qb = VoiceCallListQueryBuilder(project_id=PROJECT_ID, filters=filters)
    _, params = qb.build()
    assert params["window_start_ns"] == datetime_to_ns(datetime(2026, 1, 1))
    assert params["window_end_ns"] == datetime_to_ns(datetime(2026, 1, 31))


