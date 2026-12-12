"""Regressions for environment SDK run counts and test-execution KPI responses."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import (
    CallExecution,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.services.harness_environment import (
    annotate_for_list,
    environment_row,
    environment_run_counts,
)


def _create_harness_job(organization, workspace, **overrides):
    defaults = {
        "organization": organization,
        "workspace": workspace,
        "run_id": uuid.uuid4(),
        "idempotency_key": uuid.uuid4().hex,
        "request_digest": uuid.uuid4().hex,
        "schema_version": "1.6",
        "seed": 1,
        "artifact_level": "standard",
        "max_artifact_bytes": 1024,
        "deadline_at": timezone.now() + timedelta(hours=1),
        "scenario_count": 1,
        "state": HostedHarnessJob.State.COMPLETED,
        "payload": {},
    }
    defaults.update(overrides)
    return HostedHarnessJob.no_workspace_objects.create(**defaults)


@pytest.mark.django_db
def test_sdk_submitted_execution_counts_in_environment_runs_and_matches_last_run(
    organization, workspace
):
    """An SDK-submitted TestExecution without a child HostedHarnessJob increments runs_count."""
    run_test = RunTest.objects.create(
        name="SDK Env RunTest", organization=organization, workspace=workspace
    )
    environment = _create_harness_job(organization, workspace, run_test=run_test)
    sdk_exec = TestExecution.objects.create(
        run_test=run_test,
        status="completed",
    )

    annotated = annotate_for_list(
        HostedHarnessJob.no_workspace_objects.filter(pk=environment.pk)
    ).get()
    assert annotated.last_execution_id == sdk_exec.id
    assert annotated.simulation_run_count == 1
    assert environment_row(annotated)["runs_count"] == 1
    # Unannotated fallback path (used by environment detail) agrees.
    unannotated = HostedHarnessJob.no_workspace_objects.get(pk=environment.pk)
    assert environment_row(unannotated)["runs_count"] == 1
    assert environment_run_counts([environment.pk])[environment.pk] == 1

    # Adding a hosted child run (with its own TestExecution) counts 2 total without double-counting.
    hosted_exec = TestExecution.objects.create(
        run_test=run_test,
        status="completed",
    )
    _create_harness_job(
        organization,
        workspace,
        environment=environment,
        test_execution=hosted_exec,
    )

    annotated2 = annotate_for_list(
        HostedHarnessJob.no_workspace_objects.filter(pk=environment.pk)
    ).get()
    assert annotated2.simulation_run_count == 2
    assert environment_row(annotated2)["runs_count"] == 2
    unannotated2 = HostedHarnessJob.no_workspace_objects.get(pk=environment.pk)
    assert environment_row(unannotated2)["runs_count"] == 2
    assert environment_run_counts([environment.pk])[environment.pk] == 2


@pytest.mark.django_db
def test_run_kpis_endpoint_returns_200_for_unscored_sdk_and_scored_executions(
    auth_client, organization, workspace
):
    """GET test-executions/<id>/kpis/ succeeds for both unscored SDK runs and scored runs."""
    run_test = RunTest.objects.create(
        name="KPI Parity RunTest", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="KPI Scenario",
        organization=organization,
        workspace=workspace,
        description="KPI Scenario",
    )
    unscored = TestExecution.objects.create(
        run_test=run_test,
        status="completed",
    )
    CallExecution.objects.create(
        test_execution=unscored,
        scenario=scenario,
        status="completed",
        call_metadata={"harness_scenario_key": "case-1"},
        eval_outputs={},
    )

    scored = TestExecution.objects.create(
        run_test=run_test,
        status="completed",
    )
    CallExecution.objects.create(
        test_execution=scored,
        scenario=scenario,
        status="completed",
        overall_score=0.9,
        eval_outputs={
            "helpfulness": {
                "name": "Helpfulness",
                "output_type": "score",
                "output": 0.9,
            }
        },
    )

    for execution in (unscored, scored):
        resp = auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/")
        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert body.get("total_calls") == 1
        assert body.get("completed_calls") == 1
