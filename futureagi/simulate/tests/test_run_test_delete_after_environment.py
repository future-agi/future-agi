"""Deleting a run test that an environment used to own.

The environment's run jobs share its run test and outlive the environment, so
only the authored environment itself may block the delete.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessJob, RunTest
from simulate.tests import test_harness_environment_evals as env_evals

environment = env_evals.environment
env_client = env_evals.env_client

DELETE_ROUTES = ["/simulate/run-tests/{id}/", "/simulate/run-tests/{id}/delete/"]


def _child_run_job(parent):
    """A live run job of ``parent``, sharing its run test."""
    return HostedHarnessJob.no_workspace_objects.create(
        organization=parent.organization,
        workspace=parent.workspace,
        environment=parent,
        run_id=uuid.uuid4(),
        idempotency_key=f"child-run-{uuid.uuid4()}",
        request_digest=f"sha256:{'0' * 64}",
        schema_version="1.4",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=parent.run_test,
    )


def _delete(client, route, run_test_id, workspace):
    return client.delete(
        route.format(id=run_test_id), HTTP_X_WORKSPACE_ID=str(workspace.id)
    )


@pytest.mark.django_db
@pytest.mark.parametrize("route", DELETE_ROUTES)
def test_live_environment_blocks_run_test_delete(
    route, environment, env_client, workspace
):
    _child_run_job(environment)

    response = _delete(env_client, route, environment.run_test_id, workspace)

    assert response.status_code == 409
    assert RunTest.objects.filter(id=environment.run_test_id, deleted=False).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("route", DELETE_ROUTES)
def test_deleted_environment_with_live_run_job_allows_run_test_delete(
    route, environment, env_client, workspace
):
    _child_run_job(environment)
    # What deleting an environment does: the parent is hidden, its run jobs stay.
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        deleted=True, deleted_at=timezone.now()
    )

    response = _delete(env_client, route, environment.run_test_id, workspace)

    assert response.status_code == 200
    assert RunTest.all_objects.get(id=environment.run_test_id).deleted is True
