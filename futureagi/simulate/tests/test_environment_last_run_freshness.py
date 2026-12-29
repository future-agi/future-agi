"""Tests for environment list last_run stop/status_reason and last_completed_run (TH-16858 A)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.models import HostedHarnessJob, TestExecution
from simulate.tests.test_agent_overview_api import (
    ENVIRONMENTS,
    _agent,
    _environment,
    _execution,
    _job,
    _receipts,
)

pytestmark = pytest.mark.django_db


def test_environment_list_preserves_last_completed_run_when_latest_is_stopping_and_cancelled(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "FreshnessAgent")
    env = _environment(agent, 1)

    completed_exec = _execution(
        env.run_test,
        10,
        status=TestExecution.ExecutionStatus.COMPLETED,
        completed_at=timezone.now() - timedelta(minutes=10),
    )
    completed_job = _job(
        env.run_test, minutes=10, environment=env, execution=completed_exec
    )
    _receipts(completed_job, "passed", "failed")

    stopping_exec = _execution(
        env.run_test,
        20,
        status=TestExecution.ExecutionStatus.CANCELLING,
    )
    stopping_job = _job(
        env.run_test, minutes=20, environment=env, execution=stopping_exec
    )
    HostedHarnessJob.no_workspace_objects.filter(id=stopping_job.id).update(
        state=HostedHarnessJob.State.CLEANING_UP,
        cancel_requested_at=timezone.now(),
        cancel_reason=USER_CANCELED,
    )

    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
    response = auth_client.get(ENVIRONMENTS, **headers)
    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["id"]: row for row in response.json()["results"]}
    row = rows[str(env.id)]

    last_run = row["last_run"]
    assert last_run["test_execution_id"] == str(stopping_exec.id)
    assert last_run["run_number"] == 2
    assert last_run["status"] == TestExecution.ExecutionStatus.CANCELLING
    assert last_run["graded_pass_rate"] is None
    assert last_run["stop"] is not None
    assert last_run["stop"]["status"] == "requested"
    assert last_run["status_reason"] is None

    last_completed = row["last_completed_run"]
    assert last_completed is not None
    assert last_completed["test_execution_id"] == str(completed_exec.id)
    assert last_completed["run_number"] == 1
    assert last_completed["status"] == TestExecution.ExecutionStatus.COMPLETED
    assert last_completed["graded_pass_rate"] == 50.0
    assert last_completed["stop"] is None

    # Once stop finishes and Run 2 is cancelled, last_run reflects confirmed stop + status_reason,
    # while last_completed_run still preserves Run 1's 50% pass rate.
    now = timezone.now()
    TestExecution.objects.filter(id=stopping_exec.id).update(
        status=TestExecution.ExecutionStatus.CANCELLED,
        completed_at=now,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=stopping_job.id).update(
        state=HostedHarnessJob.State.CANCELED,
        cancel_confirmed_at=now,
        cancel_confirmed_by=HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT,
        terminal_at=now,
    )

    after = auth_client.get(ENVIRONMENTS, **headers).json()["results"]
    row_after = {r["id"]: r for r in after}[str(env.id)]
    assert row_after["last_run"]["status"] == TestExecution.ExecutionStatus.CANCELLED
    assert row_after["last_run"]["stop"]["status"] == "confirmed"
    assert row_after["last_run"]["status_reason"] == "stopped"
    assert row_after["last_run"]["graded_pass_rate"] is None
    assert row_after["last_completed_run"]["test_execution_id"] == str(
        completed_exec.id
    )
    assert row_after["last_completed_run"]["run_number"] == 1
    assert row_after["last_completed_run"]["graded_pass_rate"] == 50.0


def test_environment_list_first_run_cancelled_has_null_last_completed_run(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, "FirstRunCancelled")
    env = _environment(agent, 1)
    cancelled_exec = _execution(
        env.run_test,
        10,
        status=TestExecution.ExecutionStatus.CANCELLED,
        completed_at=timezone.now(),
    )
    cancelled_job = _job(
        env.run_test, minutes=10, environment=env, execution=cancelled_exec
    )
    now = timezone.now()
    HostedHarnessJob.no_workspace_objects.filter(id=cancelled_job.id).update(
        state=HostedHarnessJob.State.CANCELED,
        cancel_requested_at=now - timedelta(seconds=5),
        cancel_confirmed_at=now,
        cancel_confirmed_by=HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT,
        cancel_reason=USER_CANCELED,
        terminal_at=now,
    )

    response = auth_client.get(ENVIRONMENTS, HTTP_X_WORKSPACE_ID=str(workspace.id))
    assert response.status_code == status.HTTP_200_OK, response.content
    row = {r["id"]: r for r in response.json()["results"]}[str(env.id)]
    assert row["last_run"]["status"] == TestExecution.ExecutionStatus.CANCELLED
    assert row["last_run"]["stop"]["status"] == "confirmed"
    assert row["last_run"]["status_reason"] == "stopped"
    assert row["last_completed_run"] is None


def test_environment_list_last_completed_run_constant_query_count(
    auth_client, organization, workspace
):
    agent = _agent(organization, workspace, f"ConstQuery-{uuid.uuid4().hex[:6]}")
    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}

    def _add_env_with_completed_and_cancelled(base_minutes: int):
        env = _environment(agent, base_minutes)
        done = _execution(
            env.run_test,
            base_minutes + 5,
            status=TestExecution.ExecutionStatus.COMPLETED,
            completed_at=timezone.now(),
        )
        done_job = _job(
            env.run_test, minutes=base_minutes + 5, environment=env, execution=done
        )
        _receipts(done_job, "passed")
        cancelled = _execution(
            env.run_test,
            base_minutes + 10,
            status=TestExecution.ExecutionStatus.CANCELLED,
            completed_at=timezone.now(),
        )
        cancelled_job = _job(
            env.run_test,
            minutes=base_minutes + 10,
            environment=env,
            execution=cancelled,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=cancelled_job.id).update(
            state=HostedHarnessJob.State.CANCELED,
            cancel_requested_at=timezone.now(),
            cancel_reason=USER_CANCELED,
        )

    for idx in (1, 2):
        _add_env_with_completed_and_cancelled(idx * 100)

    with CaptureQueriesContext(connection) as two:
        resp_two = auth_client.get(ENVIRONMENTS, **headers)
    assert resp_two.status_code == status.HTTP_200_OK
    assert len(resp_two.json()["results"]) == 2

    for idx in range(3, 7):
        _add_env_with_completed_and_cancelled(idx * 100)

    with CaptureQueriesContext(connection) as six:
        resp_six = auth_client.get(ENVIRONMENTS, **headers)
    assert resp_six.status_code == status.HTTP_200_OK
    results = resp_six.json()["results"]
    assert len(results) == 6
    assert all(
        r["last_run"]["status"] == TestExecution.ExecutionStatus.CANCELLED
        and r["last_completed_run"]["graded_pass_rate"] == 100.0
        for r in results
    )
    assert len(six.captured_queries) == len(two.captured_queries)
