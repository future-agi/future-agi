"""``get_trace``'s Postgres reads are scoped to the caller's project.

Both Postgres reads -- the Postgres read source, and the fallback after a
ClickHouse miss when ClickHouse is not forced -- return the trace only in the
project passed in. A trace held by another project raises
``Trace.DoesNotExist``, the same as a missing trace.
"""

from __future__ import annotations

import pytest
from django.conf import settings

from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.eval_loader import get_trace

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


class _MissReader:
    """A ClickHouse reader that holds no trace row."""

    def __init__(self):
        self.project_ids: list[str] = []

    def get_trace_row(self, _trace_id, *, project_id):
        self.project_ids.append(project_id)
        return None


@pytest.fixture
def pg_source(monkeypatch):
    monkeypatch.setattr(settings, "EVAL_SPAN_READ_SOURCE", "postgres", raising=False)


@pytest.fixture
def ch_unforced_source(monkeypatch):
    monkeypatch.setattr(settings, "EVAL_SPAN_READ_SOURCE", "clickhouse", raising=False)


def test_pg_source_returns_the_trace_in_its_project(pg_source, project):
    trace = Trace.objects.create(project=project, name="t")
    got = get_trace(
        str(trace.id), select_related=("project",), project_id=str(project.id)
    )
    assert got.id == trace.id
    assert got.project_id == project.id


def test_pg_source_trace_in_another_project_does_not_exist(
    pg_source, project, observe_project
):
    trace = Trace.objects.create(project=project, name="t")
    with pytest.raises(Trace.DoesNotExist):
        get_trace(
            str(trace.id),
            select_related=("project",),
            project_id=str(observe_project.id),
        )


def test_ch_miss_fallback_returns_the_trace_in_its_own_project(
    ch_unforced_source, project
):
    trace = Trace.objects.create(project=project, name="t")
    reader = _MissReader()
    got = get_trace(str(trace.id), reader=reader, project_id=str(project.id))
    assert reader.project_ids == [str(project.id)]  # read CH first, then PG
    assert got.id == trace.id
    assert got.project_id == project.id


def test_ch_miss_fallback_trace_in_another_project_does_not_exist(
    ch_unforced_source, project, observe_project
):
    trace = Trace.objects.create(project=project, name="t")
    reader = _MissReader()
    with pytest.raises(Trace.DoesNotExist):
        get_trace(str(trace.id), reader=reader, project_id=str(observe_project.id))
    assert reader.project_ids == [str(observe_project.id)]
