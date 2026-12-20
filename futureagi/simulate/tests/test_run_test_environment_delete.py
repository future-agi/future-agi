"""An environment's run test can't be deleted, and a deleted one takes no new Runs."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    HostedHarnessJob,
    RunTest,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_selected_harness_run,
)


@pytest.fixture
def run_test(db, organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Env Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    return RunTest.objects.create(
        name="Environment run test",
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
    )


@pytest.fixture
def eval_config(db, organization, workspace, run_test):
    template = EvalTemplate.objects.create(
        name="env_delete_template",
        description="Template for the environment delete tests",
        organization=organization,
        workspace=workspace,
        config={"output": "Pass/Fail"},
    )
    return SimulateEvalConfig.objects.create(
        name="env_delete_config", eval_template=template, run_test=run_test
    )


@pytest.fixture
def environment(db, organization, workspace, run_test):
    return HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        request_digest="sha256:" + "0" * 64,
        schema_version="1",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
    )


@pytest.mark.parametrize("suffix", ["delete/", ""])
def test_an_environment_s_run_test_is_not_deleted(
    auth_client, environment, run_test, eval_config, suffix
):
    response = auth_client.delete(f"/simulate/run-tests/{run_test.id}/{suffix}")

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    run_test.refresh_from_db()
    eval_config.refresh_from_db()
    assert run_test.deleted is False
    assert eval_config.deleted is False


@pytest.mark.parametrize("suffix", ["delete/", ""])
def test_a_run_test_no_environment_owns_is_still_deleted(
    auth_client, run_test, eval_config, suffix
):
    response = auth_client.delete(f"/simulate/run-tests/{run_test.id}/{suffix}")

    assert response.status_code == status.HTTP_200_OK, response.content
    eval_config.refresh_from_db()
    assert eval_config.deleted is True


def test_a_deleted_run_test_takes_no_new_run(environment, run_test):
    RunTest.objects.filter(id=run_test.id).update(deleted=True)
    environment = HostedHarnessJob.no_workspace_objects.get(id=environment.id)

    with pytest.raises(HostedHarnessError) as refused:
        create_selected_harness_run(
            environment,
            scenario_keys=["a"],
            trials=1,
            idempotency_key="after-delete",
        )

    assert (refused.value.code, refused.value.status_code) == (
        "environment_not_ready",
        409,
    )
    assert not TestExecution.objects.filter(run_test_id=run_test.id).exists()
