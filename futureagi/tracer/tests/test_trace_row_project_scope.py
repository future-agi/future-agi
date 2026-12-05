"""One trace's curated row is read only in the caller's project.

A replay, re-import or shared provider account writes one trace id into
several projects and organizations. ``CHSpanReader.get_trace_row`` therefore
requires ``project_id``: an id-only read could return another tenant's row.
Each caller passes the project it already holds and gets that project's row.

Offline: a fake stands in for the ClickHouse client and answers by the bound
project, the way the ``traces`` table would.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2.eval_loader import eval_read_source, get_trace
from tracer.services.clickhouse.v2.span_reader import CHSpanReader

pytestmark = pytest.mark.unit

OWN = "11111111-1111-4111-8111-111111111111"
FOREIGN = "99999999-9999-4999-8999-999999999999"
TRACE = "33333333-3333-4333-8333-333333333333"


def _row(project_id, name):
    # Column order of ``get_trace_row``'s SELECT.
    return (
        TRACE,
        project_id,
        "",
        name,
        "",
        "",
        "[]",
        "{}",
        f'{{"from": "{name}"}}',
        "",
        "",
        "PENDING",
        None,
    )


ROWS = {OWN: _row(OWN, "own"), FOREIGN: _row(FOREIGN, "foreign")}


class _ProjectRowsClient:
    """Answers a ``traces`` read with the bound project's copy; a read with no
    project predicate would see every project's copy."""

    def __init__(self, rows):
        self.calls: list[tuple[str, dict]] = []
        self._rows = dict(rows)

    def query(self, sql, parameters=None, settings=None):
        params = dict(parameters or {})
        self.calls.append((sql, params))
        if "project_id = %(pid)s" not in sql:
            return SimpleNamespace(result_rows=list(self._rows.values()))
        row = self._rows.get(params.get("pid"))
        return SimpleNamespace(result_rows=[row] if row else [])

    def close(self):
        return None


class _TraceReader(CHSpanReader):
    """A reader over the fake client with the other reads a caller makes."""

    def __init__(self, client):
        self._client = client
        self.list_by_trace_scopes: list[str] = []

    def session_trace_ids(self, project_id, session_id):
        return [TRACE] if project_id in self._client._rows else []

    def per_trace_root_span_start_times(self, trace_ids, project_ids=None):
        return {}

    def newest_trace_project(self, trace_id, project_ids):
        for pid in project_ids:
            if str(pid) in self._client._rows:
                return str(pid)
        return None

    def list_by_trace(self, trace_id, *, project_id=None, **_kw):
        self.list_by_trace_scopes.append(project_id)
        return []


@pytest.mark.parametrize("project_id,name", [(OWN, "own"), (FOREIGN, "foreign")])
def test_trace_row_reads_only_the_given_project(project_id, name):
    client = _ProjectRowsClient(ROWS)
    row = _TraceReader(client).get_trace_row(TRACE, project_id=project_id)
    assert row["project_id"] == project_id
    assert row["name"] == name
    sql, params = client.calls[-1]
    assert "project_id = %(pid)s" in sql
    assert params["pid"] == project_id
    assert params["tid"] == TRACE


def test_trace_row_in_a_project_without_the_trace_is_none():
    client = _ProjectRowsClient({FOREIGN: ROWS[FOREIGN]})
    assert _TraceReader(client).get_trace_row(TRACE, project_id=OWN) is None


def test_trace_row_without_project_cannot_be_read():
    client = _ProjectRowsClient(ROWS)
    reader = _TraceReader(client)
    with pytest.raises(TypeError):
        reader.get_trace_row(TRACE)
    assert reader.get_trace_row(TRACE, project_id=None) is None
    assert reader.get_trace_row(TRACE, project_id="") is None
    assert client.calls == []  # refused before any SQL


@pytest.mark.parametrize("project_id,name", [(OWN, "own"), (FOREIGN, "foreign")])
def test_eval_get_trace_hydrates_the_task_project_row(project_id, name):
    """Eval-task trace runs (``run_entry``) read in the task's project."""
    reader = _TraceReader(_ProjectRowsClient(ROWS))
    with eval_read_source("clickhouse"):
        trace = get_trace(TRACE, reader=reader, project_id=project_id)
    assert str(trace.project_id) == project_id
    assert trace.name == name
    assert trace.input == {"from": name}


def test_eval_get_trace_requires_a_project():
    reader = _TraceReader(_ProjectRowsClient(ROWS))
    with eval_read_source("clickhouse"):
        with pytest.raises(TypeError):
            get_trace(TRACE, reader=reader)


@pytest.mark.parametrize("project_id,name", [(OWN, "own"), (FOREIGN, "foreign")])
def test_session_traces_read_rows_in_the_session_project(
    monkeypatch, project_id, name
):
    """Session evals read each trace in the session's project."""
    from tracer.utils.eval import _session_traces_ch

    reader = _TraceReader(_ProjectRowsClient(ROWS))
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    with eval_read_source("clickhouse"):
        traces = _session_traces_ch(SimpleNamespace(project_id=project_id, id="s-1"))
    assert [(str(t.project_id), t.name) for t in traces] == [(project_id, name)]


@pytest.mark.parametrize("project_id,name", [(OWN, "own"), (FOREIGN, "foreign")])
def test_playground_trace_reads_the_caller_project_row(
    monkeypatch, project_id, name
):
    """The eval playground resolves a collector-only trace among the caller's
    projects, then reads its row and spans in that project."""
    from model_hub.views.separate_evals import _playground_trace_and_spans
    from tracer.models.project import Project
    from tracer.models.trace import Trace

    class _NoPgTrace:
        def filter(self, **_kw):
            return self

        def first(self):
            return None

    class _OrgProjects:
        def filter(self, **_kw):
            return self

        def values_list(self, *_a, **_kw):
            return [project_id]

    reader = _TraceReader(_ProjectRowsClient(ROWS))
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    monkeypatch.setattr(Trace, "objects", _NoPgTrace())
    monkeypatch.setattr(Project, "objects", _OrgProjects())
    trace, spans = _playground_trace_and_spans(TRACE, SimpleNamespace())
    assert str(trace.project_id) == project_id
    assert trace.name == name
    assert spans == []
    assert reader.list_by_trace_scopes == [project_id]
