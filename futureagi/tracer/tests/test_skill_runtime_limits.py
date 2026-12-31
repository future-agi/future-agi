"""The limits of a skill evidence read: its size, its wall, and what it answers.

What the statements return is checked on a store in
``tracer/services/trajectdb/query_builders/tests/test_why_skills_builders_live.py``.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.runtime_usage import read_runtime_statement
from tracer.services.read_deadlines import read_deadline as read_budget
from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbError,
    TrajectDbQueryError,
    TrajectDbTimeoutError,
)
from tracer.services.trajectdb.query_builders.skill_runtime import (
    RuntimeReadSession,
    SkillRuntimeQueryBuilder,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.skill_replay_errors import SkillReplayBudgetExceeded
from tracer.tests._tdb_seed import seed_spans

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
END = START + timedelta(hours=1)


class _Service:
    """Answers every statement with ``rows``, or raises ``error``."""

    def __init__(self, rows=(), error=None, takes=0.0, now=None):
        self.rows, self.error, self.takes, self.now = list(rows), error, takes, now
        self.left = []

    def execute(self, _sql, _params=None, *, deadline, **_options):
        self.left.append(deadline.remaining_ms())
        if self.now is not None:
            self.now[0] += self.takes
        if self.error is not None:
            raise self.error
        return SimpleNamespace(as_dicts=lambda: [dict(row) for row in self.rows])


def _session(service, wall_ms=1000):
    return RuntimeReadSession(service, deadline=ReadDeadline.start(wall_ms))


@pytest.mark.parametrize(
    "error, code",
    [
        (SkillReplayBudgetExceeded("private"), "runtime_read_too_large"),
        (TrajectDbTimeoutError("private"), "runtime_read_budget_exceeded"),
        (TrajectDbConnectionError("private"), "runtime_read_unavailable"),
    ],
)
def test_a_read_that_cannot_answer_is_a_typed_503(error, code):
    with pytest.raises(SkillsHubError) as denial:
        read_runtime_statement(_session(_Service(error=error)), ("SELECT 1", {}))
    assert (denial.value.code, denial.value.status) == (code, 503)
    assert "private" not in str(denial.value)


@pytest.mark.parametrize(
    "error", [TrajectDbQueryError("a wrong statement"), TrajectDbError("other")]
)
def test_any_other_failure_keeps_its_type(error):
    with pytest.raises(type(error)) as raised:
        read_runtime_statement(_session(_Service(error=error)), ("SELECT 1", {}))
    assert raised.value is error


def test_more_rows_than_the_caller_takes_are_refused_not_cut():
    session = _session(_Service(rows=[{"value": n} for n in range(3)]))
    assert len(read_runtime_statement(session, ("SELECT 1", {}), max_rows=3)) == 3
    with pytest.raises(SkillsHubError) as denial:
        read_runtime_statement(session, ("SELECT 1", {}), max_rows=2)
    assert denial.value.code == "runtime_read_too_large"


def test_every_statement_of_a_request_shares_one_wall(monkeypatch):
    now = [0.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(read_budget, "time", clock)
    service = _Service(takes=0.4, now=now)
    session = _session(service)
    for _ in range(2):
        read_runtime_statement(session, ("SELECT 1", {}))
    assert service.left == [1000, 600]
    now[0] = 1.0
    with pytest.raises(SkillsHubError) as denial:
        read_runtime_statement(session, ("SELECT 1", {}))
    assert denial.value.code == "runtime_read_budget_exceeded"
    assert service.left == [1000, 600]


def test_a_cohort_of_4000_members_is_one_statement_and_only_theirs():
    projects = [str(uuid4()), str(uuid4())]
    members = [(projects[n % 2], f"{projects[0]}-{n}") for n in range(4000)]
    # The same trace id in the other project is not of the cohort.
    decoy = (projects[1], members[0][1])
    seed_spans(
        {
            "project_id": project,
            "trace_id": trace,
            "id": f"{project}-{trace}",
            "name": "request",
            "observation_type": "agent",
            "status": "OK",
            "start_time": START,
            "end_time": START + timedelta(seconds=1),
        }
        for project, trace in (*members, decoy)
    )
    query = SkillRuntimeQueryBuilder(project_ids=projects, start=START, end=END)
    rows = read_runtime_statement(
        _session(TrajectDbQueryService(), 60_000),
        query.build_usage_spans(members=members),
        max_rows=20_000,
    )
    assert len(rows) == 4000
    assert {(row["project_id"], row["trace_id"]) for row in rows} == set(members)
