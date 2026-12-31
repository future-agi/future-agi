"""``get_trace`` returns a trace only in the project passed in.

A trace held by another project raises ``Trace.DoesNotExist``, the same as a
missing trace. TrajectDB is the only source: a trace it does not hold is
missing, also when Postgres has a row for it.
"""

from __future__ import annotations

import pytest

from tracer.models.trace import Trace
from tracer.services.trajectdb.errors import TrajectDbConnectionError
from tracer.services.trajectdb.eval_loader import EvalTelemetryReadError, get_trace
from tracer.tests._tdb_seed import seed_trace

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


class _Reader:
    """An open reader that holds no trace row, or cannot answer."""

    def __init__(self, error=None):
        self.project_ids: list[str] = []
        self.error = error

    def get_trace_row(self, _trace_id, *, project_id):
        self.project_ids.append(project_id)
        if self.error is not None:
            raise self.error
        return None


def test_returns_the_trace_in_its_project(project):
    trace = Trace.objects.create(project=project, name="t")
    seed_trace(trace)
    got = get_trace(
        str(trace.id), select_related=("project",), project_id=str(project.id)
    )
    assert str(got.id) == str(trace.id)
    assert str(got.project_id) == str(project.id)
    assert got.name == "t"


def test_a_trace_in_another_project_does_not_exist(project, observe_project):
    trace = Trace.objects.create(project=project, name="t")
    seed_trace(trace)
    with pytest.raises(Trace.DoesNotExist):
        get_trace(
            str(trace.id),
            select_related=("project",),
            project_id=str(observe_project.id),
        )


@pytest.mark.parametrize("asked", ["own", "another"])
def test_a_postgres_row_never_stands_in_for_a_missing_trace(
    project, observe_project, asked
):
    trace = Trace.objects.create(project=project, name="t")
    owner = project if asked == "own" else observe_project
    reader = _Reader()
    with pytest.raises(Trace.DoesNotExist):
        get_trace(str(trace.id), reader=reader, project_id=str(owner.id))
    assert reader.project_ids == [str(owner.id)]


def test_a_failed_read_is_an_error_and_not_a_missing_trace(project):
    trace = Trace.objects.create(project=project, name="t")
    reader = _Reader(TrajectDbConnectionError("trajectdb unavailable"))
    with pytest.raises(EvalTelemetryReadError):
        get_trace(str(trace.id), reader=reader, project_id=str(project.id))
    assert reader.project_ids == [str(project.id)]
