"""Debug failures' rule, read for real: it stops a new diagnosis, not one already made,
and the calls of a run that completed, failed or was cancelled are read alike.

This module does not use the ``_debug_failures_readable`` stub.
"""

import pytest
from django.utils import timezone

from simulate.models import Scenarios
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from tracer.models.project import Project, ProjectSourceChoices
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationJob,
    TraceInvestigationJobState,
)
from tracer.services.project_deletion import soft_delete_projects
from tracer.services.simulation_investigation import (
    SimulationInvestigationConflict,
    _project_for_execution,
    ensure_simulation_investigation,
    simulation_evidence_page,
)
from tracer.services.trace_investigation import (
    canonical_wire_result_digest,
    claim_due_investigations,
    publish_investigation,
)
from tracer.tests.test_simulation_investigation import (
    _failure_result,
    _unreadable_result,
)

pytestmark = pytest.mark.django_db


def _small_run(organization, workspace, calls=5):
    """A finished run of `calls` connected calls, none failing: the rule blocks it."""
    run = RunTest.objects.create(
        name="Small", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run, status=TestExecution.ExecutionStatus.COMPLETED
    )
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    for _ in range(calls):
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            status=CallExecution.CallStatus.COMPLETED,
            duration_seconds=30,
        )
    return execution


def _run_where_nothing_failed(organization, workspace):
    """A finished run of 15 connected calls, none failing: the rule blocks it."""
    return _small_run(organization, workspace, calls=15)


def _diagnosed_before_the_rule(execution):
    """The run's jobs as a diagnosis made before the rule left them."""
    project = _project_for_execution(execution)
    for call in CallExecution.objects.filter(test_execution=execution):
        TraceInvestigationJob.objects.create(
            project=project,
            test_execution=execution,
            call_execution=call,
            organization_id=execution.run_test.organization_id,
            workspace_id=execution.run_test.workspace_id,
            workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
            not_before=timezone.now(),
        )


def _jobs(execution):
    return {
        job.id: (job.generation, job.state)
        for job in TraceInvestigationJob.no_workspace_objects.filter(
            test_execution=execution
        )
    }


def _url(execution):
    return f"/simulate/test-executions/{execution.id}/debug-analysis/"


def test_a_small_run_with_no_diagnosis_is_refused(auth_client, organization, workspace):
    execution = _small_run(organization, workspace)

    with pytest.raises(SimulationInvestigationConflict) as refused:
        ensure_simulation_investigation(execution)
    response = auth_client.post(_url(execution))

    assert refused.value.code == "investigation_too_few_calls"
    assert response.status_code == 409
    assert response.json()["code"] == "investigation_too_few_calls"
    assert _jobs(execution) == {}


def test_a_conflict_outside_the_rule_is_not_read_as_a_run_in_progress(
    auth_client, organization, workspace
):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    # The run's diagnosis project is scoped to another run.
    Project.objects.create(
        organization=organization,
        workspace=workspace,
        name=f"Simulation Debug {execution.id}",
        trace_type="experiment",
        model_type="Numeric",
        source=ProjectSourceChoices.SIMULATOR.value,
        metadata={"simulation_test_execution_id": "another run"},
    )

    response = auth_client.post(_url(execution))

    assert response.status_code == 409
    assert response.json()["code"] == "conflict"
    assert _jobs(execution) == {}


def _read_every_call(*, expected_summary=None):
    """Plays the worker: claims each due call, reads its evidence, and publishes a
    report finding one failure. Returns the calls the evidence pages served."""
    served = set()
    # A project's claims are capped, so read the calls until none is due.
    while claims := claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=5
    )["claims"]:
        for claim in claims:
            page = simulation_evidence_page(
                attempt_id=claim["attempt_id"],
                lease_token=claim["lease_token"],
                cursor=0,
            )
            served.update(call["call_execution_id"] for call in page["calls"])
            job = TraceInvestigationJob.no_workspace_objects.get(id=claim["job_id"])
            result = _failure_result(claim, job.call_execution)
            if expected_summary:
                assert page["calls"][0]["call_summary"] == expected_summary
                result["findings"][0]["statement"] = expected_summary
                result["result_digest"] = canonical_wire_result_digest(result)
            publish_investigation(
                idempotency_key=str(claim["attempt_id"]),
                lease_token=claim["lease_token"],
                result=result,
                wire_result_digest=result["result_digest"],
            )
    return served


