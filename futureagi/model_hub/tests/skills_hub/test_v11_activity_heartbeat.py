"""Heartbeat failures must not change the result of Skills Hub activities."""

import asyncio

import pytest

from tfc.temporal.skills_hub import activities

REQUEST = {
    "job_id": "00000000-0000-0000-0000-000000000001",
    "attempt_id": "00000000-0000-0000-0000-000000000002",
    "organization_id": "00000000-0000-0000-0000-000000000003",
    "workspace_id": "00000000-0000-0000-0000-000000000004",
}


def immediate_sync_to_async(function, **_kwargs):
    async def call(*args, **kwargs):
        return function(*args, **kwargs)

    return call


def patch_resilient_heartbeat(monkeypatch):
    first_failure = asyncio.Event()
    second_heartbeat = asyncio.Event()
    release_pulse = asyncio.Event()
    heartbeat_calls = 0

    def heartbeat():
        nonlocal heartbeat_calls
        heartbeat_calls += 1

    def heartbeat_job(**_kwargs):
        if heartbeat_calls == 1:
            first_failure.set()
            raise RuntimeError("transient database failure")
        second_heartbeat.set()

    async def gated_sleep(_seconds):
        await release_pulse.wait()
        release_pulse.clear()

    monkeypatch.setattr(activities.activity, "heartbeat", heartbeat)
    monkeypatch.setattr(activities, "heartbeat_job", heartbeat_job)
    monkeypatch.setattr(activities, "sync_to_async", immediate_sync_to_async)
    monkeypatch.setattr(activities.asyncio, "sleep", gated_sleep)
    return first_failure, second_heartbeat, release_pulse


@pytest.mark.asyncio
async def test_skills_execute_attempt_survives_transient_heartbeat_failure(
    monkeypatch, caplog
):
    from model_hub.services.skills_hub.v11 import runner

    first_failure, second_heartbeat, release_pulse = patch_resilient_heartbeat(
        monkeypatch
    )
    execution_started = asyncio.Event()
    release_execution = asyncio.Event()

    async def execute_test_attempt(**_kwargs):
        execution_started.set()
        await release_execution.wait()
        return {"id": REQUEST["attempt_id"], "status": "passed"}

    monkeypatch.setattr(runner, "execute_test_attempt", execute_test_attempt)
    attempt = asyncio.create_task(activities.skills_execute_attempt(REQUEST))

    await execution_started.wait()
    await first_failure.wait()
    release_pulse.set()
    await asyncio.wait_for(second_heartbeat.wait(), timeout=5)
    release_execution.set()

    assert await attempt == {"id": REQUEST["attempt_id"], "status": "passed"}
    assert "skills_hub_heartbeat_failed" in caplog.text
    assert "error_type=RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_skills_execute_once_survives_transient_heartbeat_failure(monkeypatch):
    from model_hub.services.skills_hub.v11 import assist

    first_failure, second_heartbeat, release_pulse = patch_resilient_heartbeat(
        monkeypatch
    )
    execution_started = asyncio.Event()
    release_execution = asyncio.Event()

    async def generate_assist_proposal(**_kwargs):
        execution_started.set()
        await release_execution.wait()

    monkeypatch.setattr(assist, "generate_assist_proposal", generate_assist_proposal)
    request = {**REQUEST, "kind": "assist"}
    activity_run = asyncio.create_task(activities.skills_execute_once(request))

    await execution_started.wait()
    await first_failure.wait()
    release_pulse.set()
    await asyncio.wait_for(second_heartbeat.wait(), timeout=5)
    release_execution.set()

    assert await activity_run == {"id": REQUEST["job_id"]}


@pytest.mark.asyncio
async def test_heartbeat_cancellation_propagates_promptly(monkeypatch):
    heartbeat_started = asyncio.Event()

    def heartbeat_job_until_cancelled(**_kwargs):
        heartbeat_started.set()

    monkeypatch.setattr(activities.activity, "heartbeat", lambda: None)
    monkeypatch.setattr(activities, "heartbeat_job", heartbeat_job_until_cancelled)
    monkeypatch.setattr(activities, "sync_to_async", immediate_sync_to_async)

    pulse = asyncio.create_task(activities._heartbeat(REQUEST))
    await asyncio.wait_for(heartbeat_started.wait(), timeout=5)
    pulse.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pulse, timeout=5)
