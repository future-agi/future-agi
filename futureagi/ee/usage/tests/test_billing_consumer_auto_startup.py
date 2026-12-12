"""Unit tests for automatic billing_consumer Temporal singleton startup."""

from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ee.usage.services import consumer_startup


class _FakeConflictPolicy:
    USE_EXISTING = "USE_EXISTING"


@pytest.mark.unit
def test_auto_start_skips_when_usage_events_disabled(monkeypatch):
    monkeypatch.setattr(consumer_startup.settings, "USAGE_EVENTS_ENABLED", False)
    client = MagicMock()
    client.start_workflow = AsyncMock()

    started = asyncio.run(consumer_startup.ensure_usage_consumer_started_async(client))
    assert started is False
    client.start_workflow.assert_not_awaited()


@pytest.mark.unit
def test_auto_start_skips_when_env_explicitly_disabled(monkeypatch):
    monkeypatch.setattr(consumer_startup.settings, "USAGE_EVENTS_ENABLED", True)
    monkeypatch.setenv("AUTO_START_BILLING_CONSUMER", "false")
    client = MagicMock()
    client.start_workflow = AsyncMock()

    started = asyncio.run(consumer_startup.ensure_usage_consumer_started_async(client))
    assert started is False
    client.start_workflow.assert_not_awaited()


@pytest.mark.unit
def test_auto_start_skips_cleanly_on_oss_without_cloud_module(monkeypatch):
    monkeypatch.setattr(consumer_startup.settings, "USAGE_EVENTS_ENABLED", True)
    monkeypatch.setenv("AUTO_START_BILLING_CONSUMER", "true")
    client = MagicMock()
    client.start_workflow = AsyncMock()

    with patch.object(
        consumer_startup, "_load_usage_consumer_workflow", return_value=None
    ):
        started = asyncio.run(
            consumer_startup.ensure_usage_consumer_started_async(client)
        )
    assert started is False
    client.start_workflow.assert_not_awaited()


@pytest.mark.unit
def test_auto_start_starts_singleton_workflow_idempotently(monkeypatch):
    monkeypatch.setattr(consumer_startup.settings, "USAGE_EVENTS_ENABLED", True)
    monkeypatch.setenv("AUTO_START_BILLING_CONSUMER", "true")

    fake_wf = types.SimpleNamespace(run=object())
    fake_common = types.ModuleType("temporalio.common")
    fake_common.WorkflowIDConflictPolicy = _FakeConflictPolicy
    monkeypatch.setitem(sys.modules, "temporalio.common", fake_common)

    client = MagicMock()
    client.start_workflow = AsyncMock()

    with patch.object(
        consumer_startup, "_load_usage_consumer_workflow", return_value=fake_wf
    ):
        started = asyncio.run(
            consumer_startup.ensure_usage_consumer_started_async(client)
        )

    assert started is True
    client.start_workflow.assert_awaited_once_with(
        fake_wf.run,
        None,
        id=consumer_startup.USAGE_CONSUMER_WORKFLOW_ID,
        task_queue=consumer_startup.USAGE_CONSUMER_TASK_QUEUE,
        id_conflict_policy=_FakeConflictPolicy.USE_EXISTING,
    )


@pytest.mark.unit
def test_auto_start_sync_helper_uses_idempotent_policy(monkeypatch):
    monkeypatch.setattr(consumer_startup.settings, "USAGE_EVENTS_ENABLED", True)
    monkeypatch.setenv("AUTO_START_BILLING_CONSUMER", "true")

    fake_wf = types.SimpleNamespace(run=object())
    fake_common = types.ModuleType("temporalio.common")
    fake_common.WorkflowIDConflictPolicy = _FakeConflictPolicy
    monkeypatch.setitem(sys.modules, "temporalio.common", fake_common)

    captured = {}

    class _SyncClient:
        def start_workflow(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return "started"

    with (
        patch.object(
            consumer_startup, "_load_usage_consumer_workflow", return_value=fake_wf
        ),
        patch(
            "tfc.temporal.common.client.get_client_sync", return_value=_SyncClient()
        ),
        patch(
            "tfc.temporal.common.client._run_async_in_sync_context",
            side_effect=lambda fn: fn(),
        ),
    ):
        started = consumer_startup.ensure_usage_consumer_started_sync()

    assert started is True
    assert captured["args"] == (fake_wf.run, None)
    assert captured["kwargs"] == {
        "id": "usage-consumer-singleton",
        "task_queue": "default",
        "id_conflict_policy": _FakeConflictPolicy.USE_EXISTING,
    }
