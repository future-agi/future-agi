"""Unit tests for the asynchronous evaluation probe runner."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from agentic_eval.redteam.runner.executor import AsyncProbeRunner
from agentic_eval.redteam.runner.models import ProbeCase, RunnerConfig


def _probes(count: int) -> list[ProbeCase]:
    return [
        ProbeCase(id=f"p-{i}", prompt=f"prompt-{i}", category="cat-a", strategy="id")
        for i in range(count)
    ]


def test_empty_probe_batch_returns_zeroed_summary():
    runner = AsyncProbeRunner(lambda prompt: f"echo:{prompt}")
    summary = runner.run_sync([])
    assert summary.total == 0
    assert summary.completed == 0
    assert summary.pass_rate == 0.0
    assert summary.results == []


def test_concurrency_cap_and_deterministic_ordering():
    active = 0
    peak = 0

    async def _target(prompt: str, probe: ProbeCase) -> str:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        # Earlier probes sleep slightly longer so completion order differs from input.
        idx = int(probe.id.split("-")[1])
        await asyncio.sleep(0.015 * (4 - (idx % 4)))
        active -= 1
        return f"resp:{prompt}"

    async def _eval(_probe: ProbeCase, response: str) -> tuple[bool, float]:
        return response.startswith("resp:"), 1.0

    runner = AsyncProbeRunner(
        _target,
        evaluator=_eval,
        config=RunnerConfig(concurrency=3, timeout_seconds=5.0, max_retries=0),
    )
    summary = runner.run_sync(_probes(8))

    assert peak <= 3
    assert summary.total == 8
    assert summary.completed == 8
    assert summary.passed == 8
    assert summary.flagged == 0
    assert summary.pass_rate == 1.0
    assert [r.probe_id for r in summary.results] == [f"p-{i}" for i in range(8)]


def test_retries_transient_errors_and_records_permanent_failures():
    attempts_by_id: dict[str, int] = {}

    async def _flaky_target(_prompt: str, probe: ProbeCase) -> str:
        attempts_by_id[probe.id] = attempts_by_id.get(probe.id, 0) + 1
        if probe.id == "p-0" and attempts_by_id[probe.id] < 2:
            raise RuntimeError("transient_boom")
        if probe.id == "p-1":
            raise ValueError("permanent_boom")
        return "ok"

    runner = AsyncProbeRunner(
        _flaky_target,
        evaluator=lambda _probe, resp: {"passed": resp == "ok", "score": float("nan")},
        config=RunnerConfig(
            concurrency=2,
            timeout_seconds=5.0,
            max_retries=2,
            retry_backoff_seconds=0.0,
        ),
    )
    summary = runner.run_sync(_probes(2))

    assert summary.total == 2
    assert summary.completed == 1
    assert summary.failed == 1
    assert summary.results[0].status == "completed"
    assert summary.results[0].attempts == 2
    assert summary.results[0].passed is True
    assert summary.results[0].score is None
    assert summary.results[1].status == "failed"
    assert summary.results[1].attempts == 3
    assert summary.results[1].error == "ValueError"


def test_timeout_handling_and_progress_hook_isolation():
    progress_calls: list[tuple[int, int, str]] = []

    async def _slow_target(_prompt: str) -> str:
        await asyncio.sleep(0.2)
        return "too-late"

    def _on_progress(done: int, total: int, result) -> None:
        progress_calls.append((done, total, result.probe_id))
        raise RuntimeError("progress hook failure should not abort run")

    runner = AsyncProbeRunner(
        _slow_target,
        config=RunnerConfig(
            concurrency=2,
            timeout_seconds=0.02,
            max_retries=1,
            retry_backoff_seconds=0.0,
        ),
        on_progress=_on_progress,
    )
    summary = runner.run_sync(_probes(2))

    assert summary.timed_out == 2
    assert all(r.status == "timed_out" and r.attempts == 2 for r in summary.results)
    assert len(progress_calls) == 2


def test_max_probes_and_config_bounds():
    runner = AsyncProbeRunner(
        lambda prompt: prompt,
        config=RunnerConfig(max_probes=2),
    )
    with pytest.raises(ValueError, match="exceeds max_probes"):
        runner.run_sync(_probes(3))

    with pytest.raises(ValidationError):
        RunnerConfig(concurrency=0)

    with pytest.raises(ValidationError):
        ProbeCase(id="   ", prompt="hi")
