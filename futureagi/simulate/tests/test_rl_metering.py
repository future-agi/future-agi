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
        lambda organization_id, action: {
            "allowed": False,
            "reason": "Your credits are used up.",
            "error_code": "FREE_TIER_LIMIT",
        },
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
                "futureagi_grading": {
                    "graded": graded,
                    "status": "passed" if graded else "errored",
                },
                **({"futureagi_usage": usage} if usage is not None else {}),
            },
        },
    }
    rl_sessions.record_call(
        session.id, b'{"name": "end_conversation"}', _sse(("end", json.dumps(answer)))
    )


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


def test_out_of_credits_is_refused_at_open_and_makes_no_session(
    trainer, lock, out_of_credits
):
    response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV, **STREAM)
    assert response.status_code == 402
    body = json.loads(response.content)
    assert (body["error"], body["retryable"]) == ("out_of_credits", False)
    assert not RlSession.no_workspace_objects.exists()


def test_a_finished_episode_is_charged_once_as_a_chat_call(
    lock, charges, django_capture_on_commit_callbacks
):
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, {"action": "text_call", "amount": 150})
    with django_capture_on_commit_callbacks(execute=True):
        # The terminal answer replayed: the record is already finished, so nothing more is charged.
        _finished(session, {"action": "text_call", "amount": 150})
    assert len(charges) == 1
    event = charges[0]
    assert (event.event_type, event.amount, event.org_id) == (
        "text_call",
        150,
        str(lock.environment.organization_id),
    )
    assert (
        event.properties["source"] == "rl_session"
        and event.properties["scenario_key"] == "refund-within-window"
    )


def test_an_episode_with_no_usage_or_none_used_is_not_charged(
    lock, charges, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), None)
        _finished(_session(lock), {"action": "text_call", "amount": 0})
    assert charges == []


def test_an_episode_we_failed_to_grade_is_not_charged(
    lock, charges, django_capture_on_commit_callbacks
):
    """A grading failure is ours, as a simulation's platform failure is: never billed."""
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, {"action": "text_call", "amount": 150}, graded=False)
    assert charges == []
    session.refresh_from_db()
    assert session.outcome == "grading_error"


def _move(session, used):
    answer = {
        "ok": True,
        "output": {
            "blocks": [],
            "reward": None,
            "finished": False,
            "metadata": {"futureagi_usage": {"action": "text_call", "amount": used}},
        },
    }
    rl_sessions.record_call(
        session.id, b'{"name": "lookup_order"}', _sse(("end", json.dumps(answer)))
    )


class TestAbandonedEpisodes:
    """An episode a trainer leaves before the terminal tool is billed for what its moves used, once,
    when its sandbox is cleaned up; a session that failed on our side is not."""

    def _played(self, lock, state, used=(40, 90)):
        session = _session(lock)
        for amount in used:
            _move(session, amount)
        RlSession.no_workspace_objects.filter(id=session.id).update(
            state=state, ended_at=timezone.now(), provider_ref="sbx-1"
        )
        return session

    @pytest.mark.parametrize("state", [RlSession.State.CLOSED, RlSession.State.EXPIRED])
    def test_closed_or_idle_is_charged_for_the_last_reported_use_once(
        self, lock, charges, state, monkeypatch, django_capture_on_commit_callbacks
    ):
        session = self._played(lock, state)
        monkeypatch.setattr(rl_sessions, "_delete_sandbox", lambda session_id: True)
        with django_capture_on_commit_callbacks(execute=True):
            assert rl_sessions.sweep_sessions()["abandoned_charged"] == 1
        assert [
            (e.event_type, e.amount, e.properties["source_id"]) for e in charges
        ] == [("text_call", 90, str(session.id))]

    def test_a_session_that_failed_on_our_side_is_not_charged(
        self, lock, charges, monkeypatch, django_capture_on_commit_callbacks
    ):
        self._played(lock, RlSession.State.FAILED)
        monkeypatch.setattr(rl_sessions, "_delete_sandbox", lambda session_id: True)
        with django_capture_on_commit_callbacks(execute=True):
            assert rl_sessions.sweep_sessions()["abandoned_charged"] == 0
        assert charges == []

    def test_a_finished_episode_is_not_charged_again_at_clean_up(
        self, lock, charges, monkeypatch, django_capture_on_commit_callbacks
    ):
        session = _session(lock)
        with django_capture_on_commit_callbacks(execute=True):
            _move(session, 40)
            _finished(session, {"action": "text_call", "amount": 150})
        RlSession.no_workspace_objects.filter(id=session.id).update(
            state=RlSession.State.CLOSED, ended_at=timezone.now(), provider_ref="sbx-1"
        )
        monkeypatch.setattr(rl_sessions, "_delete_sandbox", lambda session_id: True)
        with django_capture_on_commit_callbacks(execute=True):
            rl_sessions.sweep_sessions()
        assert [e.amount for e in charges] == [150]


def test_the_credit_check_is_on_the_chat_call_rail_the_charge_lands_on(
    lock, monkeypatch
):
    asked = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(
        harness_usage,
        "check_harness_action",
        lambda organization_id, action: asked.append(action) or {"allowed": True},
    )
    harness_usage.require_rl_credits(lock.environment.organization_id)
    assert asked == ["text_call"]


@pytest.fixture
def sandboxes(request):
    """The fake sandbox provider, under a name that does not shadow the imported fixture."""
    return request.getfixturevalue("provider")


def test_the_relay_charges_a_finished_episode(
    trainer, lock, sandboxes, charges, django_capture_on_commit_callbacks
):
    """Through the trainer's own calls: the terminal answer streamed back is what charges."""
    from simulate.tests.test_rl_front_door import _call, _content, _create, _open

    sid = _open(trainer)
    _create(trainer, sid, {"split": "train", "index": 0})
    sandboxes.server.usage = 120
    with django_capture_on_commit_callbacks(execute=True):
        response = _call(
            trainer, "post", "/call", sid, {"name": "end_conversation", "input": {}}
        )
        _content(response)  # read the stream to its end, as a trainer does
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 120)]
