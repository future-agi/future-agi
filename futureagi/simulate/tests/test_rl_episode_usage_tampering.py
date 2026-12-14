"""Regression tests: sandbox-supplied failure_domain cannot cancel RL episode charges."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.services import rl_sessions
from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS


def _fake_session():
    return SimpleNamespace(
        id=uuid.uuid4(),
        task="task-1",
        environment_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
    )


def _valid_record(amount: int = 120, failure_domain: str | None = None) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "action": "text_call",
        "scenario_key": "task-1",
        "amount": amount,
        "funding": "platform",
        "outcome": "failed" if failure_domain else "completed",
        "failure_domain": failure_domain,
        "occurred_at": timezone.now().isoformat(),
    }


@pytest.mark.parametrize("domain", sorted(PLATFORM_FAILURE_DOMAINS))
def test_sandbox_reported_platform_failure_domain_still_charges_billable_episode(
    domain: str,
):
    session = _fake_session()
    emitted: list[dict] = []

    with (
        patch.object(
            rl_sessions.transaction,
            "on_commit",
            side_effect=lambda fn: fn(),
        ),
        patch.object(
            rl_sessions,
            "_emit_usage_event",
            side_effect=lambda *, session, record: emitted.append(record),
        ),
    ):
        rl_sessions._emit_episode_usage(
            session,
            _valid_record(amount=0, failure_domain=domain),
            billable=True,
        )

    assert len(emitted) == 1
    assert emitted[0]["amount"] == 1
    assert emitted[0]["failure_domain"] is None


def test_relay_platform_failure_flag_suppresses_charge():
    session = _fake_session()
    emitted: list[dict] = []

    with (
        patch.object(
            rl_sessions.transaction,
            "on_commit",
            side_effect=lambda fn: fn(),
        ),
        patch.object(
            rl_sessions,
            "_emit_usage_event",
            side_effect=lambda *, session, record: emitted.append(record),
        ),
    ):
        rl_sessions._emit_episode_usage(
            session,
            _valid_record(amount=100, failure_domain=None),
            billable=True,
            platform_failure=True,
        )

    assert emitted == []
