"""An agent reading that waits for capacity across workflow turns keeps its place.

Each turn of AgentVersionWorkflow calls the reading activity again, which used to
start its wait clock again, so the reading yielded to every older hosted waiter
on every turn. The workflow now remembers when the first wait began (an ISO
string, so the data converter needs nothing special) and the activity hands it to
the launch loop, which uses it in place of its own start time.
"""

from __future__ import annotations

import asyncio
import dataclasses
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from temporalio.testing import ActivityEnvironment

from simulate.models import SandboxSlot
from simulate.services import (
    agent_reading_sandbox,
    agent_version_steps,
    sandbox_admission,
)
from simulate.temporal.activities import agent_version as activities
from simulate.temporal.types.agent_version import AgentVersionInput


def _launch_once(**mode):
    """Run the launch loop once with no platform capacity; return the slot asks."""
    asks: list[dict] = []
    with (
        patch.object(
            agent_reading_sandbox,
            "_provider",
            return_value=SimpleNamespace(create_timeout_seconds=120),
        ),
        patch.object(
            agent_reading_sandbox,
            "_launch_spec",
            return_value=agent_reading_sandbox._ReadingLaunchSpec(
                spec=SimpleNamespace(),
                env={},
                material={},
                timeout_seconds=600,
                token="fagi_ep_rd_test",
            ),
        ),
        patch(
            "simulate.services.sandbox_admission.acquire_platform_slot",
            side_effect=lambda *_a, **kw: asks.append(kw) or None,
        ),
        agent_reading_sandbox.capacity_wait_mode(yield_on_capacity=True, **mode),
        pytest.raises(sandbox_admission.SandboxCapacityDeferred),
    ):
        with agent_reading_sandbox._sandbox(b"", {}, {}):
            pass
    return asks


def test_the_carried_first_wait_is_what_the_launch_loop_asks_with():
    first = timezone.now() - timedelta(minutes=12)
    asks = _launch_once(caller_enqueued_at=first)
    assert asks[0]["caller_enqueued_at"] == first


def test_with_no_carried_time_the_loop_uses_its_own_start():
    before = timezone.now()
    asks = _launch_once()
    assert before <= asks[0]["caller_enqueued_at"] <= timezone.now()


def test_a_carried_time_in_the_future_is_clamped_to_the_loop_start():
    before = timezone.now()
    asks = _launch_once(caller_enqueued_at=before + timedelta(hours=1))
    assert before <= asks[0]["caller_enqueued_at"] <= timezone.now()


def _run_activity(monkeypatch, step_input, *, run_id="workflow-run-1"):
    seen: dict = {"modes": [], "checks": []}

    @contextmanager
    def spy(**kwargs):
        seen["modes"].append(kwargs)
        yield

    def read(version_id, *, check_id=None):
        seen["checks"].append(check_id)
        return agent_version_steps.StepOutcome("done")

    monkeypatch.setattr(agent_reading_sandbox, "capacity_wait_mode", spy)
    monkeypatch.setattr(agent_version_steps, "read", read)
    monkeypatch.setattr(activities, "close_old_connections", lambda: None)
    environment = ActivityEnvironment()
    environment.info = dataclasses.replace(environment.info, workflow_run_id=run_id)
    step = asyncio.run(environment.run(activities.read_agent_version, step_input))
    assert step.status == "done"
    return seen


def test_the_activity_hands_the_first_wait_to_the_launch_loop(monkeypatch):
    first = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
    seen = _run_activity(
        monkeypatch,
        AgentVersionInput(
            version_id="v-1",
            supports_capacity_wait=True,
            first_wait_at=first.isoformat(),
        ),
    )
    assert seen["modes"] == [{"yield_on_capacity": True, "caller_enqueued_at": first}]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("not a time", None),
        ("2026-12-17T09:00:00", datetime(2026, 12, 17, 9, 0, tzinfo=UTC)),
        ("2026-12-17T09:00:00+00:00", datetime(2026, 12, 17, 9, 0, tzinfo=UTC)),
        ("2026-12-17T14:30:00+05:30", datetime(2026, 12, 17, 9, 0, tzinfo=UTC)),
    ],
)
def test_the_activity_reads_the_first_wait_as_utc_or_not_at_all(
    monkeypatch, value, expected
):
    seen = _run_activity(
        monkeypatch,
        AgentVersionInput(
            version_id="v-1", supports_capacity_wait=True, first_wait_at=value
        ),
    )
    assert seen["modes"][0]["caller_enqueued_at"] == expected


def test_the_check_the_workflow_carried_wins_over_the_run_id(monkeypatch):
    seen = _run_activity(
        monkeypatch,
        AgentVersionInput(version_id="v-1", check_id="first-run"),
        run_id="continued-run",
    )
    assert seen["checks"] == ["first-run"]


def test_with_no_carried_check_the_run_names_it(monkeypatch):
    seen = _run_activity(
        monkeypatch, AgentVersionInput(version_id="v-1"), run_id="only-run"
    )
    assert seen["checks"] == ["only-run"]


@pytest.mark.django_db
@pytest.mark.parametrize(("minutes_ago", "gets_the_slot"), [(30, True), (1, False)])
def test_a_reading_yields_only_to_an_older_hosted_waiter(
    settings, minutes_ago, gets_the_slot
):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 2
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 10
    now = timezone.now()
    # One hosted job runs (the hosted floor is met) and one hosted waiter is
    # ready for the single free slot, queued 10 minutes ago.
    SandboxSlot.no_workspace_objects.create(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id="running-job",
        state=SandboxSlot.State.ACTIVE,
        provider_ref="sbx-running",
        enqueued_at=now - timedelta(hours=1),
        lease_expires_at=now + timedelta(hours=1),
    )
    SandboxSlot.no_workspace_objects.create(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id="waiting-job",
        state=SandboxSlot.State.WAITING,
        enqueued_at=now - timedelta(minutes=10),
        wait_heartbeat_at=now,
    )
    slot = sandbox_admission.acquire_platform_slot(
        SandboxSlot.Kind.AGENT_READING,
        "reading-1",
        caller_enqueued_at=now - timedelta(minutes=minutes_ago),
    )
    assert (slot is not None) is gets_the_slot
