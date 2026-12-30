"""Unit proof of the logical-content SQL wiring (RD-6, RD-7, RD-11, RD-13).

Each case pins the read state, so nothing here probes ClickHouse:

- NOT_READY compiles exactly the dev SQL (frozen literals, not SQL produced
  by the code under test);
- READY substitutes the logical text and lengths, and refuses what has no
  exact logical SQL (session message filters, content sorts, promoted
  attribute values) instead of comparing previews;
- KILLED refuses content but still reads lengths from the envelope;
- the promoted-attribute readers restore and hide only the exact sentinels;
- a project scope with no compacted row keeps the dev SQL in every state.

The scope probe is pinned too (``pinned_compacted_scope``): compacted unless
a case pins it otherwise or drives the probe itself.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest


pytestmark = pytest.mark.unit


PROJECT_ID = "11111111-1111-4111-8111-111111111111"


def _filter(column, op, value, *, kind="text"):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "NORMAL",
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }


# --------------------------------------------------------------------------- #
# NOT_READY: the dev SQL, byte for byte
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# READY: logical text and lengths
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Failure mapping
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# RD-13: promoted attributes
# --------------------------------------------------------------------------- #


JSON_FILTER_REFUSAL = "logical_attribute_unsupported:json_attribute_filter"


def _promoted_json_filter(kind="array", value=None):
    return {
        "column_id": "input.value",
        "property_id": "custom_attribute:input.value",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": kind,
            "filter_op": "contains",
            "filter_value": ["a"] if value is None else value,
        },
    }


# --------------------------------------------------------------------------- #
# RD-11 / RD-13: Insights evidence and the voice call list
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Each refusal site refuses a promoted key or sentinel only while readable,
# before any statement runs, and the API answers it with the typed 503.
# --------------------------------------------------------------------------- #
def _refusal_sites():
    from unittest.mock import MagicMock

    from tracer.services.trajectdb.attribute_reads import AttributeReadSelector
    from tracer.services.trajectdb.exact_attribute_detail import (
        read_exact_attribute_detail,
    )
    from tracer.services.trajectdb.query_builders.trace_list import (
        TraceListQueryBuilderV2,
    )
    from tracer.services.eval_tasks.sampling.query import SamplingQuery
    from tracer.services.users_list_manager import _users_attr_enrichment_query

    executor = MagicMock()
    return executor, {
        "attribute_values": lambda key: AttributeReadSelector(executor).read_values(
            [PROJECT_ID], key
        ),
        "attribute_value_cursor": lambda key: AttributeReadSelector(
            executor
        ).read_value_cursor_page(
            [PROJECT_ID],
            key,
            page_size=10,
            window_start=datetime(2026, 11, 1, tzinfo=UTC),
            window_end=datetime(2026, 11, 2, tzinfo=UTC),
        ),
        "exact_attribute_detail": lambda key: read_exact_attribute_detail(
            project_id=PROJECT_ID, attribute_key=key, executor=executor
        ),
        "trace_attribute_columns": lambda key: TraceListQueryBuilderV2(
            project_id=PROJECT_ID
        ).build_span_attributes_query(["t1"], [key]),
        "users_attribute_columns": lambda key: _users_attr_enrichment_query(
            project_id=PROJECT_ID, attribute_keys=[key]
        ),
        "eval_task_sampling": lambda key: _sampling_query(SamplingQuery).attribute(
            {"key": key, "source": "span"}
        ),
    }


def _sampling_query(cls):
    query = cls.__new__(cls)
    query.task = SimpleNamespace(project_id=PROJECT_ID)
    # Legacy attribute semantics; __init__ is skipped, so set it here.
    query._span_attrs = None
    return query


# --------------------------------------------------------------------------- #
# Scope gate: a project without compacted rows keeps the dev SQL
# --------------------------------------------------------------------------- #


_DEV_GRAPH_MESSAGES = (
    "argMin(rs.input, rs.start_time) AS first_message",
    "argMax(rs.input, rs.start_time) AS last_message",
)


def _message_filter(op="contains", value="needle"):
    return {
        "column_id": "first_message",
        "filter_config": {
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


_FIRST_MESSAGE_SORT = ({"column_id": "first_message", "direction": "asc"},)


# --------------------------------------------------------------------------- #
# Insights evidence: the stored attributes of a compacted span are charged
# --------------------------------------------------------------------------- #


def test_evidence_cost_of_compacted_span_keeps_its_stored_attributes():
    """The identity query adds the promoted value back to ``extra_bytes``;
    ``_cost_parts`` takes it out again and charges what is stored."""
    from ee.agenthub.insights.evidence import _cost_parts

    stored, value = 900, 5000
    overhead = len('"input.value":"",')
    compacted = {
        "input_chars": value,
        "input_value_chars": value,
        "output_chars": 10,
        "extra_bytes": stored + value + overhead,
    }
    _fixed, columns, _status, sizes = _cost_parts(compacted)
    assert columns[0] == value
    assert stored in columns
    assert sizes["attributes"] >= stored
    # Before the fix the stored row length alone was sent: nothing charged.
    _fixed, before, _status, before_sizes = _cost_parts(
        {**compacted, "extra_bytes": stored}
    )
    assert 0 in before and stored not in before


# --------------------------------------------------------------------------- #
# v1 compiler: no logical rewrite, so content comparisons refuse
# --------------------------------------------------------------------------- #
_V1_CONTENT_FILTERS = (
    ("input", "contains", "abc", "text"),
    ("output", "not_contains", "abc", "text"),
    ("input", "equals", "abc", "text"),
    ("input_length", "greater_than", 5, "number"),
    ("output_length", "less_than", 5, "number"),
)


def _system_filter(column, op, value):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


# --------------------------------------------------------------------------- #
# Raw attributes text: no logical rewrite in either compiler
# --------------------------------------------------------------------------- #
_RAW_ATTRIBUTE_CODE = "logical_attribute_unsupported:raw_attributes_filter"
_RAW_ATTRIBUTE_FILTERS = (
    ("attributes_extra", "contains", "abc"),
    ("span_attributes_raw", "contains", "abc"),
    ("span_attributes_raw", "not_contains", "abc"),
    ("attributes_extra", "equals", "{}"),
)


# --------------------------------------------------------------------------- #
# Monitors: the CH25 builder compiles with the v2 compiler
# --------------------------------------------------------------------------- #
_MONITOR_START = datetime(2026, 8, 1, tzinfo=UTC)
_MONITOR_END = datetime(2026, 8, 2, tzinfo=UTC)


def _v2_monitor(*filters):
    from tracer.services.trajectdb.query_builders.monitor_metrics import (
        MonitorMetricsQueryBuilderV2,
    )

    return MonitorMetricsQueryBuilderV2(
        project_id=PROJECT_ID, filters={"span_attributes_filters": list(filters)}
    )


def _monitor_statements(builder):
    return (
        builder.build_metric_value_query(
            "count_of_errors", _MONITOR_START, _MONITOR_END
        ),
        builder.build_historical_stats_query(
            "count_of_errors", _MONITOR_START, _MONITOR_END
        ),
        builder.build_time_series_query(
            "count_of_errors", _MONITOR_START, _MONITOR_END, 3600
        ),
    )


