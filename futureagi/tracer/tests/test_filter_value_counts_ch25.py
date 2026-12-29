"""Real-ClickHouse proof of the value list's per-value counts
(``tracer.services.clickhouse.filter_value_counts``) on the repository's own
v2 schema: a value counts the sessions that carried it, and a trace with no
session counts as one. ``spans.trace_session_id`` is Nullable, so "no session"
is stored as NULL; the nil UUID means the same.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
)
from tracer.services.clickhouse import filter_value_counts as counts
from tracer.tests.test_latency_mean_parity_ch25 import _LiveAnalytics

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
START = NOW - timedelta(days=1)
ORGANIZATION = uuid.uuid4()
NIL = uuid.UUID(counts.NIL_UUID)
COLUMNS = (
    "project_id",
    "org_id",
    "observation_type",
    "start_time",
    "end_time",
    "trace_id",
    "id",
    "parent_span_id",
    "name",
    "status",
    "trace_session_id",
    "created_at",
    "is_deleted",
    "_version",
)


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(scope="module")
def client():
    with _ch_test_owned_database("test_filter_value_counts_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as native:
            yield native


def _trace(project, session, *, trace=None, version=1):
    """A chain root and its llm child, both in ``session`` (None for none)."""
    trace = trace or str(uuid.uuid4())
    return [
        (
            project,
            ORGANIZATION,
            kind,
            START,
            START + timedelta(milliseconds=50),
            trace,
            f"{trace}-{kind}",
            parent,
            f"{kind}-step",
            "OK",
            session,
            START,
            0,
            version,
        )
        for kind, parent in (("chain", ""), ("llm", f"{trace}-chain"))
    ]


def _insert(client, *traces):
    client.execute(
        f"INSERT INTO spans ({', '.join(COLUMNS)}) VALUES",
        [span for trace in traces for span in trace],
    )


def _count(client, project, metric_name="span_kind", values=("chain", "llm")):
    return counts.count_system_filter_values(
        _LiveAnalytics(client),
        project_ids=[str(project)],
        metric_name=metric_name,
        values=values,
        now=NOW,
    )


def test_traces_without_a_session_count_one_each(client):
    project = uuid.uuid4()
    _insert(client, *(_trace(project, None) for _ in range(60)))

    stored = client.execute(
        "SELECT count(), countIf(isNull(trace_session_id)) FROM spans"
        " WHERE project_id = %(project)s",
        {"project": project},
    )
    assert stored == [(120, 120)]
    assert _count(client, project) == {"chain": 60, "llm": 60}
    # A name read from root spans only counts the same way.
    assert _count(client, project, "trace_name", ("chain-step",)) == {"chain-step": 60}


def test_sessions_and_traces_without_one_add_up(client):
    project, first, second = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    _insert(
        client,
        # Two sessions, one of them three traces long.
        *(_trace(project, first) for _ in range(3)),
        _trace(project, second),
        # Three traces with no session, one of them stored as the nil UUID.
        _trace(project, None),
        _trace(project, None),
        _trace(project, NIL),
    )

    assert _count(client, project) == {"chain": 5, "llm": 5}


def test_a_trace_counts_by_the_session_of_its_latest_version(client):
    project, session = uuid.uuid4(), uuid.uuid4()
    joined, left = str(uuid.uuid4()), str(uuid.uuid4())
    _insert(
        client,
        _trace(project, session),
        _trace(project, None, trace=joined),
        _trace(project, session, trace=left),
    )
    _insert(
        client,
        # One trace joins the session, another leaves it.
        _trace(project, session, trace=joined, version=2),
        _trace(project, None, trace=left, version=2),
    )

    assert _count(client, project) == {"chain": 2, "llm": 2}
