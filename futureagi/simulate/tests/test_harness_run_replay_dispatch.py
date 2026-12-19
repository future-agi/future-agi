"""Unit tests for idempotent replay dispatch of QUEUED hosted harness runs."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from simulate.models import HostedHarnessJob
from simulate.services.harness_provider import (
    HostedHarnessProvider,
    _should_dispatch_run_replay,
)


def test_queued_replay_dispatches_only_when_workflow_is_missing_or_stopped():
    queued = SimpleNamespace(id=uuid.uuid4(), state=HostedHarnessJob.State.QUEUED)
    running = SimpleNamespace(id=uuid.uuid4(), state=HostedHarnessJob.State.RUNNING)
    completed = SimpleNamespace(id=uuid.uuid4(), state=HostedHarnessJob.State.COMPLETED)
    failed = SimpleNamespace(id=uuid.uuid4(), state=HostedHarnessJob.State.FAILED)

    # Workflow confirmed not running -> recover QUEUED run.
    assert (
        _should_dispatch_run_replay(
            False, None, queued, is_workflow_running=lambda _id: False
        )
        is True
    )
    # Workflow still alive -> do not re-dispatch.
    assert (
        _should_dispatch_run_replay(
            False, None, queued, is_workflow_running=lambda _id: True
        )
        is False
    )

    # Temporal unreachable -> fail safe (do not blindly re-dispatch).
    def _boom(_id: str) -> bool:
        raise RuntimeError("temporal unavailable")

    assert (
        _should_dispatch_run_replay(False, None, queued, is_workflow_running=_boom)
        is False
    )
    # Non-QUEUED states never re-dispatch on replay.
    assert (
        _should_dispatch_run_replay(
            False, None, running, is_workflow_running=lambda _id: False
        )
        is False
    )
    assert (
        _should_dispatch_run_replay(
            False, None, completed, is_workflow_running=lambda _id: False
        )
        is False
    )
    assert (
        _should_dispatch_run_replay(
            False, None, failed, is_workflow_running=lambda _id: False
        )
        is False
    )


def test_created_or_requeued_run_always_dispatches_workflow():
    running = SimpleNamespace(id=uuid.uuid4(), state=HostedHarnessJob.State.RUNNING)
    requeued = SimpleNamespace(id=uuid.uuid4(), state=HostedHarnessJob.State.QUEUED)

    assert _should_dispatch_run_replay(True, None, running) is True
    assert _should_dispatch_run_replay(False, requeued, running) is True


def test_run_endpoint_replays_queued_job_only_when_workflow_not_running():
    env_id = uuid.uuid4()
    child_id = uuid.uuid4()
    child = SimpleNamespace(
        id=child_id,
        state=HostedHarnessJob.State.QUEUED,
        current_stage="queued",
        max_credits=None,
        payload={
            "retry": {
                "max_infrastructure_attempts": 2,
                "initial_backoff_seconds": 5,
                "max_backoff_seconds": 60,
            }
        },
    )
    environment = SimpleNamespace(
        id=env_id,
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        payload={},
    )
    provider = HostedHarnessProvider.__new__(HostedHarnessProvider)
    request: Any = SimpleNamespace(
        validated_data={
            "scenario_ids": ["s1"],
            "trials": 1,
            "persona_id": None,
        },
        META={"HTTP_IDEMPOTENCY_KEY": "idem-replay-1"},
        user=SimpleNamespace(id=uuid.uuid4()),
    )

    def _invoke(workflow_running: bool):
        with (
            patch.object(
                HostedHarnessProvider, "_environment", return_value=environment
            ),
            patch(
                "simulate.services.harness_provider._public_base_url",
                return_value="https://api.example.com",
            ),
            patch("simulate.services.harness_provider.require_harness_execution"),
            patch(
                "simulate.services.harness_provider.submit_environment_run",
                return_value=(child, False),
            ),
            patch(
                "simulate.services.harness_provider.requeue_unscheduled_run",
                return_value=None,
            ),
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=workflow_running,
            ),
            patch(
                "simulate.temporal.client.start_hosted_harness_gateway_workflow"
            ) as mock_start,
            patch(
                "simulate.services.harness_provider.created_run",
                return_value={"job_id": str(child_id)},
            ),
        ):
            resp = provider.run(request, str(env_id))
            return resp, mock_start

    resp_alive, start_alive = _invoke(workflow_running=True)
    assert resp_alive.status_code == 202
    start_alive.assert_not_called()

    resp_missing, start_missing = _invoke(workflow_running=False)
    assert resp_missing.status_code == 202
    start_missing.assert_called_once()
