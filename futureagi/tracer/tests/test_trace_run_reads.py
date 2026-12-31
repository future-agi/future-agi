"""The root-span read behind "score traces already sent" (trace-runs).

Its cost must follow the cap, not the project's traffic: the first statement
reads only span identities (never a payload), an overflow stops there, and
content is read for at most the cap. Which spans it finds is tested in
``trajectdb/tests/test_readers_public_feed_live.py``.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.trajectdb import trace_run_reads
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.trace_detail_reads import TraceDetailReadUnavailable
from tracer.services.trajectdb.trace_run_reads import (
    AttributeEquals,
    read_project_root_spans,
)
from tracer.tests._tdb_seed import seed_spans

_CONTENT = re.compile(
    r"\b(input|output|input_text|output_text|attributes|attributes_extra)\b"
)
START = datetime(2026, 12, 21, 8, 0, 0, 123456, tzinfo=UTC)


@pytest.fixture
def statements(monkeypatch):
    """The SQL of every read."""
    seen: list[str] = []
    query = TrajectDbClient.query

    def recorded(self, sql, *args, **kwargs):
        seen.append(sql)
        return query(self, sql, *args, **kwargs)

    monkeypatch.setattr(TrajectDbClient, "query", recorded)
    return seen


@pytest.fixture
def roots(observe_project):
    seed_spans(
        {
            "project_id": str(observe_project.id),
            "trace_id": f"{observe_project.id}-t{n}",
            "id": f"{observe_project.id}-s{n}",
            "name": "root",
            "observation_type": "llm",
            "status": "OK",
            "start_time": START + timedelta(microseconds=n),
            "end_time": START + timedelta(seconds=1),
            "output": f"out-{n}",
        }
        for n in range(6)
    )
    return str(observe_project.id)


@pytest.mark.django_db
def test_overflow_returns_identities_and_never_reads_content(roots, statements):
    rows = read_project_root_spans(project_id=roots, limit=6)

    assert len(statements) == 1
    assert [row["start_time"] for row in rows] == [
        START + timedelta(microseconds=n) for n in range(6)
    ]
    assert set(rows[0]) == {"trace_id", "id", "start_time"}
    assert not _CONTENT.search(statements[0].split(" WHERE ")[0])


@pytest.mark.django_db
def test_content_is_read_below_the_cap(roots, statements):
    rows = read_project_root_spans(project_id=roots, limit=7)

    assert [row["output"] for row in rows] == [f"out-{n}" for n in range(6)]
    assert not _CONTENT.search(statements[0].split(" WHERE ")[0])
    assert any(_CONTENT.search(sql) for sql in statements[1:])


@pytest.mark.django_db
def test_no_root_span_reads_no_content(observe_project, statements):
    assert read_project_root_spans(project_id=str(observe_project.id), limit=5) == []
    assert len(statements) == 1


@pytest.mark.unit
def test_a_read_budget_failure_fails_closed(monkeypatch):
    def slow(self, *args, **kwargs):
        raise ReadDeadlineExceeded("slow")

    monkeypatch.setattr(TrajectDbClient, "query", slow)
    with pytest.raises(TraceDetailReadUnavailable) as caught:
        read_project_root_spans(project_id="p1", limit=5)
    assert caught.value.code == "read_budget_exceeded"


@pytest.mark.unit
def test_too_many_attribute_filters_is_refused(statements):
    filters = tuple(
        AttributeEquals(f"k{n}", "v")
        for n in range(trace_run_reads.MAX_ATTRIBUTE_FILTERS + 1)
    )
    with pytest.raises(ValueError):
        read_project_root_spans(project_id="p1", filters=filters, limit=5)
    assert statements == []
