import uuid
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from simulate.models import Scenarios
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from tracer.models.project import Project, ProjectSourceChoices
from tracer.models.trace_investigation import (
    InvestigationWorkload,
    TraceInvestigationJob,
)
from tracer.models.trace_scan import TraceScanConfig
from tracer.services.trace_investigation import claim_due_investigations


@pytest.mark.django_db
@override_settings(ERROR_FEED_OMEGA_PROJECT_CONCURRENCY=2)
def test_large_older_project_backlog_cannot_starve_another_project(observe_project):
    now = timezone.now()
    other = Project.no_workspace_objects.create(
        name="Other Omega project",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    for index, project in enumerate([observe_project, other]):
        TraceScanConfig.no_workspace_objects.create(
            project=project,
            sampling_rate=1.0,
            enabled=True,
            scan_version="omega-v1",
            omega_last_claimed_at=now - timedelta(days=2 - index),
        )
        TraceInvestigationJob.no_workspace_objects.bulk_create(
            [
                TraceInvestigationJob(
                    organization=project.organization,
                    workspace=project.workspace,
                    project=project,
                    trace_id=uuid.uuid4(),
                    root_span_id="0123456789abcdef",
                    root_end_time=now - timedelta(hours=1),
                    not_before=now - timedelta(days=2 - index),
                )
                for _ in range(100 if index == 0 else 1)
            ]
        )

    def claim():
        return claim_due_investigations(
            worker_id="node-test", engine_version="omega-v1", limit=1
        )["claims"]

    first = claim()
    second = claim()
    assert first[0]["project_id"] == observe_project.id
    assert second[0]["project_id"] == other.id
    # Remaining capacity is usable, but the per-project ceiling stays enforced.
    assert claim()[0]["project_id"] == observe_project.id
    assert claim() == []


@pytest.mark.django_db
@override_settings(
    ERROR_FEED_OMEGA_PROJECT_CONCURRENCY=2,
    ERROR_FEED_OMEGA_SIMULATION_CONCURRENCY=5,
)
def test_simulation_claims_before_observe_backlog_and_uses_simulation_concurrency(
    observe_project,
):
    now = timezone.now()
    TraceScanConfig.no_workspace_objects.create(
        project=observe_project,
        sampling_rate=1.0,
        enabled=True,
        scan_version="omega-v1",
        omega_last_claimed_at=now - timedelta(days=1),
    )
    TraceInvestigationJob.no_workspace_objects.bulk_create(
        [
            TraceInvestigationJob(
                organization=observe_project.organization,
                workspace=observe_project.workspace,
                project=observe_project,
                trace_id=uuid.uuid4(),
                root_span_id="0123456789abcdef",
                root_end_time=now - timedelta(hours=1),
                not_before=now - timedelta(hours=1),
            )
            for _ in range(20)
        ]
    )

    run = RunTest.objects.create(
        name="interactive-debug",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run, status=TestExecution.ExecutionStatus.COMPLETED
    )
    sim_project = Project.no_workspace_objects.create(
        name=f"Simulation Debug {execution.id}",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=observe_project.model_type,
        trace_type="experiment",
        source=ProjectSourceChoices.SIMULATOR.value,
        metadata={"simulation_test_execution_id": str(execution.id)},
    )
    scenario = Scenarios.objects.create(
        name="interactive-debug-scenario",
        source="test",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
    )
    for idx in range(6):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            call_summary=f"call {idx}",
        )
        TraceInvestigationJob.no_workspace_objects.create(
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            project=sim_project,
            test_execution=execution,
            call_execution=call,
            workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
            not_before=now,
        )

    # First batch: interactive simulation takes up to its cap (5) ahead of the
    # Observe backlog, while Observe still gets its 1 reserved progress slot.
    first_batch = claim_due_investigations(
        worker_id="node-test", engine_version="omega-v1", limit=6
    )["claims"]
    sim_claims = [
        c
        for c in first_batch
        if c.get("workload_type") == InvestigationWorkload.SIMULATION_TEST_EXECUTION
    ]
    obs_claims = [
        c
        for c in first_batch
        if c.get("workload_type") != InvestigationWorkload.SIMULATION_TEST_EXECUTION
    ]
    assert len(sim_claims) == 5
    assert len(obs_claims) == 1

    # Second batch: simulation project is saturated at 5 (not 2); Observe fills
    # its remaining project concurrency slot (2 total).
    second_batch = claim_due_investigations(
        worker_id="node-test", engine_version="omega-v1", limit=4
    )["claims"]
    assert len(second_batch) == 1
    assert second_batch[0]["project_id"] == observe_project.id
    assert (
        claim_due_investigations(
            worker_id="node-test", engine_version="omega-v1", limit=4
        )["claims"]
        == []
    )


@pytest.mark.django_db
@override_settings(
    ERROR_FEED_OMEGA_PROJECT_CONCURRENCY=2,
    ERROR_FEED_OMEGA_SIMULATION_CONCURRENCY=3,
)
def test_competing_simulation_runs_do_not_starve_each_other(observe_project):
    now = timezone.now()
    projects = []
    for run_idx, job_count in enumerate((10, 4)):
        run = RunTest.objects.create(
            name=f"sim-run-{run_idx}",
            organization=observe_project.organization,
            workspace=observe_project.workspace,
        )
        execution = TestExecution.objects.create(
            run_test=run, status=TestExecution.ExecutionStatus.COMPLETED
        )
        sim_project = Project.no_workspace_objects.create(
            name=f"Simulation Debug {execution.id}",
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            model_type=observe_project.model_type,
            trace_type="experiment",
            source=ProjectSourceChoices.SIMULATOR.value,
            metadata={"simulation_test_execution_id": str(execution.id)},
        )
        projects.append(sim_project)
        scenario = Scenarios.objects.create(
            name=f"sim-run-{run_idx}-scenario",
            source="test",
            organization=observe_project.organization,
            workspace=observe_project.workspace,
        )
        for idx in range(job_count):
            call = CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                status=CallExecution.CallStatus.COMPLETED,
                call_summary=f"run-{run_idx}-call-{idx}",
            )
            TraceInvestigationJob.no_workspace_objects.create(
                organization=observe_project.organization,
                workspace=observe_project.workspace,
                project=sim_project,
                test_execution=execution,
                call_execution=call,
                workload_type=InvestigationWorkload.SIMULATION_TEST_EXECUTION,
                not_before=now - timedelta(seconds=10 - run_idx),
            )

    # First run has 10 waiting jobs but cap 3; in one limit=6 claim call, run 1
    # must take 3 slots and run 2 must take the remaining 3 without starvation.
    claims = claim_due_investigations(
        worker_id="node-test", engine_version="omega-v1", limit=6
    )["claims"]
    by_project = [c["project_id"] for c in claims]
    assert by_project.count(projects[0].id) == 3
    assert by_project.count(projects[1].id) == 3