def _eligible_run(organization, workspace, status):
    """A run the counts let through, 14 completed calls and one failed, in `status`.
    A cancel also closed one call before it connected."""
    execution = _small_run(organization, workspace, calls=14)
    scenario = execution.calls.first().scenario
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        status=CallExecution.CallStatus.FAILED,
        duration_seconds=30,
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        status=CallExecution.CallStatus.CANCELLED,
        duration_seconds=0,
    )
    execution.status = status
    execution.save(update_fields=["status"])
    return execution


def test_a_diagnosis_made_before_the_rule_stays_openable(
    auth_client, organization, workspace
):
    execution = _small_run(organization, workspace)
    _diagnosed_before_the_rule(execution)
    _read_every_call()
    before = _jobs(execution)
    assert {state for _, state in before.values()} == {
        TraceInvestigationJobState.COMPLETED
    }

    ensure_simulation_investigation(execution)
    response = auth_client.post(_url(execution))

    assert response.status_code == 202
    assert response.json()["status"] == "completed"
    assert response.json()["findings"]
    assert _jobs(execution) == before


@pytest.mark.parametrize(
    ("run", "code"),
    [
        (_small_run, "investigation_too_few_calls"),
        (_run_where_nothing_failed, "investigation_nothing_failed"),
    ],
    ids=["too_few_calls", "nothing_failed"],
)
def test_a_blocked_runs_unread_diagnosis_is_refused(
    auth_client, organization, workspace, run, code
):
    execution = run(organization, workspace)
    _diagnosed_before_the_rule(execution)
    TraceInvestigationJob.no_workspace_objects.filter(test_execution=execution).update(
        state=TraceInvestigationJobState.CANCELLED
    )
    before = _jobs(execution)

    response = auth_client.post(_url(execution))

    # Nothing in it was read, and a read again would be new spend.
    assert response.status_code == 409
    assert response.json()["code"] == code
    assert _jobs(execution) == before


@pytest.mark.parametrize(
    "status",
    [TestExecution.ExecutionStatus.CANCELLED, TestExecution.ExecutionStatus.FAILED],
)
def test_a_stopped_runs_calls_are_read_to_a_diagnosis(
    auth_client, organization, workspace, status
):
    execution = _eligible_run(organization, workspace, status)
    never_connected = execution.calls.get(status=CallExecution.CallStatus.CANCELLED)
    connected = {
        str(call_id)
        for call_id in execution.calls.exclude(id=never_connected.id).values_list(
            "id", flat=True
        )
    }

    started = auth_client.post(_url(execution))
    served = _read_every_call()
    diagnosis = auth_client.get(_url(execution)).json()

    assert started.status_code == 202
    # A call that never connected has nothing to read, so it costs no read.
    assert not TraceInvestigationJob.no_workspace_objects.filter(
        call_execution=never_connected
    ).exists()
    assert served == connected
    # The diagnosis does not wait on it: every call that has a read is read.
    assert diagnosis["status"] == "completed"
    assert diagnosis["report"]["coverage"]["observed_call_count"] == len(connected)
    assert diagnosis["report"]["coverage"]["read_complete"] is True
    # Nothing was read of it, and nothing failed reading it.
    assert str(never_connected.id) not in diagnosis["summary"]["unanalyzed_call_ids"]
    assert diagnosis["findings"]


_VOICE = CallExecution.SimulationCallType.VOICE
_TEXT = CallExecution.SimulationCallType.TEXT
_CANCELLED = CallExecution.CallStatus.CANCELLED


