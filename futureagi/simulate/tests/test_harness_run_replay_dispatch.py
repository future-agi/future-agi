"""Unit tests for dispatching stranded queued runs on same-key replay."""

from __future__ import annotations

from types import SimpleNamespace

from simulate.models import HostedHarnessJob
from simulate.services.harness_provider import _should_dispatch_run_replay


def test_same_key_replay_of_queued_run_dispatches_workflow():
    queued = SimpleNamespace(state=HostedHarnessJob.State.QUEUED)
    running = SimpleNamespace(state=HostedHarnessJob.State.RUNNING)
    completed = SimpleNamespace(state=HostedHarnessJob.State.COMPLETED)
    failed = SimpleNamespace(state=HostedHarnessJob.State.FAILED)

    assert _should_dispatch_run_replay(False, None, queued) is True
    assert _should_dispatch_run_replay(False, None, running) is False
    assert _should_dispatch_run_replay(False, None, completed) is False
    assert _should_dispatch_run_replay(False, None, failed) is False


def test_created_or_requeued_run_always_dispatches_workflow():
    running = SimpleNamespace(state=HostedHarnessJob.State.RUNNING)
    requeued = SimpleNamespace(state=HostedHarnessJob.State.QUEUED)

    assert _should_dispatch_run_replay(True, None, running) is True
    assert _should_dispatch_run_replay(False, requeued, running) is True
