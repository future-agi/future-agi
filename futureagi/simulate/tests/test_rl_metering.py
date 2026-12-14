"""RL training uses the simulation's own usage rules: the credit check is the simulation's check,
and a finished episode's charge is the sandbox's usage record, put on the billing rail as a
simulation call's is."""

import json
from typing import Any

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

_REFUSED = {
    "allowed": False,
    "reason": "Your credits are used up.",
    "error_code": "FREE_TIER_LIMIT",
}


@pytest.fixture(autouse=True)
def _explicit_integration_encryption_key(settings):
    from cryptography.fernet import Fernet

    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False


@pytest.fixture
def out_of_credits(monkeypatch):
    """The organization's plan refuses a call, as the usage service answers it."""
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(
        harness_usage, "check_harness_action", lambda organization_id, action: _REFUSED
    )
    monkeypatch.setattr(
        rl_sessions, "check_harness_action", lambda organization_id, action: _REFUSED
    )


@pytest.fixture
def charges(monkeypatch):
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False, raising=False)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
    return emitted


def _record(amount, **extra):
    return {
        "action": "text_call",
        "scenario_key": "ep-1",
        "amount": amount,
        "funding": "platform",
        "outcome": "completed",
        "failure_domain": None,
        "occurred_at": "2026-12-03T10:00:00+00:00",
        **extra,
    }


def _finished(session, usage, graded=True, reward=1.0):
    answer = {
        "ok": True,
        "output": {
            "blocks": [],
            "reward": reward if graded else None,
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


def test_a_lock_refused_by_the_simulations_own_check_is_402(trainer, lock, monkeypatch):
    """With a lock, the simulation's ``require_harness_call_usage`` on the environment's job
    decides; its refusal reaches the trainer as 402 out_of_credits, not retryable."""
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

    def refuse(job):
        assert job.id == lock.environment.id
        raise UsageLimitExceeded(
            CheckResult(allowed=False, reason="Your credits are used up.")
        )

    monkeypatch.setattr(rl_sessions, "require_harness_call_usage", refuse)
    response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV, **STREAM)
    assert response.status_code == 402
    body = json.loads(response.content)
    assert (body["error"], body["retryable"]) == ("out_of_credits", False)
    assert "Your credits are used up." in body["message"]
    assert not RlSession.no_workspace_objects.exists()


def test_a_voice_environment_is_refused_at_open(trainer, lock, monkeypatch):
    """RL episodes are chat, so a voice environment is refused before anything is checked or
    made, as train-my-model refuses it."""
    import simulate.services.hosted_harness as hosted_harness

    monkeypatch.setattr(
        hosted_harness, "_resolve_scenario_modality", lambda job, scenario: "voice"
    )
    response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV, **STREAM)
    assert response.status_code == 422
    assert json.loads(response.content)["error"] == "environment_not_chat"
    assert not RlSession.no_workspace_objects.exists()


def test_a_ready_environment_is_checked_on_the_chat_rail(monkeypatch):
    asked: list[str] = []

    def check(organization_id, action):
        asked.append(action)
        return {"allowed": True}

    monkeypatch.setattr(rl_sessions, "check_harness_action", check)
    rl_sessions.require_rl_usage(None, "org-1")
    assert asked == ["text_call"]


def test_a_finished_episode_puts_the_sandboxs_record_on_the_rail_once(
    lock, charges, django_capture_on_commit_callbacks
):
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(150))
    with django_capture_on_commit_callbacks(execute=True):
        # The terminal answer replayed: the record is already finished, so nothing more is charged.
        _finished(session, _record(150))
    assert len(charges) == 1
    event = charges[0]
    assert (event.event_type, event.amount, event.org_id) == (
        "text_call",
        150,
        str(lock.environment.organization_id),
    )
    assert (
        event.properties["source"],
        event.properties["scenario_key"],
        event.properties["funding"],
        event.properties["outcome"],
    ) == ("rl_session", "refund-within-window", "platform", "completed")


def test_a_second_terminal_answer_keeps_the_first_reward_and_charges_once(
    lock, charges, django_capture_on_commit_callbacks
):
    """A trainer that finishes, then sends a better terminal answer, keeps the first result."""
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(150), reward=0.0)
    first = RlSession.no_workspace_objects.get(id=session.id)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(150), reward=1.0)
    after = RlSession.no_workspace_objects.get(id=session.id)
    assert (after.reward, after.finished_at) == (0.0, first.finished_at)
    assert len(charges) == 1