@pytest.mark.parametrize(
    ("call_type", "call_status", "duration", "read"),
    [
        # A call a cancel closed before it started keeps no duration.
        (_VOICE, _CANCELLED, None, False),
        # A chat connected only when it completed.
        (_TEXT, _CANCELLED, None, False),
        (_VOICE, _CANCELLED, 12, True),
        (_VOICE, CallExecution.CallStatus.FAILED, 0, True),
    ],
    ids=[
        "cancelled_before_it_started",
        "cancelled_chat",
        "cancelled_after_it_connected",
        "failed_before_it_connected",
    ],
)
def test_which_calls_of_a_stopped_run_are_read(
    auth_client, organization, workspace, call_type, call_status, duration, read
):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.CANCELLED
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=execution.calls.first().scenario,
        simulation_call_type=call_type,
        status=call_status,
        duration_seconds=duration,
    )

    auth_client.post(_url(execution))

    assert (
        TraceInvestigationJob.no_workspace_objects.filter(call_execution=call).exists()
        is read
    )


@pytest.mark.parametrize(
    "status",
    [TestExecution.ExecutionStatus.RUNNING, TestExecution.ExecutionStatus.CANCELLED],
)
def test_a_diagnosis_stays_readable_whatever_the_run_does_next(
    auth_client, organization, workspace, status
):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    auth_client.post(_url(execution))
    _read_every_call()
    before = _jobs(execution)
    TestExecution.objects.filter(id=execution.id).update(status=status)
    if status == TestExecution.ExecutionStatus.RUNNING:
        # A rerun puts one of its calls back in flight.
        CallExecution.objects.filter(id=execution.calls.first().id).update(
            status=CallExecution.CallStatus.ONGOING
        )

    read = auth_client.get(_url(execution))
    asked_again = auth_client.post(_url(execution))

    assert read.json()["status"] == "completed"
    assert read.json()["findings"]
    assert asked_again.status_code == 202
    assert asked_again.json()["status"] == "completed"
    assert _jobs(execution) == before


@pytest.mark.parametrize(
    "duration", [None, 12], ids=["never_connected", "cut_off_after_it_connected"]
)
def test_a_stopped_runs_diagnosis_measures_no_cancelled_call(
    auth_client, organization, workspace, duration
):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.CANCELLED
    )
    cancelled = CallExecution.objects.create(
        test_execution=execution,
        scenario=execution.calls.first().scenario,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        status=CallExecution.CallStatus.CANCELLED,
        duration_seconds=duration,
    )
    failed = execution.calls.get(status=CallExecution.CallStatus.FAILED)

    auth_client.post(_url(execution))
    _read_every_call()
    summary = auth_client.get(_url(execution)).json()["summary"]

    # The 14 completed calls. The failed call errored, and a cancelled call is
    # never graded, so neither is measured.
    assert summary["measured_call_count"] == 14
    assert summary["excluded_call_ids"] == [str(failed.id)]
    assert str(cancelled.id) not in summary["unanalyzed_call_ids"]


def test_a_renamed_debug_project_does_not_read_the_run_twice(
    auth_client, organization, workspace
):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    auth_client.post(_url(execution))
    _read_every_call()
    before = _jobs(execution)
    project = Project.objects.get(name=f"Simulation Debug {execution.id}")
    # One call's read ended unread, so asking again reads that call once more.
    retried = next(iter(before))
    TraceInvestigationJob.no_workspace_objects.filter(id=retried).update(
        state=TraceInvestigationJobState.CANCELLED
    )
    Project.objects.filter(id=project.id).update(name="Renamed")

    asked_again = auth_client.post(_url(execution))
    _read_every_call()
    diagnosis = auth_client.get(_url(execution)).json()

    assert asked_again.status_code == 202
    after = _jobs(execution)
    assert after.keys() == before.keys()
    assert after[retried] == (
        before[retried][0] + 1,
        TraceInvestigationJobState.COMPLETED,
    )
    runs_projects = Project.all_objects.filter(
        metadata__simulation_test_execution_id=str(execution.id)
    )
    assert list(runs_projects.values_list("id", flat=True)) == [project.id]
    assert diagnosis["status"] == "completed"
    # Each read call finds one failure, and each call counts once.
    assert len(diagnosis["findings"]) == len(before)
    assert len({finding["id"] for finding in diagnosis["findings"]}) == len(before)
    assert diagnosis["report"]["coverage"]["observed_call_count"] == len(before)


