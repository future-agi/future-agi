"""Unit tests for bounded Epoch admission locking and paced rerun launch stagger."""

from __future__ import annotations

import asyncio
import sys
import types
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from simulate.services import agent_fix_sandbox, harness_usage
from simulate.temporal.types.rerun import RerunCoordinatorInput
from simulate.temporal.workflows import rerun_coordinator_workflow as rcw

pytestmark = pytest.mark.unit


def test_effective_org_max_running_resolves_only_epoch_max_running_entitlement(
    monkeypatch,
):
    calls: list[tuple[str, str]] = []

    class FakeEntitlements:
        @staticmethod
        def get_entitlement(org_id: str, feature: str):
            calls.append((org_id, feature))
            return 4

    fake_mod = types.ModuleType("ee.usage.services.entitlements")
    fake_mod.Entitlements = FakeEntitlements
    monkeypatch.setitem(sys.modules, "ee.usage.services.entitlements", fake_mod)
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(
        harness_usage,
        "settings",
        SimpleNamespace(AGENT_FIX_MAX_RUNNING=10, AGENT_FIX_MAX_RUNNING_PER_ORG=2),
    )

    assert harness_usage.effective_org_max_running("org-1") == 4
    assert calls == [("org-1", "epoch_max_running")]


def test_admission_queue_scan_limit_and_prefetch_outside_advisory_lock(monkeypatch):
    assert agent_fix_sandbox._admission_queue_scan_limit(1) == 64
    assert agent_fix_sandbox._admission_queue_scan_limit(10) == 80
    assert agent_fix_sandbox._admission_queue_scan_limit(0) == 64

    org_a = uuid.uuid4()
    run_id = uuid.uuid4()
    now = datetime(2026, 12, 15, tzinfo=UTC)
    events: list[str] = []
    slice_seen: list[slice] = []

    class FakeQueuedQS:
        def __init__(self, rows):
            self._rows = rows

        def order_by(self, *args, **kwargs):
            return self

        def values_list(self, *args, **kwargs):
            if kwargs.get("flat"):
                return FakeSliceable([org_a])
            return FakeSliceable([(run_id, org_a, now)])

    class FakeSliceable:
        def __init__(self, items):
            self._items = items

        def __getitem__(self, item):
            if isinstance(item, slice):
                slice_seen.append(item)
                return self._items[item]
            return self._items[item]

    class FakeRunningQS:
        def order_by(self):
            return self

        def values(self, *args):
            return self

        def annotate(self, **kwargs):
            return self

        def values_list(self, *args):
            return []

    class FakeManager:
        def filter(self, *args, **kwargs):
            if "state__in" in kwargs:
                return FakeRunningQS()
            return FakeQueuedQS([])

        def select_for_update(self):
            return self

    monkeypatch.setattr(
        agent_fix_sandbox,
        "AgentFixRun",
        SimpleNamespace(
            State=SimpleNamespace(
                RUNNING="running", STOPPING="stopping", QUEUED="queued"
            ),
            no_workspace_objects=FakeManager(),
        ),
    )
    monkeypatch.setattr(
        agent_fix_sandbox, "settings", SimpleNamespace(AGENT_FIX_MAX_RUNNING=10)
    )
    monkeypatch.setattr(agent_fix_sandbox.transaction, "atomic", lambda: nullcontext())

    def fake_acquire():
        events.append("lock")

    def fake_cap(org_id):
        events.append(f"cap:{org_id}")
        return 3

    monkeypatch.setattr(agent_fix_sandbox, "_acquire_admission_lock", fake_acquire)
    monkeypatch.setattr(agent_fix_sandbox, "effective_org_max_running", fake_cap)
    monkeypatch.setattr(
        agent_fix_sandbox,
        "fair_share_pick",
        lambda running, queued, caps, limit: ([], queued),
    )

    assert agent_fix_sandbox.promote_queued_fix_runs() == []
    assert events == [f"cap:{org_a}", "lock"]
    assert slice_seen == [slice(None, 80, None), slice(None, 80, None)]


@pytest.mark.parametrize(
    ("is_patched", "expected_sleeps"),
    [(True, 2), (False, 0)],
)
def test_rerun_launch_batch_staggers_only_when_patched(
    monkeypatch, is_patched, expected_sleeps
):
    fake_ce_mod = types.ModuleType(
        "ee.voice.temporal.workflows.call_execution_workflow"
    )
    fake_ce_mod.CallExecutionWorkflow = SimpleNamespace(run=object())
    monkeypatch.setitem(
        sys.modules,
        "ee.voice.temporal.workflows.call_execution_workflow",
        fake_ce_mod,
    )

    sleep_mock = AsyncMock()
    start_child_mock = AsyncMock()
    patched_ids: list[str] = []

    def fake_patched(patch_id: str) -> bool:
        patched_ids.append(patch_id)
        return is_patched

    monkeypatch.setattr(rcw.workflow, "patched", fake_patched)
    monkeypatch.setattr(rcw.workflow, "sleep", sleep_mock)
    monkeypatch.setattr(rcw.workflow, "start_child_workflow", start_child_mock)
    monkeypatch.setattr(
        rcw.workflow,
        "info",
        MagicMock(return_value=SimpleNamespace(workflow_id="wf-1")),
    )
    monkeypatch.setattr(rcw, "LAUNCH_SUB_BATCH_SIZE", 10)
    monkeypatch.setattr(rcw, "LAUNCH_SUB_BATCH_DELAY_SECONDS", 5.0)

    wf = rcw.RerunCoordinatorWorkflow()
    inp = RerunCoordinatorInput(
        test_execution_id="exec-1",
        rerun_id="rerun-1",
        org_id="org-1",
        workspace_id="ws-1",
        call_execution_ids=[],
    )
    calls = [(f"call-{i}", False) for i in range(25)]

    asyncio.run(wf._launch_batch(inp, calls))

    assert patched_ids == [rcw.LAUNCH_STAGGER_PATCH]
    assert start_child_mock.await_count == 25
    assert sleep_mock.await_count == expected_sleeps
    if expected_sleeps:
        sleep_mock.assert_any_await(5.0)
