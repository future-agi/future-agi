"""Tests for Temporal worker runner consistency and startup workflow input pre-warming."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from unittest import mock

from temporalio import workflow
from temporalio.worker import UnsandboxedWorkflowRunner

from tfc.temporal.common import worker as temporal_worker


@dataclass
class _NestedPayload:
    label: str
    tags: list[str] | None = None


@dataclass
class _OuterWorkflowInput:
    item_id: str
    nested: _NestedPayload | None = None


@workflow.defn
class _SamplePrewarmWorkflow:
    @workflow.run
    async def run(self, payload: _OuterWorkflowInput) -> str:
        return payload.item_id


def test_prewarm_workflow_input_types_resolves_workflow_and_dataclass_hints():
    resolved = temporal_worker.prewarm_workflow_input_types([_SamplePrewarmWorkflow])
    assert resolved >= 2


def test_run_worker_passes_unsandboxed_runner_and_prewarms_workflows(monkeypatch):
    captured: dict = {}

    class FakeWorker:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def run(self):
            return None

    async def fake_get_client():
        return mock.MagicMock()

    prewarm_calls: list[list] = []

    def fake_prewarm(wfs):
        prewarm_calls.append(list(wfs))
        return len(wfs)

    monkeypatch.setattr(temporal_worker, "Worker", FakeWorker)
    monkeypatch.setattr(temporal_worker, "get_client", fake_get_client)
    monkeypatch.setattr(
        temporal_worker, "get_workflows_for_queue", lambda _q: [_SamplePrewarmWorkflow]
    )
    monkeypatch.setattr(temporal_worker, "get_activities_for_queue", lambda _q: [])
    monkeypatch.setattr(temporal_worker, "prewarm_workflow_input_types", fake_prewarm)
    monkeypatch.setattr(
        temporal_worker, "configure_sentry_for_temporal", lambda *_a, **_kw: None
    )

    asyncio.run(temporal_worker.run_worker("default", skip_otel_init=True))

    assert isinstance(captured.get("workflow_runner"), UnsandboxedWorkflowRunner)
    assert prewarm_calls == [[_SamplePrewarmWorkflow]]