def test_a_deleted_debug_project_gets_no_new_read(auth_client, organization, workspace):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    auth_client.post(_url(execution))
    _read_every_call()
    project = Project.objects.get(name=f"Simulation Debug {execution.id}")
    # One call's read ended unread. A read again would land in the deleted
    # project, whose reports never group.
    TraceInvestigationJob.no_workspace_objects.filter(
        id=next(iter(_jobs(execution)))
    ).update(state=TraceInvestigationJobState.CANCELLED)
    before = _jobs(execution)
    soft_delete_projects(Project.objects.filter(id=project.id), "experiment")

    asked_again = auth_client.post(_url(execution))
    served = _read_every_call()
    diagnosis = auth_client.get(_url(execution)).json()

    assert asked_again.status_code == 202
    assert served == set()
    assert _jobs(execution) == before
    runs_projects = Project.all_objects.filter(
        metadata__simulation_test_execution_id=str(execution.id)
    )
    assert list(runs_projects.values_list("id", flat=True)) == [project.id]
    # The diagnosis it holds stays readable, each call counted once.
    assert diagnosis["status"] == "completed"
    assert len(diagnosis["findings"]) == len(before)


def test_a_deleted_debug_project_with_nothing_read_is_refused(
    auth_client, organization, workspace
):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    auth_client.post(_url(execution))
    TraceInvestigationJob.no_workspace_objects.filter(test_execution=execution).update(
        state=TraceInvestigationJobState.CANCELLED
    )
    before = _jobs(execution)
    soft_delete_projects(
        Project.objects.filter(name=f"Simulation Debug {execution.id}"), "experiment"
    )

    response = auth_client.post(_url(execution))

    assert response.status_code == 409
    assert response.json()["code"] == "conflict"
    assert _jobs(execution) == before


def test_a_failed_read_is_not_read_again_into_a_deleted_debug_project(
    auth_client, organization, workspace
):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    auth_client.post(_url(execution))
    claim = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"][0]
    # The project is deleted while the call is read, and the read fails.
    soft_delete_projects(Project.objects.filter(id=claim["project_id"]), "experiment")
    job = TraceInvestigationJob.no_workspace_objects.get(id=claim["job_id"])
    result = _unreadable_result(claim, job.call_execution)

    publish_investigation(
        idempotency_key=str(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        result=result,
        wire_result_digest=result["result_digest"],
    )

    job.refresh_from_db()
    assert (job.state, job.generation) == (TraceInvestigationJobState.COMPLETED, 1)


def test_a_copy_that_read_the_calls_is_shown_over_an_original_that_did_not(
    auth_client, organization, workspace
):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    auth_client.post(_url(execution))
    # The original's reads all ended unread, and it was renamed.
    original = Project.objects.get(name=f"Simulation Debug {execution.id}")
    TraceInvestigationJob.no_workspace_objects.filter(project=original).update(
        state=TraceInvestigationJobState.CANCELLED
    )
    Project.objects.filter(id=original.id).update(name="Renamed")
    # An older build then made a copy for the run and read every call there.
    copy = Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Simulation Debug copy",
        trace_type="experiment",
        model_type="Numeric",
        source=ProjectSourceChoices.SIMULATOR.value,
        metadata={"simulation_test_execution_id": str(execution.id)},
    )
    read = execution.calls.exclude(status=CallExecution.CallStatus.CANCELLED)
    for call in read:
        TraceInvestigationJob.objects.create(
            project=copy,
            test_execution=execution,
            call_execution=call,
            organization_id=organization.id,
            workspace_id=workspace.id,
            workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
            not_before=timezone.now(),
        )
    _read_every_call()
    before = _jobs(execution)

    diagnosis = auth_client.get(_url(execution)).json()
    asked_again = auth_client.post(_url(execution))

    assert diagnosis["status"] == "completed"
    assert len(diagnosis["findings"]) == read.count()
    assert diagnosis["report"]["coverage"]["observed_call_count"] == read.count()
    # Every call is read in the copy, so none is read again.
    assert asked_again.status_code == 202
    assert _jobs(execution) == before


