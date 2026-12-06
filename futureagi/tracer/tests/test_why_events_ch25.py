"""The prompt and model ramp statements run on a real ClickHouse: each keeps
only the project's LLM spans in the window, and the unlinked span keeps the
template version it sent."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.v2.query_builders import why_events

pytestmark = pytest.mark.integration

PROJECT = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
OTHER = uuid.UUID("00000000-0000-4000-8000-0000000000a2")
H0 = datetime(2026, 11, 30, 10)
VERSION = uuid.UUID("00000000-0000-4000-8000-0000000000b1")

# The columns these statements read, and the production hourly projection.
SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type String,
    start_time DateTime64(6, 'UTC'),
    id String,
    prompt_version_id Nullable(UUID),
    attrs_string Map(LowCardinality(String), String) DEFAULT map(),
    status String DEFAULT 'OK',
    model String DEFAULT '',
    provider String DEFAULT '',
    cost Float64 DEFAULT 0,
    total_tokens Int32 DEFAULT 0,
    prompt_tokens Int32 DEFAULT 0,
    completion_tokens Int32 DEFAULT 0,
    latency_ms Int32 DEFAULT 0,
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1,
    PROJECTION proj_metrics_hourly (
        SELECT project_id, toStartOfHour(start_time) AS hour, observation_type,
            status, model, provider, countState(), sumState(cost),
            sumState(total_tokens), sumState(prompt_tokens),
            sumState(completion_tokens),
            quantilesTDigestState(0.5, 0.95, 0.99)(latency_ms)
        GROUP BY project_id, hour, observation_type, status, model, provider
    )
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, start_time, id)
SETTINGS deduplicate_merge_projection_mode = 'rebuild'
"""

ATTRS = {
    "gen_ai.prompt.template.name": "Support",
    "gen_ai.prompt.template.version": "v2",
}
ROWS = [
    (PROJECT, "llm", H0, "a", VERSION, {}, "gpt-4o", "openai"),
    (PROJECT, "llm", H0 + timedelta(hours=1), "b", None, ATTRS, "claude", ""),
    (PROJECT, "tool", H0, "c", None, {}, "", ""),
    (OTHER, "llm", H0, "d", VERSION, {}, "gpt-4o", "openai"),
    (PROJECT, "llm", H0 - timedelta(days=3), "e", VERSION, {}, "gpt-4o", "openai"),
]


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_why_events_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            client.execute(
                "INSERT INTO spans (project_id, observation_type, start_time, id,"
                " prompt_version_id, attrs_string, model, provider) VALUES",
                ROWS,
            )
            yield client


def run(client, build):
    sql, params = build(PROJECT, H0 - timedelta(hours=1), H0 + timedelta(hours=2))
    rows, columns = client.execute(sql, params, with_column_types=True)
    names = [name for name, _ in columns]
    return [dict(zip(names, row, strict=True)) for row in rows]


def test_prompt_reads_split_linked_and_unlinked_llm_spans(ch):
    linked = run(ch, why_events.prompt_linked_query)
    assert [(r["version_id"], r["template_version"], r["n"]) for r in linked] == [
        (str(VERSION), "", 1)
    ]
    unlinked = run(ch, why_events.prompt_unlinked_query)
    assert [
        (r["version_id"], r["template_name"], r["template_version"], r["n"])
        for r in unlinked
    ] == [("", "Support", "v2", 1)]


def test_model_ramp_reads_the_project_hourly_llm_counts(ch):
    rows = run(ch, why_events.model_ramp_query)
    assert [(r["model"], r["provider"], r["n"]) for r in rows] == [
        ("gpt-4o", "openai", 1),
        ("claude", "", 1),
    ]
