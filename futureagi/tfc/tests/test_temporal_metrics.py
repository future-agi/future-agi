from __future__ import annotations

import os
import socket
import urllib.request
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from temporalio import activity, workflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.common.metrics import build_temporal_runtime


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _server_options() -> dict[str, str]:
    path = os.environ.get("TEMPORAL_TEST_SERVER")
    if path and Path(path).is_file() and os.access(path, os.X_OK):
        return {"test_server_existing_path": path}
    return {}


@activity.defn(name="metrics_probe_activity")
async def _probe_activity(value: str) -> str:
    return value


@workflow.defn(name="MetricsProbeWorkflow")
class _ProbeWorkflow:
    @workflow.run
    async def run(self, value: str) -> str:
        return await workflow.execute_activity(
            _probe_activity,
            value,
            start_to_close_timeout=timedelta(seconds=30),
        )


@pytest.mark.unit
def test_build_temporal_runtime_disabled_when_blank():
    assert build_temporal_runtime("") is None
    assert build_temporal_runtime("   ") is None
    assert build_temporal_runtime(None) is None


@pytest.mark.unit
def test_build_temporal_runtime_fails_open_on_invalid_bind_address():
    with patch("tfc.temporal.common.metrics.log.error") as log_error:
        assert build_temporal_runtime("not-a-valid-bind-address") is None

    assert log_error.called


@pytest.mark.asyncio
async def test_temporal_metrics_prometheus_exporter_exposes_sla_buckets():
    port = _free_local_port()
    bind_address = f"127.0.0.1:{port}"
    runtime = build_temporal_runtime(bind_address)
    assert runtime is not None

    task_queue = f"simulation_runner_poll_{uuid.uuid4().hex[:8]}"
    async with await WorkflowEnvironment.start_time_skipping(
        runtime=runtime, **_server_options()
    ) as env:
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[_ProbeWorkflow],
            activities=[_probe_activity],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                _ProbeWorkflow.run,
                "ok",
                id=f"metrics-probe-{uuid.uuid4()}",
                task_queue=task_queue,
            )
            assert result == "ok"
            with urllib.request.urlopen(
                f"http://{bind_address}/metrics", timeout=5
            ) as response:
                body = response.read().decode("utf-8")

    assert "temporal_activity_schedule_to_start_latency_seconds_bucket" in body
    assert f'task_queue="{task_queue}"' in body
    assert 'le="10"' in body
    assert 'le="60"' in body
    assert "temporal_workflow_task_schedule_to_start_latency_seconds_bucket" in body