def test_a_copy_of_the_debug_project_does_not_count_a_call_twice(
    auth_client, organization, workspace
):
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    auth_client.post(_url(execution))
    _read_every_call()
    read = len(_jobs(execution))
    # A copy made for the run after its project was renamed, with a second,
    # unread job for each of its calls.
    copy = Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Simulation Debug copy",
        trace_type="experiment",
        model_type="Numeric",
        source=ProjectSourceChoices.SIMULATOR.value,
        metadata={"simulation_test_execution_id": str(execution.id)},
    )
    for call in execution.calls.exclude(status=CallExecution.CallStatus.CANCELLED):
        TraceInvestigationJob.objects.create(
            project=copy,
            test_execution=execution,
            call_execution=call,
            organization_id=organization.id,
            workspace_id=workspace.id,
            workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
            not_before=timezone.now(),
        )

    diagnosis = auth_client.get(_url(execution)).json()

    assert diagnosis["status"] == "completed"
    assert len(diagnosis["findings"]) == read
    assert diagnosis["report"]["coverage"]["observed_call_count"] == read
    assert diagnosis["report"]["coverage"]["read_complete"] is True


@pytest.mark.parametrize("count", [1, 2])
def test_call_rerun_refreshes_only_replaced_evidence(
    auth_client, organization, workspace, count
):
    from simulate.models import AgentDefinition
    from simulate.services.call_rerun import clear_call_for_rerun
    from simulate.views.run_test import TestExecutionRerunView

    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    execution.agent_definition = AgentDefinition.objects.create(
        agent_name="Refund agent",
        organization=organization,
        workspace=workspace,
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        languages=["en"],
    )
    execution.save(update_fields=["agent_definition"])
    execution.calls.update(phone_number="+1234567890")
    url = _url(execution)
    assert auth_client.post(url).status_code == 202
    _read_every_call()
    assert auth_client.get(url).json()["findings"]
    calls = list(
        execution.calls.filter(status=CallExecution.CallStatus.COMPLETED)[:count]
    )
    ids = {str(call.id) for call in calls}
    jobs = TraceInvestigationJob.objects.filter(call_execution_id__in=ids)
    reports = [job.current_report for job in jobs]
    if count == 1:
        clear_call_for_rerun(calls[0], clear_metadata=False)
    else:
        _, errors = TestExecutionRerunView()._prepare_call_executions_for_rerun_bulk(
            calls, "call_and_eval"
        )
        assert not errors
    CallExecution.objects.filter(id__in=ids).update(
        status=CallExecution.CallStatus.COMPLETED,
        duration_seconds=42,
        call_summary="New refund error",
    )
    before = _jobs(execution)
    read = auth_client.get(url).json()
    assert read["status"] == "not_requested"
    assert read["findings"] == []
    assert read["cost"]["calls_count"] == count
    assert _jobs(execution) == before
    assert auth_client.post(url).json()["status"] == "pending"
    pending = _jobs(execution)
    assert auth_client.post(url).json()["status"] == "pending"
    assert _jobs(execution) == pending
    assert _read_every_call(expected_summary="New refund error") == ids
    refreshed = auth_client.get(url).json()
    assert refreshed["status"] == "completed"
    assert (
        sum(row["statement"] == "New refund error" for row in refreshed["findings"])
        == count
    )
    for report in reports:
        report.refresh_from_db()
        assert not report.is_current
        assert report.job.current_report_id != report.id


