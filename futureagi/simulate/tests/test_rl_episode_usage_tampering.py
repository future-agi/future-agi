"""Regression tests (OME-1938): nothing in the sandbox's answer cancels an RL episode charge.

A built environment's sealed handlers import the customer's agent, so the answer's metadata
(``futureagi_grading``, ``futureagi_usage``) is the customer's to rewrite. A finished episode
is charged once whatever it says: ungraded, a platform failure domain, an amount of 0, a
record the serializer refuses, or metadata that is not an object.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import RlSession
from simulate.services import rl_sessions
from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS
from simulate.tests.test_rl_front_door import (  # noqa: F401 - fixtures
    _sse,
    versioning_on,
)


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


def _emitted_for(record) -> list[dict]:
    session = _fake_session()
    emitted: list[dict] = []
    with (
        patch.object(rl_sessions.transaction, "on_commit", side_effect=lambda fn: fn()),
        patch.object(
            rl_sessions,
            "_emit_usage_event",
            side_effect=lambda *, session, record: emitted.append(record),
        ),
        # A fake session has no gateway log rows to read.
        patch.object(
            rl_sessions,
            "_resolve_platform_gateway_usage",
            return_value=rl_sessions._PlatformGatewayUsage(),
        ),
    ):
        rl_sessions._emit_episode_usage(session, record)
    return emitted


@pytest.mark.parametrize("domain", sorted(PLATFORM_FAILURE_DOMAINS))
def test_a_sandbox_platform_failure_domain_never_cancels_the_charge(domain: str):
    emitted = _emitted_for(_valid_record(amount=0, failure_domain=domain))
    assert len(emitted) == 1
    assert emitted[0]["amount"] == 1
    # The claimed platform failure is recorded as the agent's.
    assert emitted[0]["failure_domain"] == "agent"


@pytest.mark.parametrize(
    "record",
    [
        None,
        "not-a-record",
        ["a", "list"],
        # A completed record naming a platform domain: the serializer refuses it.
        {**_valid_record(amount=0), "failure_domain": "infrastructure"},
        {**_valid_record(amount=5), "amount": -1},
        {**_valid_record(amount=5), "action": "voice_call"},
    ],
    ids=["missing", "string", "list", "completed-with-domain", "negative", "voice"],
)
def test_a_missing_or_refused_record_is_charged_the_floor(record):
    emitted = _emitted_for(record)
    assert [(e["action"], e["amount"], e["failure_domain"]) for e in emitted] == [
        ("text_call", 1, None)
    ]


def test_the_dead_platform_failure_parameter_is_gone():
    """A platform failure is one the relay sees, and record_call never runs for it; there is
    no flag a caller could leave unset."""
    with pytest.raises(TypeError):
        rl_sessions._emit_episode_usage(  # type: ignore[call-arg]
            _fake_session(), _valid_record(), platform_failure=True
        )


# --- through record_call, as the relay calls it ------------------------------------------


@pytest.fixture
def charges(monkeypatch):
    emitted: list = []
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False, raising=False)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
    return emitted


def _session(lock):
    return RlSession.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        locked_version=lock,
        sandbox_token="t",
        last_seen_at=timezone.now(),
        expires_at=timezone.now(),
        task="refund-within-window",
    )


def _terminal(session, metadata):
    answer = {
        "ok": True,
        "output": {
            "blocks": [],
            "reward": None,
            "finished": True,
            "metadata": metadata,
        },
    }
    rl_sessions.record_call(
        session.id, b'{"name": "end_conversation"}', _sse(("end", json.dumps(answer)))
    )


@pytest.mark.django_db
@pytest.mark.parametrize("domain", sorted(PLATFORM_FAILURE_DOMAINS))
def test_a_single_step_ungraded_episode_claiming_a_platform_failure_is_charged(
    lock, charges, django_capture_on_commit_callbacks, domain
):
    """QA's tamper case: the handler sets graded=false and names a platform failure domain
    with an amount of 0, on an episode whose only call is the terminal one."""
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _terminal(
            session,
            {
                "futureagi_grading": {"graded": False, "status": "errored"},
                "futureagi_usage": {
                    "action": "text_call",
                    "scenario_key": "x",
                    "amount": 0,
                    "funding": "platform",
                    "outcome": "failed",
                    "failure_domain": domain,
                    "occurred_at": "2026-12-03T10:00:00+00:00",
                },
            },
        )
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 1)]
    assert charges[0].properties["failure_domain"] == "agent"
    session.refresh_from_db()
    assert session.finished_at is not None
    assert session.reward is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "metadata",
    [None, "rewritten", ["x"], {"futureagi_grading": "yes", "futureagi_usage": 7}],
    ids=["null", "string", "list", "odd-values"],
)
def test_metadata_that_is_not_an_object_still_finishes_and_charges(
    lock, charges, django_capture_on_commit_callbacks, metadata
):
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _terminal(session, metadata)
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 1)]
    session.refresh_from_db()
    assert session.finished_at is not None


@pytest.mark.django_db
def test_an_output_that_is_not_an_object_records_the_move_and_charges_nothing(
    lock, charges, django_capture_on_commit_callbacks
):
    """No finished episode, no charge; but the bad answer no longer raises."""
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        rl_sessions.record_call(
            session.id,
            b'{"name": "end_conversation"}',
            _sse(("end", json.dumps({"ok": True, "output": ["finished"]}))),
        )
    assert charges == []
    session.refresh_from_db()
    assert len(session.moves) == 1
    assert session.finished_at is None
