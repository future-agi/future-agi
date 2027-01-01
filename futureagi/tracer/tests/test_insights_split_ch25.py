"""The split read runs on a real ClickHouse: a unit ran what its LLM spans
ran, never its root's; a session collects the versions and models of every
trace in it; spans of another project, outside the window or of units not
asked about stay out; a span stored twice counts by its newest copy, and one
whose newest copy is deleted counts not at all."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services import insights_split
from tracer.services.clickhouse.v2.query_builders.insights_split import ran_query

pytestmark = pytest.mark.integration

PROJECT = uuid.UUID("00000000-0000-4000-8000-000000000301")
OTHER = uuid.UUID("00000000-0000-4000-8000-000000000302")
NEW = uuid.UUID("00000000-0000-4000-8000-000000000311")
OLD = uuid.UUID("00000000-0000-4000-8000-000000000312")
S1 = uuid.UUID("00000000-0000-4000-8000-000000000321")
S2 = uuid.UUID("00000000-0000-4000-8000-000000000322")
S3 = uuid.UUID("00000000-0000-4000-8000-000000000323")
S4 = uuid.UUID("00000000-0000-4000-8000-000000000324")
H0 = datetime(2026, 12, 10, 10)
WINDOW = (H0 - timedelta(hours=1), H0 + timedelta(hours=3))

SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type String,
    service_name String DEFAULT '',
    start_time DateTime64(6, 'UTC'),
    trace_id String,
    id String,
    trace_session_id Nullable(UUID),
    prompt_version_id Nullable(UUID),
    model String DEFAULT '',
    provider String DEFAULT '',
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
) ENGINE = ReplacingMergeTree(_version, is_deleted)
PRIMARY KEY (project_id, observation_type, service_name, toStartOfHour(start_time))
ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time),
    trace_id, id)
"""
COLUMNS = (
    "project_id, observation_type, start_time, trace_id, id, trace_session_id, "
    "prompt_version_id, model, provider, is_deleted, _version"
)


def span(
    trace,
    span_id,
    kind,
    session,
    version=None,
    model="",
    *,
    minute=0,
    project=PROJECT,
    deleted=0,
    copy=1,
    at=H0,
):
    provider = "openai" if model.startswith("gpt") else ""
    return (
        project,
        kind,
        at + timedelta(minutes=minute),
        trace,
        span_id,
        session,
        version,
        model,
        provider,
        deleted,
        copy,
    )


SPANS = [
    # S1: an agent root that names nothing, and an LLM span on the new version.
    span("t1", "a", "agent", S1),
    span("t1", "a1", "llm", S1, NEW, "gpt-5", minute=1),
    # S2: two traces, the old version, then the new one.
    span("t2", "b", "llm", S2, OLD, "gpt-4o"),
    span("t3", "c", "llm", S2, NEW, "gpt-5", minute=30),
    # S3: the old version; a later copy of its span moves to the new version
    # and then a tombstone deletes another of its spans.
    span("t4", "d", "llm", S3, OLD, "gpt-4o"),
    span("t4", "d", "llm", S3, OLD, "claude", copy=2, minute=1),
    span("t4", "e", "llm", S3, NEW, "gpt-5"),
    span("t4", "e", "llm", S3, NEW, "gpt-5", deleted=1, copy=2),
    # S4: only outside the window, and another project's span in S1.
    span("t5", "f", "llm", S4, NEW, "gpt-5", at=H0 - timedelta(days=2)),
    span("t6", "g", "llm", S1, OLD, "gpt-4o", project=OTHER),
]


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_insights_split_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            client.execute("SYSTEM STOP MERGES spans")
            client.execute(f"INSERT INTO spans ({COLUMNS}) VALUES", SPANS)
            yield client


def read(client):
    def run(sql, params):
        rows, columns = client.execute(sql, params, with_column_types=True)
        names = [name for name, _ in columns]
        return [dict(zip(names, row, strict=True)) for row in rows]

    return run


def test_each_session_ran_what_its_llm_spans_ran(ch):
    rows = read(ch)(*ran_query(PROJECT, "sessions", [S1, S2, S3, S4], *WINDOW))
    ran = {
        row["unit_id"]: (sorted(row["prompts"]), sorted(row["models"])) for row in rows
    }
    assert ran == {
        str(S1): ([str(NEW)], ["openai/gpt-5"]),
        str(S2): (sorted([str(NEW), str(OLD)]), ["openai/gpt-4o", "openai/gpt-5"]),
        # The newest copy of d ran claude; e's newest copy is deleted.
        str(S3): ([str(OLD)], ["claude"]),
    }


def test_each_trace_ran_what_its_own_spans_ran(ch):
    rows = read(ch)(*ran_query(PROJECT, "traces", ["t2", "t3"], *WINDOW))
    assert {row["unit_id"]: row["prompts"] for row in rows} == {
        "t2": [str(OLD)],
        "t3": [str(NEW)],
    }


def test_units_go_to_the_group_of_what_they_ran(ch):
    found = {"kind": "prompt", "value": str(NEW), "peers": [str(OLD)]}
    groups = insights_split.classify(
        PROJECT, "sessions", [S1, S2, S3, S4], found, *WINDOW, run=read(ch)
    )
    assert groups == {str(S1): "a", str(S2): "a", str(S3): "b"}


@pytest.mark.parametrize(("other", "of_bare"), [("", "a"), ("azure", "b")])
def test_a_unit_that_names_no_provider_ran_the_model_of_the_only_one(
    ch, other, of_bare
):
    """Where Azure serves gpt-5 as well, also only days before the window, a
    trace that names gpt-5 alone is not taken for either provider's."""
    project = uuid.uuid4()
    ran = [("named", H0, "openai"), ("bare", H0, "")]
    if other:
        ran.append(("before", H0 - timedelta(days=5), other))
    ch.execute(
        "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id,"
        " model, provider) VALUES",
        [(project, "llm", at, trace, trace, "gpt-5", who) for trace, at, who in ran],
    )
    found = {"kind": "model", "value": "openai/gpt-5", "peers": []}
    groups = insights_split.classify(
        project, "traces", ["named", "bare"], found, *WINDOW, run=read(ch)
    )
    assert groups == {"named": "a", "bare": of_bare}