def test_call_rerun_fences_a_late_publication(auth_client, organization, workspace):
    from simulate.services.call_rerun import clear_call_for_rerun

    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    url = _url(execution)
    assert auth_client.post(url).status_code == 202
    claim = claim_due_investigations(
        worker_id="late", engine_version="omega-v1", limit=1
    )["claims"][0]
    job = TraceInvestigationJob.objects.get(id=claim["job_id"])
    call = job.call_execution
    old = _failure_result(claim, call)
    clear_call_for_rerun(call, clear_metadata=False)
    assert auth_client.post(url).status_code == 409
    CallExecution.objects.filter(id=call.id).update(
        status=CallExecution.CallStatus.FAILED, duration_seconds=42
    )
    with pytest.raises(SimulationInvestigationConflict, match="not active"):
        simulation_evidence_page(
            attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
        )
    publish_investigation(
        idempotency_key=str(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        result=old,
        wire_result_digest=old["result_digest"],
    )
    job.refresh_from_db()
    assert job.current_report_id is None
    assert job.state == TraceInvestigationJobState.CANCELLED
    assert auth_client.get(url).json()["status"] == "not_requested"
    assert auth_client.post(url).json()["status"] == "pending"
    assert str(call.id) in _read_every_call()
    assert auth_client.get(url).json()["status"] == "completed"


def test_eval_only_keeps_the_same_attempt_and_diagnosis(
    auth_client, organization, workspace
):
    from simulate.services.call_rerun import stage_eval_only_calls_locked
    from simulate.services.eval_result_store import Replacement

    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    url = _url(execution)
    assert auth_client.post(url).status_code == 202
    _read_every_call()
    before = auth_client.get(url).json()["findings"]
    jobs = _jobs(execution)
    execution = TestExecution.objects.select_for_update().get(pk=execution.pk)
    call = execution.calls.filter(status=CallExecution.CallStatus.COMPLETED).first()
    ids, errors, _ = stage_eval_only_calls_locked(
        [call], rerun_eval_ids=[], replacement=Replacement.new()
    )
    assert not errors and ids == [str(call.pk)]
    assert before and auth_client.get(url).json()["findings"] == before
    assert _jobs(execution) == jobs


def test_start_check_uses_force_primary_and_exists_and_one_call_set(
    organization, workspace, monkeypatch
):
    from contextlib import contextmanager

    import tfc.routers
    from tracer.services import simulation_investigation

    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    entered = []
    seen_call_ids = []

    @contextmanager
    def _track_primary():
        entered.append(True)
        yield

    orig_refusal = simulation_investigation.debug_failures_refusal

    def _spy_refusal(exc, *, call_ids=None):
        assert entered, "debug_failures_refusal must run inside force_primary()"
        seen_call_ids.append(call_ids)
        return orig_refusal(exc, call_ids=call_ids)

    monkeypatch.setattr(tfc.routers, "force_primary", _track_primary)
    monkeypatch.setattr(
        simulation_investigation, "debug_failures_refusal", _spy_refusal
    )
    # _has_failing_call uses .exists(), so failing_call_count should not be called.
    jobs = ensure_simulation_investigation(execution)
    assert entered == [True]
    assert len(seen_call_ids) == 1
    assert seen_call_ids[0] is not None
    assert {job.call_execution_id for job in jobs} <= set(seen_call_ids[0])


def test_run_results_v3_avoids_per_request_connected_call_recount(
    auth_client, organization, workspace, monkeypatch
):
    from django.core.cache import cache

    from simulate.views import run_results_v3

    cache.clear()
    execution = _eligible_run(
        organization, workspace, TestExecution.ExecutionStatus.COMPLETED
    )
    calls = []
    orig = run_results_v3.connected_call_count

    def _spy(exc):
        calls.append(exc.id)
        return orig(exc)

    monkeypatch.setattr(run_results_v3, "connected_call_count", _spy)
    url = f"/simulate/v3/test-executions/{execution.id}/calls/"
    first = auth_client.get(url)
    second = auth_client.get(url)
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["execution"]["connected_calls"] >= 15
    assert (
        second.json()["execution"]["connected_calls"]
        == first.json()["execution"]["connected_calls"]
    )
    assert calls == [execution.id]
