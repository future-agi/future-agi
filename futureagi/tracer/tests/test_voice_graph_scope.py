"""The Voice chart counts the Voice list's population.

A voice call is a trace whose canonical root span is a ``conversation`` span
(``VoiceCallListQueryBuilder._bounded_delegate`` adds that private root leaf to
every voice-list read). Dev QA on 2026-09-25 found the chart and the list
disagreeing on one simulator project and one seven-day window: the Voice list
returned 82 calls while the chart, ``get_graph_methods`` with no voice scope,
summed 83. The 83rd trace had an ``unknown`` root span.

The fixture below reproduces both shapes a trace-level graph can get wrong:

* ``catalog-probe``: a trace whose root is not a conversation (the dev case);
* ``child-conversation``: a conversation span that is a *child*, which an
  any-span ``observation_type`` predicate would admit although the list does
  not.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rest_framework import status

from tracer.services.trajectdb.query_builders.voice_call_list import (
    VOICE_CALL_ROOT_FILTER,
)

PROJECT_ID = "00000000-0000-4000-8000-00000000f0ce"
ROOT_GUARD = "(parent_span_id IS NULL OR parent_span_id = '')"


def _public_observation_type_leaf(col_type):
    return {
        "column_id": "observation_type",
        "filter_config": {
            "col_type": col_type,
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "conversation",
        },
    }


# --------------------------------------------------------------------------
# Real ClickHouse: the dev reproduction.
# --------------------------------------------------------------------------

_SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type LowCardinality(String),
    service_name LowCardinality(String) DEFAULT '',
    start_time DateTime64(6, 'UTC'),
    trace_id String,
    id String,
    parent_span_id String DEFAULT '',
    name String DEFAULT '',
    status LowCardinality(String) DEFAULT 'OK',
    cost Float64 DEFAULT 0,
    total_tokens Int32 DEFAULT 0,
    prompt_tokens Int32 DEFAULT 0,
    completion_tokens Int32 DEFAULT 0,
    latency_ms Int32 DEFAULT 10,
    attrs_string Map(LowCardinality(String), String) DEFAULT map(),
    resource_attrs JSON(max_dynamic_paths=512),
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
) ENGINE = ReplacingMergeTree(_version, is_deleted)
PARTITION BY toDate(start_time)
ORDER BY (project_id, observation_type, service_name,
          toStartOfHour(start_time), trace_id, id)
"""

# (trace_id, span id, parent span id, observation_type)
_FIXTURE_SPANS = (
    ("voice-call", "voice-root", "", "conversation"),
    ("catalog-probe", "probe-root", "", "unknown"),
    ("child-conversation", "llm-root", "", "llm"),
    ("child-conversation", "conversation-child", "llm-root", "conversation"),
)
VOICE_TRACES = {"voice-call"}
ALL_TRACES = {trace_id for trace_id, *_ in _FIXTURE_SPANS}


class _LiveAnalytics:
    """Run the product's statements on the test-owned ClickHouse database."""

    supports_per_query_read_settings = True

    def __init__(self, client):
        self._client = client

    def execute_ch_query(self, query, params, *, timeout_ms=None, settings=None):
        del timeout_ms, settings
        bound = {
            key: tuple(value) if isinstance(value, list) else value
            for key, value in (params or {}).items()
        }
        rows, columns = self._client.execute(query, bound, with_column_types=True)
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows],
            columns=names,
        )


def _post_graph(auth_client, project_id, window_start, window_end, **scope):
    return auth_client.post(
        "/tracer/trace/get_graph_methods/",
        {
            "project_id": str(project_id),
            "interval": "day",
            "property": "average",
            "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
            "filters": [
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            window_start.isoformat(),
                            window_end.isoformat(),
                        ],
                    },
                }
            ],
            **scope,
        },
        format="json",
    )


def _traffic_sum(response):
    body = response.json()
    result = body.get("result", body)
    return sum(point["primary_traffic"] for point in result["data"])


# --------------------------------------------------------------------------
# Cached and background reads: the population must survive the exact
# identity. The chart's refresh (``?refresh=true``), a read too costly for the
# interactive wall and a degraded interactive read all hand the graph to the
# exact-aggregation worker through ``normalize_exact_observe_identity``, and
# the cache serves what that worker published to every later page load.
# --------------------------------------------------------------------------


def _voice_identity(window_start, window_end, voice_leaf=VOICE_CALL_ROOT_FILTER):
    return {
        "project_id": PROJECT_ID,
        "filters": [
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        window_start.isoformat(),
                        window_end.isoformat(),
                    ],
                },
            },
            voice_leaf,
        ],
        "interval": "day",
        "metric_id": "latency",
        "observe_type": "trace",
    }


@pytest.mark.unit
@pytest.mark.django_db
def test_public_graph_request_cannot_carry_the_private_root_marker(
    auth_client, observe_project
):
    # Keeping the marker in the exact identity is safe only while no request
    # can put it there.
    response = auth_client.post(
        "/tracer/trace/get_graph_methods/",
        {
            "project_id": str(observe_project.id),
            "interval": "day",
            "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
            "filters": [VOICE_CALL_ROOT_FILTER],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "_eval_task_trace_root" in response.content.decode()


