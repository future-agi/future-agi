"""Project-scoped span / trace resolution picks the newest live copy (B01).

A replay, re-import or shared provider account writes one trace / span id into
several projects. ``TrajectDbSpanReader.get(project_ids=...)`` and
``newest_trace_project`` must stay inside the given projects, answer the most
recently written copy, and never resurrect a copy whose newest write is a
tombstone. ``first_span_by_type(project_id=...)`` must read only the given
project's copy. Proven on the TrajectDB of the settings, with ids of its own.
"""

import uuid
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.trajectdb.span_reader import (
    SpanScope,
    UnscopedSpanReadError,
    get_reader,
)
from tracer.services.trajectdb.writers.deletes import delete_spans
from tracer.tests._tdb_seed import seed_span

START = datetime(2026, 9, 22, 16, 27, 36, 543000, tzinfo=UTC)

pytestmark = pytest.mark.django_db


@pytest.fixture
def copies():
    """Three projects in the order of their ids, and a trace all can hold."""
    older, newer, foreign = sorted(str(uuid.uuid4()) for _ in range(3))
    trace = str(uuid.uuid4())

    def name(span):
        return f"{trace}-{span}"

    writes = count(1)

    def insert(project, *, span="root", trace_id=trace, kind="conversation", at=START):
        """Each write is newer than those before it."""
        written = START + timedelta(minutes=next(writes))
        seed_span(
            {
                "project_id": project,
                "trace_id": trace_id,
                "id": name(span),
                "observation_type": kind,
                "service_name": "svc",
                "name": "copy",
                "status": "OK",
                "start_time": at,
                "end_time": at + timedelta(seconds=1),
                "created_at": written,
                "updated_at": written,
            }
        )

    def delete(project, *, span="root", trace_id=trace):
        delete_spans([(project, trace_id, name(span))])

    with get_reader() as reader:
        yield SimpleNamespace(
            older=older,
            newer=newer,
            foreign=foreign,
            scope=[older, newer],
            trace=trace,
            name=name,
            insert=insert,
            delete=delete,
            reader=reader,
        )


def test_scoped_reads_pick_the_newest_live_copy_in_scope(copies):
    reader, root = copies.reader, copies.name("root")
    for project in (copies.older, copies.newer, copies.foreign):
        copies.insert(project)

    assert reader.get(root, project_ids=copies.scope).project_id == copies.newer
    assert reader.get(root, project_ids=[copies.older]).project_id == copies.older
    assert reader.get(root, project_ids=[]) is None
    assert reader.newest_trace_project(copies.trace, copies.scope) == copies.newer
    assert reader.newest_trace_project(copies.trace, [copies.older]) == copies.older
    assert reader.newest_trace_project(copies.trace, []) is None

    # A deleted copy is not resurrected: the remaining live copy wins.
    copies.delete(copies.newer)
    assert reader.get(root, project_ids=copies.scope).project_id == copies.older
    assert reader.newest_trace_project(copies.trace, copies.scope) == copies.older


def test_a_span_written_again_is_one_span_of_its_newest_kind(copies):
    """The same id in another project is another span, not a copy of this one."""
    reader = copies.reader
    for kind in ("agent", "llm"):
        copies.insert(copies.older, span="again", kind=kind)
    copies.insert(copies.older, span="once")
    copies.insert(copies.newer, span="again")

    again, once = copies.name("again"), copies.name("once")
    assert reader.get(again, project_id=copies.older).observation_type == "llm"
    for include_heavy in (True, False):
        spans = reader.list_by_trace(
            copies.trace, project_id=copies.older, include_heavy=include_heavy
        )
        assert sorted((s.id, s.observation_type) for s in spans) == [
            (again, "llm"),
            (once, "conversation"),
        ]
    both = reader.list_by_trace(copies.trace, project_ids=copies.scope)
    assert sorted((s.project_id, s.id) for s in both) == [
        (copies.older, again),
        (copies.older, once),
        (copies.newer, again),
    ]
    assert sorted(reader.ids_by_project(copies.older)) == [again, once]
    # The cap counts spans, not writes.
    assert sorted(reader.ids_by_project(copies.older, limit=2)) == [again, once]


