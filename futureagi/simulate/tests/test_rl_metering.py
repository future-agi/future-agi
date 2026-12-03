"""RL training uses the same credits as simulations: a finished episode is charged as a chat call,
and an organization out of credits is refused before anything is made for it."""

import json

import pytest
from django.utils import timezone

from simulate.models import RlSession
from simulate.services import harness_usage, rl_sessions
from simulate.tests.test_rl_front_door import (  # noqa: F401 - fixtures
    BASE,
    ENV,
    STREAM,
    _sse,
    provider,
    versioning_on,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def out_of_credits(monkeypatch):
    """The organization's plan refuses a chat simulation, as the usage service answers it."""
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(
        harness_usage,
        "check_harness_action",
        lambda organization_id, action: {"allowed": False, "reason": "Your credits are used up.", "error_code": "FREE_TIER_LIMIT"},
    )


@pytest.fixture
def charges(monkeypatch):
    emitted = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
    return emitted


def _finished(session, usage, graded=True):
    answer = {
        "ok": True,
        "output": {
            "blocks": [],
            "reward": 1.0 if graded else None,
            "finished": True,
            "metadata": {
                "futureagi_grading": {"graded": graded, "status": "passed" if graded else "errored"},
                **({"futureagi_usage": usage} if usage is not None else {}),
            },
        },
    }
    rl_sessions.record_call(session.id, b'{"name": "end_conversation"}', _sse(("end", json.dumps(answer))))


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


def test_out_of_credits_is_refused_at_open_and_makes_no_session(trainer, lock, out_of_credits):
    response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV, **STREAM)
    assert response.status_code == 402
    body = json.loads(response.content)
    assert (body["error"], body["retryable"]) == ("out_of_credits", False)
    assert not RlSession.no_workspace_objects.exists()


def test_a_finished_episode_is_charged_once_as_a_chat_call(lock, charges, django_capture_on_commit_callbacks):
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, {"action": "text_call", "amount": 150})
    with django_capture_on_commit_callbacks(execute=True):
        # The terminal answer replayed: the record is already finished, so nothing more is charged.
        _finished(session, {"action": "text_call", "amount": 150})
    assert len(charges) == 1
    event = charges[0]
    assert (event.event_type, event.amount, event.org_id) == ("text_call", 150, str(lock.environment.organization_id))
    assert event.properties["source"] == "rl_session" and event.properties["scenario_key"] == "refund-within-window"


def test_an_episode_with_no_usage_or_none_used_is_not_charged(lock, charges, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), None)
        _finished(_session(lock), {"action": "text_call", "amount": 0})
    assert charges == []
