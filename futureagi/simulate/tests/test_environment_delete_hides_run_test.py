"""Deleting an environment hides its run test and runs in Simulate."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    HostedHarnessJob,
    RunTest,
)
from simulate.models.test_execution import TestExecution as TestExecutionModel
from simulate.services.hosted_harness import (
    DELETE_CANCEL_REASON,
    delete_environment,
    finish_deferred_delete,
)

pytestmark = pytest.mark.django_db

CANCEL = "simulate.temporal.client.cancel_hosted_harness_gateway_workflow"


@pytest.fixture
def agent_definition(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Env Delete Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def run_test(organization, workspace, agent_definition):
    return RunTest.objects.create(
        name="Env Delete Run Test",
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
    )


@pytest.fixture
def execution(run_test, agent_definition):
    return TestExecutionModel.objects.create(
        run_test=run_test,
        status=TestExecutionModel.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        agent_definition=agent_definition,
    )


def _job(run_test, state, **fields):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=run_test.organization,
        workspace=run_test.workspace,
        run_id=uuid4(),
        idempotency_key=f"env-delete-{uuid4()}",
        request_digest=f"sha256:{'0' * 64}",
        schema_version="1.4",
        payload={},
        state=state,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=run_test,
        **fields,
    )


def _listed(auth_client, run_test):
    response = auth_client.get("/simulate/run-tests/?page=1&limit=25")
    assert response.status_code == 200, response.content
    return str(run_test.id) in {row["id"] for row in response.json()["results"]}


def _results_status(auth_client, execution):
    return auth_client.get(f"/simulate/v3/test-executions/{execution.id}/calls/")


def test_a_deleted_environments_run_test_and_runs_are_hidden(
    auth_client, run_test, execution
):
    environment = _job(run_test, HostedHarnessJob.State.COMPLETED)
    assert _listed(auth_client, run_test)
    assert _results_status(auth_client, execution).status_code == 200

    with patch(CANCEL):
        delete_environment(environment)

    assert RunTest.all_objects.get(id=run_test.id).deleted
    assert not _listed(auth_client, run_test)
    assert _results_status(auth_client, execution).status_code == 404


def test_an_environment_deleted_while_it_ran_hides_them_once_it_ends(
    auth_client, run_test, execution
):
    environment = _job(
        run_test,
        HostedHarnessJob.State.CANCELED,
        cancel_reason=DELETE_CANCEL_REASON,
    )
    assert _listed(auth_client, run_test)

    fields = finish_deferred_delete(environment)
    environment.save(update_fields=[*fields, "updated_at"])

    assert fields == ["deleted", "deleted_at"]
    assert not _listed(auth_client, run_test)
    assert _results_status(auth_client, execution).status_code == 404


def test_a_run_ending_after_its_environment_was_deleted_leaves_the_shared_run_test(
    auth_client, run_test, execution
):
    environment = _job(run_test, HostedHarnessJob.State.COMPLETED)
    run = _job(
        run_test,
        HostedHarnessJob.State.CANCELED,
        cancel_reason=DELETE_CANCEL_REASON,
        environment=environment,
    )

    finish_deferred_delete(run)

    assert not RunTest.all_objects.get(id=run_test.id).deleted
    assert _listed(auth_client, run_test)