def test_a_trace_is_read_in_one_statement(copies):
    copies.insert(copies.older, span="a")
    copies.insert(copies.older, span="b")
    reader = copies.reader
    with patch.object(reader, "query", wraps=reader.query) as query:
        spans = reader.list_by_trace(copies.trace, project_id=copies.older)
    assert sorted(s.id for s in spans) == [copies.name("a"), copies.name("b")]
    assert len([c for c in query.call_args_list if "FROM spans" in c.args[0]]) == 1


def test_scope_by_ids_reads_only_the_given_projects(copies):
    reader, root = copies.reader, copies.name("root")
    copies.insert(copies.older)
    copies.insert(copies.foreign)

    expected = {root: SpanScope(project_id=copies.older, trace_id=copies.trace)}
    assert reader.scope_by_ids([root], project_ids=[copies.older]) == expected
    assert reader.scope_by_ids([root], project_ids=[copies.newer]) == {}
    assert reader.scope_by_ids([root], project_ids=[]) == {}
    copies.delete(copies.older)
    assert reader.scope_by_ids([root], project_ids=[copies.older]) == {}


def test_batched_newest_projects_answer_the_single_reads(copies):
    """``newest_trace_projects`` / ``newest_span_projects`` resolve many ids in
    one read with the rule ``newest_trace_project`` / ``get(project_ids=...)``
    apply to one: newest live write in scope, a deleted copy never resurrected."""
    reader, scope = copies.reader, copies.scope
    lone_trace = str(uuid.uuid4())
    for project in (copies.older, copies.newer, copies.foreign):
        copies.insert(project)
    copies.insert(copies.newer, span="lone", trace_id=lone_trace)
    copies.insert(copies.older, span="lone", trace_id=lone_trace)
    copies.insert(copies.foreign, span="lone", trace_id=lone_trace)

    root, lone = copies.name("root"), copies.name("lone")
    assert reader.newest_trace_projects([copies.trace, lone_trace], scope) == {
        copies.trace: copies.newer,
        lone_trace: copies.older,
    }
    found = reader.newest_span_projects([root, lone, "gone"], scope)
    assert found == {root: copies.newer, lone: copies.older}
    for span_id, project in found.items():
        assert reader.get(span_id, project_ids=scope).project_id == project
    assert reader.newest_span_projects([lone], [copies.foreign]) == {
        lone: copies.foreign
    }
    assert reader.newest_trace_projects([copies.trace], []) == {}
    assert reader.newest_span_projects([root], []) == {}
    assert reader.newest_trace_projects([], scope) == {}

    copies.delete(copies.newer)
    assert reader.newest_trace_projects([copies.trace], scope) == {
        copies.trace: copies.older
    }
    assert reader.newest_span_projects([root], scope) == {root: copies.older}


def test_first_span_by_type_reads_only_the_given_project(copies):
    """The feed sidebar reads the model from the cluster project's first LLM
    span. A read without a project would keep whichever copy starts first."""
    reader, trace = copies.reader, copies.trace
    copies.insert(copies.foreign, span="llm", kind="llm", at=START)
    copies.insert(
        copies.older, span="llm", kind="llm", at=START + timedelta(seconds=10)
    )

    with pytest.raises(UnscopedSpanReadError):
        reader.first_span_by_type(trace, "llm")
    found = reader.first_span_by_type(trace, "llm", project_ids=copies.scope)
    assert found.project_id == copies.older
    found = reader.first_span_by_type(trace, "llm", project_id=copies.older)
    assert found.project_id == copies.older
    assert reader.first_span_by_type(trace, "llm", project_id=copies.newer) is None