def test_ungraded_no_record_or_nothing_used_is_charged_one_unit(
    lock, charges, django_capture_on_commit_callbacks
):
    """The sandbox runs the customer's code, so it cannot make a finished episode free."""
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), None, graded=False)
        _finished(_session(lock), _record(0), graded=False)
    assert [(e.event_type, e.amount) for e in charges] == [
        ("text_call", 1),
        ("text_call", 1),
    ]


def test_a_replaced_zero_keeps_a_customer_funded_record_as_customer_funded(
    lock, charges, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), _record(0, funding="customer"), graded=False)
    assert [(e.amount, e.properties["funding"]) for e in charges] == [(1, "customer")]


def test_judge_only_or_zero_simulator_tokens_charges_once_when_graded(
    lock, charges, django_capture_on_commit_callbacks
):
    """Once a judge call ran, a judge-only episode or 0 simulator tokens still charges,
    and a sandbox-claimed platform failure domain cannot waive billing."""
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

    domain = sorted(PLATFORM_FAILURE_DOMAINS)[0]
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), None, graded=True)
        _finished(_session(lock), _record(0), graded=True)
        _finished(
            _session(lock),
            _record(0, outcome="failed", failure_domain=domain),
            graded=True,
        )
    assert [(e.event_type, e.amount) for e in charges] == [
        ("text_call", 1),
        ("text_call", 1),
        ("text_call", 1),
    ]


def test_a_platform_failure_is_not_charged(
    lock, charges, django_capture_on_commit_callbacks
):
    """Only a server-observed platform failure waives billing; a sandbox-claimed
    platform failure domain in the SSE answer is untrusted and still billed."""
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

    domain = sorted(PLATFORM_FAILURE_DOMAINS)[0]
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), _record(150, outcome="failed", failure_domain=domain))
    assert len(charges) == 1
    assert charges[0].amount == 150
    assert charges[0].properties["failure_domain"] == "agent"

    charges.clear()
    with django_capture_on_commit_callbacks(execute=True):
        rl_sessions._emit_episode_usage(
            _session(lock),
            _record(150, outcome="failed", failure_domain=domain),
            billable=True,
            server_platform_failure=True,
        )
    assert charges == []


def test_funding_outcome_and_domain_come_from_the_record(
    lock, charges, django_capture_on_commit_callbacks
):
    """A customer-funded call that failed on the agent's side is charged as the record says."""
    with django_capture_on_commit_callbacks(execute=True):
        _finished(
            _session(lock),
            _record(80, funding="customer", outcome="failed", failure_domain="agent"),
        )
    assert len(charges) == 1
    event = charges[0]
    assert (event.event_type, event.amount) == ("text_call", 80)
    assert (
        event.properties["funding"],
        event.properties["outcome"],
        event.properties["failure_domain"],
    ) == ("customer", "failed", "agent")


@pytest.mark.parametrize(
    "bad",
    [
        {"action": "voice_call"},
        {"action": "agent_fix"},
        {"amount": 150.7},
        {"amount": -5},
        {"action": None},
        {"funding": "someone"},
        {"outcome": "failed"},
    ],
    ids=[
        "voice",
        "unknown-action",
        "fractional",
        "negative",
        "no-action",
        "funding",
        "no-domain",
    ],
)
def test_a_record_the_simulations_serializer_refuses_charges_nothing_and_never_raises(
    lock, charges, django_capture_on_commit_callbacks, bad
):
    """A malformed sandbox record never raises; when the episode was graded,
    server-authoritative billing still records the minimum charge."""
    record = {**_record(150), **bad}
    if "action" in bad and bad["action"] is None:
        record.pop("action")
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, record)
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 1)]
    session.refresh_from_db()
    assert session.finished_at is not None


def test_cleaning_up_a_sandbox_charges_nothing(
    lock, charges, monkeypatch, django_capture_on_commit_callbacks
):
    """Only the sandbox's own record on a finished episode bills; the sweep never does."""
    session = _session(lock)
    RlSession.no_workspace_objects.filter(id=session.id).update(
        state=RlSession.State.CLOSED, ended_at=timezone.now(), provider_ref="sbx-1"
    )
    monkeypatch.setattr(
        rl_sessions, "_delete_sandbox", lambda session_id, **_kwargs: True
    )
    with django_capture_on_commit_callbacks(execute=True):
        rl_sessions.sweep_sessions()
    assert charges == []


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
