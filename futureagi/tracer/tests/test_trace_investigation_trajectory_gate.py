"""Trace claims wait while a project's spans may hold compacted content: the
investigation worker reads spans as stored and would see only previews."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import Scenarios
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from tracer.models.project import Project
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationAttempt,
    TraceInvestigationJob,
    TraceInvestigationJobState,
)
from tracer.models.trace_scan import TraceScanConfig
from tracer.services.clickhouse.v2 import trajectory_hydration, trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    ReadStateProbe,
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
)
from tracer.services.trace_investigation import claim_due_investigations

pytestmark = pytest.mark.django_db


def _project(template, name):
    return Project.no_workspace_objects.create(
        name=name,
        organization=template.organization,
        workspace=template.workspace,
        model_type=template.model_type,
        trace_type="observe",
    )


def _trace_job(project, *, age_days):
    now = timezone.now()
    TraceScanConfig.no_workspace_objects.create(
        project=project,
        sampling_rate=1.0,
        enabled=True,
        scan_version="omega-v1",
        omega_last_claimed_at=now - timedelta(days=age_days),
    )
    return TraceInvestigationJob.no_workspace_objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        trace_id=uuid.uuid4(),
        root_span_id="0123456789abcdef",
        root_end_time=now - timedelta(hours=1),
        not_before=now - timedelta(days=age_days),
    )


def _simulation_job(project):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=project.organization,
        workspace=project.workspace,
    )
    run = RunTest.objects.create(
        name="run", organization=project.organization, workspace=project.workspace
    )
    execution = TestExecution.objects.create(
        run_test=run, status=TestExecution.ExecutionStatus.COMPLETED
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        call_summary="failed call",
    )
    return TraceInvestigationJob.no_workspace_objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
        test_execution=execution,
        call_execution=call,
        not_before=timezone.now() - timedelta(minutes=1),
    )


def _claim(limit):
    return claim_due_investigations(
        worker_id="node-test", engine_version="omega-v1", limit=limit
    )["claims"]


def _read_state(monkeypatch, state):
    monkeypatch.setattr(trajectory_sql, "trajectory_read_state", lambda: state)


def _compacted(monkeypatch, compacted_project_ids):
    """Answer the scope probe from a fixed set; record every scope asked."""
    scopes = []

    def answer(project_ids, *, state=None, probe=None):
        scope = frozenset(str(project_id) for project_id in project_ids)
        scopes.append((scope, state))
        return bool(scope & {str(p) for p in compacted_project_ids})

    monkeypatch.setattr(trajectory_sql, "scope_has_compacted_content", answer)
    return scopes


def _waiting_unclaimed(job):
    job.refresh_from_db()
    attempts = TraceInvestigationAttempt.no_workspace_objects.filter(job=job)
    return job.state == TraceInvestigationJobState.WAITING and not attempts.exists()


def test_not_ready_claims_as_before_without_a_scope_probe(monkeypatch, observe_project):
    _read_state(monkeypatch, TrajectoryReadState.NOT_READY)

    def probe(*args, **kwargs):
        raise AssertionError("NOT_READY must not probe the scope")

    monkeypatch.setattr(trajectory_sql, "scope_has_compacted_content", probe)
    job = _trace_job(observe_project, age_days=1)

    (claim,) = _claim(1)

    assert claim["project_id"] == observe_project.id
    assert claim["trace_id"] == job.trace_id
    job.refresh_from_db()
    assert job.state == TraceInvestigationJobState.RUNNING


@pytest.mark.parametrize(
    "state", [TrajectoryReadState.READY, TrajectoryReadState.KILLED]
)
def test_compacted_project_waits_while_another_project_is_claimed(
    monkeypatch, observe_project, state
):
    _read_state(monkeypatch, state)
    other = _project(observe_project, "Inline project")
    held = _trace_job(observe_project, age_days=2)
    eligible = _trace_job(other, age_days=1)
    scopes = _compacted(monkeypatch, {observe_project.id})

    (claim,) = _claim(1)

    assert claim["project_id"] == other.id
    assert claim["trace_id"] == eligible.trace_id
    assert _waiting_unclaimed(held)
    # Each probe is scoped to the one project whose job it gates.
    assert scopes == [
        (frozenset({str(observe_project.id)}), state),
        (frozenset({str(other.id)}), state),
    ]


def test_held_projects_cannot_fill_the_rotation(monkeypatch, observe_project):
    _read_state(monkeypatch, TrajectoryReadState.READY)
    second = _project(observe_project, "Second compacted project")
    eligible_project = _project(observe_project, "Inline project")
    first_held = _trace_job(observe_project, age_days=3)
    second_held = _trace_job(second, age_days=2)
    eligible = _trace_job(eligible_project, age_days=1)
    _compacted(monkeypatch, {observe_project.id, second.id})

    # limit=1 looks at two projects per pass: both are held this time.
    assert _claim(1) == []
    (claim,) = _claim(1)

    assert claim["project_id"] == eligible_project.id
    assert claim["trace_id"] == eligible.trace_id
    assert _waiting_unclaimed(first_held)
    assert _waiting_unclaimed(second_held)


def test_held_job_is_claimed_once_the_scope_is_readable(monkeypatch, observe_project):
    _read_state(monkeypatch, TrajectoryReadState.READY)
    job = _trace_job(observe_project, age_days=1)
    _compacted(monkeypatch, {observe_project.id})
    assert _claim(1) == []
    assert _waiting_unclaimed(job)

    _read_state(monkeypatch, TrajectoryReadState.NOT_READY)
    (claim,) = _claim(1)

    assert claim["trace_id"] == job.trace_id


def test_scope_probe_error_holds_the_project(monkeypatch, observe_project):
    _read_state(monkeypatch, TrajectoryReadState.READY)
    job = _trace_job(observe_project, age_days=1)
    trajectory_sql.reset_compacted_scope_cache()
    asked = []

    def run(sql, params, names):
        asked.append(params["traj_scope_project_ids"])
        raise ConnectionError("clickhouse unreachable")

    monkeypatch.setattr(
        trajectory_hydration,
        "_default_probe",
        lambda: ReadStateProbe("trace-claim-gate-test", run),
    )

    assert _claim(1) == []
    assert asked == [(str(observe_project.id),)]
    assert _waiting_unclaimed(job)


def test_first_probe_error_holds_the_rest_of_the_pass(monkeypatch, observe_project):
    _read_state(monkeypatch, TrajectoryReadState.READY)
    second = _project(observe_project, "second")
    first_job = _trace_job(observe_project, age_days=2)
    second_job = _trace_job(second, age_days=1)
    trajectory_sql.reset_compacted_scope_cache()
    before = dict(
        TraceScanConfig.no_workspace_objects.values_list(
            "project_id", "omega_last_claimed_at"
        )
    )
    asked = []

    def run(sql, params, names):
        asked.append(params["traj_scope_project_ids"])
        raise ConnectionError("clickhouse unreachable")

    monkeypatch.setattr(
        trajectory_hydration,
        "_default_probe",
        lambda: ReadStateProbe("trace-claim-gate-test", run),
    )

    assert _claim(2) == []
    # One probe for the pass, then every other candidate is held unprobed and
    # no project moves in the rotation.
    assert len(asked) == 1
    after = dict(
        TraceScanConfig.no_workspace_objects.values_list(
            "project_id", "omega_last_claimed_at"
        )
    )
    assert after == before
    assert _waiting_unclaimed(first_job)
    assert _waiting_unclaimed(second_job)


def test_scope_helper_failure_holds_the_project(monkeypatch, observe_project):
    _read_state(monkeypatch, TrajectoryReadState.READY)
    job = _trace_job(observe_project, age_days=1)

    def probe(*args, **kwargs):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(trajectory_sql, "scope_has_compacted_content", probe)

    assert _claim(1) == []
    assert _waiting_unclaimed(job)


def test_unknown_read_state_holds_every_trace_claim(monkeypatch, observe_project):
    def unavailable():
        raise TrajectoryHydrationUnavailable("read_state_probe_failed")

    monkeypatch.setattr(trajectory_sql, "trajectory_read_state", unavailable)
    scopes = _compacted(monkeypatch, set())
    job = _trace_job(observe_project, age_days=1)

    assert _claim(1) == []
    assert scopes == []
    assert _waiting_unclaimed(job)


def test_simulation_job_is_claimed_in_a_compacted_project(monkeypatch, observe_project):
    _read_state(monkeypatch, TrajectoryReadState.READY)
    held = _trace_job(observe_project, age_days=1)
    simulation = _simulation_job(observe_project)
    _compacted(monkeypatch, {observe_project.id})

    # One slot is kept for the due simulation job, one is left for traces.
    (claim,) = _claim(2)

    assert claim["workload_type"] == InvestigationWorkload.SIMULATION_TEST_EXECUTION
    assert claim["project_id"] == observe_project.id
    assert claim["job_id"] == simulation.id
    assert _waiting_unclaimed(held)
