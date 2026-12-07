"""Blind test evaluation, policy_only: each (test task, trial) is played server-side as its own RL session,
the checkpoint called for each turn. The sandbox and the checkpoint are fakes; the relay, the
record of each call and the reward are the real ones."""

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import requests
import urllib3.exceptions
from django.test import TestCase
from django.utils import timezone

from simulate.models import (
    HarnessLockedVersionMember,
    HostedHarnessSecret,
    RlEvaluation,
    RlEvaluationTrial,
    RlSession,
)
from simulate.services import rl_evaluations, rl_sessions, rl_test_trials
from simulate.tests.test_rl_front_door import BASE, ENV, FakeSandbox, _Response
from simulate.tests.test_rl_front_door import provider as _provider_fixture
from simulate.tests.test_rl_ready_releases import ready as _ready_fixture

pytestmark = pytest.mark.django_db

provider = _provider_fixture
ready = _ready_fixture

KEY = "sk-checkpoint-SENTINEL-po11"
POLICY = {
    "base_url": "https://checkpoint.example.com/v1",
    "api_key": KEY,
    "model": "my-policy",
}


@pytest.fixture(autouse=True)
def evaluations_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(rl_test_trials.time, "sleep", lambda seconds: None)


# Per test: whether the terminal answer is graded, whether the episode has a simulated customer
# (the sandbox then publishes its speech tool), and the speech tool's name when the listing says it.
SANDBOX = {"graded": True, "speaks": True, "speech_tool": None}


@pytest.fixture(autouse=True)
def openai_tools(monkeypatch):
    """The sandbox's tools in OpenAI's format when asked, with ALK's speech tool ``say``; and
    whether its terminal answer is graded, set per test through ``SANDBOX``."""
    SANDBOX.update(graded=True, speaks=True, speech_tool=None)
    handle = FakeSandbox.handle

    def handle_openai(self, method, url, headers, body):
        self.graded = SANDBOX["graded"]
        path, _, query = url.removeprefix(self.URL + "/").partition("?")
        if self.served and path == f"{self.served['environment']}/task_tools":
            if query == "format=openai":
                handle(self, method, url, headers, body)
                return _Response(
                    200,
                    {
                        "tools": [
                            {
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "description": "",
                                    "parameters": parameters,
                                },
                            }
                            for name, parameters in (
                                ("lookup_order", {"type": "object", "properties": {}}),
                                (
                                    SANDBOX["speech_tool"] or "say",
                                    {
                                        "type": "object",
                                        "properties": {"message": {"type": "string"}},
                                        "required": ["message"],
                                    },
                                ),
                            )
                            if SANDBOX["speaks"] or name == "lookup_order"
                        ],
                        "terminal_tool": {"name": "end_conversation", "arg": None},
                        **(
                            {"speech_tool": SANDBOX["speech_tool"]}
                            if SANDBOX["speech_tool"]
                            else {}
                        ),
                    },
                )
        return handle(self, method, url, headers, body)

    monkeypatch.setattr(FakeSandbox, "handle", handle_openai)


@pytest.fixture
def kicked(monkeypatch):
    """Workflows the service started, instead of a scheduler: nothing runs on its own."""
    calls = []
    monkeypatch.setattr(rl_test_trials, "_kick", calls.append)
    monkeypatch.setattr(
        rl_test_trials,
        "_dispatch",
        lambda trial_id, claimed_at: calls.append((trial_id, claimed_at)),
    )
    return calls


class _Checkpoint:
    """The trainer's endpoint: answers each turn from ``script`` (a message dict, or an
    exception class to raise), and keeps what it was sent."""

    def __init__(self, script=None, status=200):
        self.script = list(script or [])
        self.status = status
        self.seen = []
        # The one-token check before the first boot: an HTTP status, or an exception class.
        self.preflight = 200
        self.preflight_headers = {}
        self.preflights = 0

    def post(self, url, json=None, headers=None, **kwargs):
        if (json or {}).get("max_tokens") == 1:
            self.preflights += 1
            # The check reads the status only: streamed, and no body to read.
            assert kwargs.get("stream") is True
            if isinstance(self.preflight, type) and issubclass(
                self.preflight, Exception
            ):
                raise self.preflight("checkpoint down")
            return SimpleNamespace(
                status_code=self.preflight,
                headers=self.preflight_headers,
                close=lambda: None,
            )
        self.seen.append({"url": url, "body": json, "headers": headers, **kwargs})
        step = self.script.pop(0) if self.script else {"content": None}
        if isinstance(step, type) and issubclass(step, Exception):
            raise step("checkpoint fault")
        if step == "read_timeout":
            # Headers came back, then the body stalled past the read timeout.
            def read(size, decode_content=True):
                raise urllib3.exceptions.ReadTimeoutError(None, url, "Read timed out.")

            return SimpleNamespace(
                status_code=200, raw=SimpleNamespace(read=read), close=lambda: None
            )
        payload = __import__("json").dumps({"choices": [{"message": step}]}).encode()
        return SimpleNamespace(
            status_code=self.status,
            raw=SimpleNamespace(read=lambda size, decode_content=True: payload[:size]),
            close=lambda: None,
        )


@pytest.fixture
def checkpoint(monkeypatch):
    fake = _Checkpoint()
    monkeypatch.setattr(
        "agentcc.services.url_safety.build_ssrf_safe_session",
        lambda message, **kwargs: fake,
    )
    return fake


def _test_tasks(lock):
    return sorted(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=lock, split="test"
        ).values_list("scenario__scenario_key", flat=True)
    )


def _start(client, body=None):
    # The request's commit runs its on_commit work (the first kick), as in production.
    with TestCase.captureOnCommitCallbacks(execute=True):
        return _post(client, body)


def _post(client, body=None):
    return client.post(
        f"{BASE}/evaluations",
        json.dumps(
            {
                "env_name": ENV,
                "checkpoint_id": "ckpt-1",
                "mode": "policy_only",
                "policy": POLICY,
                **(body or {}),
            }
        ),
        content_type="application/json",
    )


def _evaluation(response):
    assert response.status_code == 202, response.content
    return RlEvaluation.no_workspace_objects.get(id=response.json()["evaluation_id"])


def _claim(evaluation):
    """Dispatch as ``advance`` does, and return the claimed trials with their claims."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        rl_evaluations.advance_one(evaluation.id)
    return list(
        RlEvaluationTrial.no_workspace_objects.filter(
            evaluation=evaluation, state="running"
        ).order_by("trial_index", "task")
    )


def _play_all(evaluation):
    """Play every trial to its end, as the workers would, and return the evaluation."""
    for _ in range(50):
        claimed = _claim(evaluation)
        if not claimed:
            break
        for trial in claimed:
            rl_test_trials.play_trial(str(trial.id), trial.claimed_at)
    evaluation.refresh_from_db()
    return evaluation


# --- start -----------------------------------------------------------------------------------


def test_one_pending_trial_per_test_task_and_trial(trainer, lock, kicked):
    evaluation = _evaluation(_start(trainer, {"trials": 2}))

    tasks = _test_tasks(lock)
    trials = RlEvaluationTrial.no_workspace_objects.filter(evaluation=evaluation)
    assert sorted((one.task, one.trial_index) for one in trials) == sorted(
        (task, index) for task in tasks for index in range(2)
    )
    assert {one.state for one in trials} == {"pending"}
    assert evaluation.state == "running" and evaluation.started_at is not None
    assert evaluation.total == 2 * len(tasks)
    assert kicked == [str(evaluation.id)]


@pytest.mark.parametrize(
    "body, code",
    [
        (
            {"policy": {k: v for k, v in POLICY.items() if k != "model"}},
            "policy_model_required",
        ),
        ({"task_specs": ["x"]}, "evaluation_tasks_fixed"),
        # What a first-time trainer types: refused for what it is, not as an unknown field.
        ({"tasks": ["x"]}, "evaluation_tasks_fixed"),
        ({"task_ids": ["x"]}, "evaluation_tasks_fixed"),
    ],
)
def test_refusals_create_nothing(trainer, lock, kicked, body, code):
    response = _start(trainer, body)

    assert (response.status_code, response.json()["error"]) == (400, code)
    assert not RlEvaluation.no_workspace_objects.exists()


def test_an_authored_environment_is_refused_until_switched_on(
    trainer, lock, kicked, settings
):
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False

    response = _start(trainer)

    assert (response.status_code, response.json()["error"]) == (
        422,
        "evaluation_mode_unavailable",
    )


def test_dispatch_keeps_to_the_parallelism(trainer, lock, kicked, settings):
    settings.RL_TEST_EVALUATION_PARALLELISM = 2
    evaluation = _evaluation(_start(trainer))

    claimed = _claim(evaluation)
    again = _claim(evaluation)

    assert len(claimed) == 2 and len(again) == 2
    assert len(kicked) == 1 + 2


# --- playing a trial -------------------------------------------------------------------------


def test_a_trial_is_one_test_session_graded_by_the_terminal_tool(
    trainer, lock, provider, checkpoint, kicked, settings
):
    settings.RL_TEST_EVALUATION_PARALLELISM = 1
    checkpoint.script = [
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "lookup_order", "arguments": "{}"},
                }
            ],
        },
        {"content": None},
    ]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.reward) == ("graded", 1.0)
    session = RlSession.no_workspace_objects.get(id=trial.session_id)
    assert session.test_evaluation_id == evaluation.id
    assert (session.split, session.task) == ("test", trial.task)
    assert provider.server.created == {"task_spec": trial.task}
    names = [call["name"] for call in provider.server.calls]
    assert names == ["lookup_order", "end_conversation"]
    # Each call is replay-safe: its own deterministic id.
    assert len({call["task_id"] for call in provider.server.calls}) == 2
    # The checkpoint was asked with its key and the trainer's model, at chat/completions.
    first = checkpoint.seen[0]
    assert first["url"] == "https://checkpoint.example.com/v1/chat/completions"
    assert first["headers"]["Authorization"] == f"Bearer {KEY}"
    assert first["body"]["model"] == "my-policy"
    assert first["allow_redirects"] is False
    # The tools were asked for in OpenAI's format and passed on as they came.
    assert "format=openai" in provider.server.seen_queries
    assert [tool["function"]["name"] for tool in first["body"]["tools"]] == [
        "lookup_order",
        "say",
    ]


def test_the_test_session_is_invisible_to_the_trainer(
    trainer, lock, provider, checkpoint, kicked
):
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)
    trial.refresh_from_db()

    listed = trainer.get(f"{BASE}/sessions")
    one = trainer.get(f"{BASE}/sessions/{trial.session_id}")

    assert str(trial.session_id) not in listed.content.decode()
    assert one.status_code == 404
    for task in _test_tasks(lock):
        assert task not in listed.content.decode()


def test_a_full_evaluation_completes_with_counts_and_a_rate(
    trainer, lock, provider, checkpoint, kicked
):
    evaluation = _play_all(_evaluation(_start(trainer)))

    assert evaluation.state == "completed"
    body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert body["graded"] == body["total"] == len(_test_tasks(lock))
    assert body["pass_rate"] == 1.0
    assert not HostedHarnessSecret.no_workspace_objects.exists()
    assert not RlSession.no_workspace_objects.filter(
        test_evaluation=evaluation, state__in=("open", "starting", "ready")
    ).exists()


def test_an_unreachable_checkpoint_with_no_customer_is_not_charged(
    trainer, lock, provider, checkpoint, kicked
):
    # No simulated customer: no customer turn has run when the checkpoint first fails.
    SANDBOX["speaks"] = False
    # The builtin error is what the SSRF-safe session raises for a host that stopped resolving.
    checkpoint.script = [requests.ConnectionError, ConnectionError]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", "checkpoint_unreachable")
    # No terminal call, so no episode charge.
    assert provider.server.calls == []


def test_a_checkpoint_timeout_after_the_customer_spoke_ends_the_episode(
    trainer, lock, provider, checkpoint, kicked
):
    checkpoint.script = [
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "s1",
                    "type": "function",
                    "function": {"name": "say", "arguments": '{"message": "Hello"}'},
                }
            ],
        },
        requests.Timeout,
        requests.Timeout,
    ]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", "checkpoint_timeout")
    # The customer spoke, so the episode was ended (and charged once) with its terminal call,
    # but its reward is not counted.
    assert [call["name"] for call in provider.server.calls] == [
        "say",
        "end_conversation",
    ]
    assert trial.reward is None


def test_bad_checkpoint_output_is_ungraded(trainer, lock, provider, checkpoint, kicked):
    checkpoint.script = ["not a message"]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", "checkpoint_bad_output")


def test_an_ungraded_episode_is_not_graded(trainer, lock, provider, checkpoint, kicked):
    SANDBOX["graded"] = False
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", "not_graded")


def test_a_repeat_of_the_same_dispatch_does_nothing(
    trainer, lock, provider, checkpoint, kicked
):
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)
    calls = len(provider.server.calls)

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    assert len(provider.server.calls) == calls


# --- stopping --------------------------------------------------------------------------------


def test_revoking_the_key_cancels_the_evaluation(trainer, lock, kicked):
    evaluation = _evaluation(_start(trainer))
    evaluation.api_key.enabled = False
    evaluation.api_key.save(update_fields=["enabled"])

    rl_evaluations.advance_one(evaluation.id)

    evaluation.refresh_from_db()
    assert (evaluation.state, evaluation.stop_reason) == ("canceled", "key_revoked")
    assert evaluation.ungraded_by == {"canceled": evaluation.total}
    assert rl_evaluations.evaluation_view(evaluation)["pass_rate"] is None


def test_unlocking_cancels_the_evaluation(trainer, lock, kicked):
    evaluation = _evaluation(_start(trainer))
    lock.unlocked_at = timezone.now()
    lock.save(update_fields=["unlocked_at"])

    rl_evaluations.advance_one(evaluation.id)

    evaluation.refresh_from_db()
    assert (evaluation.state, evaluation.stop_reason) == ("canceled", "unlocked")


def test_the_deadline_fails_what_is_left(trainer, lock, kicked):
    evaluation = _evaluation(_start(trainer))
    RlEvaluation.no_workspace_objects.filter(id=evaluation.id).update(
        deadline_at=timezone.now() - timedelta(seconds=1)
    )

    rl_evaluations.advance_one(evaluation.id)

    evaluation.refresh_from_db()
    assert (evaluation.state, evaluation.stop_reason) == (
        "failed",
        "evaluation_timeout",
    )
    assert evaluation.ungraded_by == {"evaluation_timeout": evaluation.total}


def test_a_lost_worker_is_retried_once_then_ungraded(trainer, lock, kicked, settings):
    settings.RL_TEST_EVALUATION_PARALLELISM = 1
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    old = timezone.now() - rl_test_trials.LOST_AFTER - timedelta(seconds=1)

    for expected in ("pending", "ungraded"):
        RlEvaluationTrial.no_workspace_objects.filter(id=trial.id).update(
            state="running", claimed_at=old
        )
        rl_test_trials._recover_lost(
            RlEvaluationTrial.no_workspace_objects.select_related("session").get(
                id=trial.id
            )
        )
        trial.refresh_from_db()
        assert trial.state == expected
    assert (trial.attempts, trial.ungraded_code) == (2, "worker_lost")


# --- keys and environments that are refused -------------------------------------------------


def test_a_coding_agent_key_is_refused(lock, user, workspace, kicked):
    from accounts.models.user import OrgApiKey
    from simulate.tests.test_rl_front_door import _Client

    key = OrgApiKey.no_workspace_objects.create(
        name="coding agent",
        organization=workspace.organization,
        workspace=workspace,
        type="coding_agent",
        minted_by=user,
        simulation_environment_id=lock.environment_id,
    )
    client = _Client()
    client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")

    response = _start(client)

    assert response.status_code == 403
    assert response.json()["code"] == "coding_agent_route_refused"
    assert not RlEvaluation.no_workspace_objects.exists()


def test_a_voice_environment_is_refused(trainer, lock, kicked, monkeypatch):
    import simulate.services.hosted_harness as hosted_harness

    monkeypatch.setattr(
        hosted_harness, "_resolve_scenario_modality", lambda job, scenario: "voice"
    )

    response = _start(trainer)

    assert (response.status_code, response.json()["error"]) == (
        422,
        "environment_not_chat",
    )
    assert not RlEvaluation.no_workspace_objects.exists()


def test_no_judge_reason_reaches_the_trainer(
    trainer, lock, provider, checkpoint, kicked
):
    evaluation = _play_all(_evaluation(_start(trainer)))

    body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()

    assert set(body["ungraded_by"]) <= {
        "not_graded",
        "task_unservable",
        "checkpoint_timeout",
        "checkpoint_unreachable",
        "checkpoint_refused",
        "checkpoint_bad_output",
        "sandbox_failed",
        "worker_lost",
        "evaluation_timeout",
        "canceled",
        "out_of_credits",
    }

    def keys(value):
        if isinstance(value, dict):
            for name, inner in value.items():
                yield name
                yield from keys(inner)
        elif isinstance(value, list):
            for inner in value:
                yield from keys(inner)

    # Counts and codes only: no field carries a judge's reasons.
    assert not {"reason", "reasons", "judge_reason", "explanation"} & set(keys(body))


def test_a_customer_opened_episode_is_charged_when_the_checkpoint_fails_at_once(
    trainer, lock, provider, checkpoint, kicked
):
    # The sandbox's real shape: one prompt block, the customer's opening line, and a speech tool.
    checkpoint.script = [requests.ConnectionError, requests.ConnectionError]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", "checkpoint_unreachable")
    # The customer's opening ran, so the episode is ended with its terminal call (one charge).
    assert [call["name"] for call in provider.server.calls] == ["end_conversation"]


def test_the_speech_tool_the_listing_names_is_used(
    trainer, lock, provider, checkpoint, kicked
):
    SANDBOX["speech_tool"] = "talk_to_customer"
    checkpoint.script = [{"content": "Hello, I can help."}, {"content": None}]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    # A plain reply goes to the customer through the named tool.
    names = [call["name"] for call in provider.server.calls]
    assert names[0] == "talk_to_customer"
    assert provider.server.calls[0]["input"] == {"message": "Hello, I can help."}


def test_a_stalled_checkpoint_read_is_a_timeout(
    trainer, lock, provider, checkpoint, kicked
):
    checkpoint.script = ["read_timeout"]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", "checkpoint_timeout")


def test_a_late_worker_never_overwrites_the_attempt_that_replaced_it(
    trainer, lock, provider, checkpoint, kicked, monkeypatch
):
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    reclaimed = timezone.now() + timedelta(seconds=5)
    play = rl_test_trials._play

    def outlived(trial_row, evaluation_row, last_start):
        result = play(trial_row, evaluation_row, last_start)
        # While this worker was still playing, its claim was lost and the trial claimed again.
        RlEvaluationTrial.no_workspace_objects.filter(id=trial_row.id).update(
            claimed_at=reclaimed, attempts=1
        )
        return result

    monkeypatch.setattr(rl_test_trials, "_play", outlived)

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.claimed_at, trial.reward) == ("running", reclaimed, None)


def test_the_organization_runs_a_bounded_number_of_test_trials(
    trainer, lock, kicked, settings
):
    settings.RL_TEST_EVALUATION_PARALLELISM = 4
    settings.RL_TEST_EVALUATION_ORG_SANDBOXES = 3
    first = _evaluation(_start(trainer))
    second = _evaluation(_start(trainer, {"checkpoint_id": "ckpt-2"}))

    _claim(first)
    _claim(second)

    running = RlEvaluationTrial.no_workspace_objects.filter(state="running").count()
    assert running == 3
    assert RlEvaluationTrial.no_workspace_objects.filter(
        evaluation=second, state="pending"
    ).exists()


def test_the_speech_tool_is_the_last_match_after_the_world_tools():
    say = {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": ["message"],
    }
    tools = [
        {"type": "function", "function": {"name": "say", "parameters": say}},
        {"type": "function", "function": {"name": "say_", "parameters": say}},
    ]

    assert rl_test_trials._speech_of({}, tools) == "say_"


def test_a_worker_that_settles_during_recovery_keeps_its_outcome(
    trainer, lock, provider, checkpoint, kicked
):
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    stale = RlEvaluationTrial.no_workspace_objects.select_related("session").get(
        id=trial.id
    )
    # The old worker settles after recovery read the row and before it wrote.
    RlEvaluationTrial.no_workspace_objects.filter(id=trial.id).update(
        state="graded", reward=1.0
    )

    rl_test_trials._recover_lost(stale)

    trial.refresh_from_db()
    assert (trial.state, trial.reward, trial.attempts) == ("graded", 1.0, 0)


def test_a_claim_too_old_to_fit_the_budget_is_handed_back_unplayed(
    trainer, lock, provider, checkpoint, kicked
):
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    # The activity started long after the claim: the queue was backed up.
    old = timezone.now() - timedelta(seconds=2000)
    RlEvaluationTrial.no_workspace_objects.filter(id=trial.id).update(claimed_at=old)

    rl_test_trials.play_trial(str(trial.id), old)

    trial.refresh_from_db()
    # Handed back with no attempt spent, then claimed afresh by the advance that follows.
    assert trial.attempts == 0
    assert trial.claimed_at is None or trial.claimed_at > old + timedelta(seconds=1000)
    assert checkpoint.seen == []


def test_trials_waiting_for_a_test_place_are_shown_as_waiting(
    trainer, lock, kicked, settings
):
    settings.RL_TEST_EVALUATION_ORG_SANDBOXES = 1
    evaluation = _evaluation(_start(trainer))
    _claim(evaluation)
    evaluation.refresh_from_db()

    view = rl_evaluations.evaluation_view(evaluation)

    pending = RlEvaluationTrial.no_workspace_objects.filter(
        evaluation=evaluation, state="pending"
    ).count()
    running = RlEvaluationTrial.no_workspace_objects.filter(
        evaluation=evaluation, state="running"
    ).count()
    assert pending > 0
    assert running == 1
    assert view["waiting"] == pending
    assert view["running"] == running
    # Trials still playing or not started are not ungraded: none has finished yet.
    assert view["ungraded"] == 0
    assert (
        view["graded"] + view["ungraded"] + view["running"] + view["waiting"]
        == view["total"]
    )


@pytest.mark.parametrize(
    "down, code",
    [
        (requests.ConnectionError, "checkpoint_unreachable"),
        # What the SSRF-safe session raises for a host that does not resolve.
        (ConnectionError, "checkpoint_unreachable"),
        (requests.Timeout, "checkpoint_unreachable"),
        (503, "checkpoint_unreachable"),
        (401, "checkpoint_refused"),
    ],
)
def test_a_down_checkpoint_fails_the_evaluation_before_any_sandbox_boots(
    trainer, lock, provider, checkpoint, kicked, monkeypatch, down, code
):
    monkeypatch.setattr(rl_test_trials, "CHECKPOINT_RETRY_SECONDS", 0)
    checkpoint.preflight = down
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    evaluation.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", code)
    assert evaluation.stop_reason == code
    # Every unplayed trial is ungraded with the same code; the ones already claimed end on
    # their own when their worker sees the stop.
    assert set(evaluation.trial_rows.values_list("state", "ungraded_code")) <= {
        ("ungraded", code),
        ("running", ""),
    }
    assert not evaluation.trial_rows.filter(state="pending").exists()
    # One check (a fault is retried once, a refusal is not), and no sandbox: nothing booted,
    # nothing charged.
    assert checkpoint.preflights == (1 if code == "checkpoint_refused" else 2)
    assert checkpoint.seen == []


def test_mid_episode_stop_after_customer_turn_charges_once(
    trainer,
    lock,
    provider,
    checkpoint,
    monkeypatch,
    kicked,
    django_capture_on_commit_callbacks,
):
    """A mid-episode _Stop after at least one customer turn still bills once."""
    emitted: list[Any] = []
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False, raising=False)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    monkeypatch.setattr(
        rl_test_trials,
        "_ask",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            rl_test_trials._Stop("key_revoked")
        ),
    )

    with django_capture_on_commit_callbacks(execute=True):
        rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    assert [(e.event_type, e.amount) for e in emitted] == [("text_call", 1)]


def test_lost_worker_after_customer_turn_charges_once_and_infra_fault_does_not(
    trainer, lock, provider, monkeypatch, kicked, django_capture_on_commit_callbacks
):
    """LOST_AFTER recovery charges once if a customer turn ran; Platform/E2B faults never charge."""
    emitted: list[Any] = []
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False, raising=False)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    session = RlSession.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        locked_version=lock,
        sandbox_token="t",
        last_seen_at=timezone.now(),
        expires_at=timezone.now(),
        task="refund-within-window",
        test_evaluation=evaluation,
    )
    rl_sessions.mark_customer_turn(session)
    old = timezone.now() - rl_test_trials.LOST_AFTER - timedelta(seconds=1)
    RlEvaluationTrial.no_workspace_objects.filter(id=trial.id).update(
        state="running", claimed_at=old, session=session
    )

    with django_capture_on_commit_callbacks(execute=True):
        rl_test_trials._recover_lost(
            RlEvaluationTrial.no_workspace_objects.select_related("session").get(
                id=trial.id
            )
        )

    assert [(e.event_type, e.amount) for e in emitted] == [("text_call", 1)]

    # Platform/E2B infra fault never charges even if a customer turn had run.
    emitted.clear()
    trial2 = _claim(evaluation)[0]
    monkeypatch.setattr(
        rl_test_trials,
        "_ask",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            rl_test_trials._PlatformFault("sandbox_failed")
        ),
    )
    with django_capture_on_commit_callbacks(execute=True):
        rl_test_trials.play_trial(str(trial2.id), trial2.claimed_at)
    assert emitted == []
    assert provider.server is None
    assert (
        not RlSession.no_workspace_objects.filter(test_evaluation=evaluation)
        .exclude(boot_started_at=None)
        .exists()
    )


@pytest.mark.parametrize(
    ("retry_after", "seconds"),
    [({"Retry-After": "60"}, 60), ({}, 30), ({"Retry-After": "9999"}, 300)],
)
def test_a_rate_limited_checkpoint_waits_instead_of_failing_the_evaluation(
    trainer, lock, provider, checkpoint, kicked, monkeypatch, retry_after, seconds
):
    monkeypatch.setattr(rl_test_trials, "CHECKPOINT_RETRY_SECONDS", 0)
    checkpoint.preflight = 429
    checkpoint.preflight_headers = retry_after
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    before = timezone.now()

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    evaluation.refresh_from_db()
    # Back to pending with no attempt spent, until the checkpoint's own Retry-After.
    assert (trial.state, trial.attempts, trial.session_id) == ("pending", 0, None)
    assert abs((trial.not_before - before).total_seconds() - seconds) < 5
    assert evaluation.state == "running" and not evaluation.stop_reason
    assert checkpoint.preflights == 2
    assert provider.server is None


def test_a_checkpoint_that_answers_the_check_is_played_and_checked_only_until_a_grade(
    trainer, lock, provider, checkpoint, kicked
):
    checkpoint.preflight = 400  # up, but refuses max_tokens
    evaluation = _evaluation(_start(trainer))
    first = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(first.id), first.claimed_at)

    first.refresh_from_db()
    assert first.state == "graded"
    assert checkpoint.preflights == 1
    assert evaluation.trial_rows.filter(state="graded").exists()


def _isolation_outage_after(monkeypatch, served: int) -> list:
    """Boot the first ``served`` sessions as usual, then let A1's real /health check
    report ``isolation: unavailable`` so ``boot()`` records ``sandbox_isolation_unavailable``
    and ``session_of`` raises the real 410 refusal."""
    asked = []
    real_ensure = rl_test_trials.rl_sessions.ensure_booting
    orig_handle = FakeSandbox.handle

    def ensure_booting(session):
        if session.id not in asked:
            asked.append(session.id)
        return real_ensure(session)

    def custom_health(self, method, url, headers, body):
        if url.removeprefix(FakeSandbox.URL + "/").partition("?")[0] == "health":
            if len(asked) > served:
                return _Response(200, {"status": "ok", "isolation": "unavailable"})
            return _Response(200, {"status": "ok", "isolation": "per_user"})
        return orig_handle(self, method, url, headers, body)

    monkeypatch.setattr(rl_test_trials.rl_sessions, "ensure_booting", ensure_booting)
    monkeypatch.setattr(FakeSandbox, "handle", custom_health)
    return asked


def test_an_isolation_outage_stops_the_evaluation_and_gives_its_place_back(
    trainer, lock, provider, checkpoint, kicked, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_PARALLELISM = 1
    asked = _isolation_outage_after(monkeypatch, served=0)

    evaluation = _play_all(_evaluation(_start(trainer)))

    assert (
        len(asked) == 1
    )  # one sandbox for the outage, no retry, no other trial booted
    assert (evaluation.state, evaluation.stop_reason) == (
        "failed",
        "sandbox_isolation_unavailable",
    )
    assert set(evaluation.trial_rows.values_list("state", "ungraded_code")) == {
        ("ungraded", "sandbox_isolation_unavailable")
    }
    assert not rl_evaluations._counted(
        RlEvaluation.no_workspace_objects.filter(id=evaluation.id)
    ).exists()


def test_an_isolation_outage_mid_evaluation_keeps_the_graded_trials_and_shows_no_rate(
    trainer, lock, provider, checkpoint, kicked, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_PARALLELISM = 1
    asked = _isolation_outage_after(monkeypatch, served=3)

    evaluation = _play_all(_evaluation(_start(trainer)))

    assert len(asked) == 4
    assert (evaluation.state, evaluation.stop_reason) == (
        "failed",
        "sandbox_isolation_unavailable",
    )
    graded = evaluation.trial_rows.filter(state="graded")
    assert graded.count() == 3
    assert all(reward is not None for reward in graded.values_list("reward", flat=True))
    assert set(
        evaluation.trial_rows.exclude(state="graded").values_list(
            "state", "ungraded_code"
        )
    ) == {("ungraded", "sandbox_isolation_unavailable")}
    assert not rl_evaluations._counted(
        RlEvaluation.no_workspace_objects.filter(id=evaluation.id)
    ).exists()
    body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert (body["graded"], body["pass_rate"], body["pass_rate_wilson_95"]) == (
        3,
        None,
        None,
    )


def test_isolation_outage_with_graded_trials_returns_daily_and_target_cap_slots(
    trainer, lock, provider, checkpoint, kicked, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_PARALLELISM = 1
    settings.RL_TEST_EVALUATIONS_PER_DAY = 1
    settings.RL_TEST_EVALUATIONS_PER_TARGET = 1
    _isolation_outage_after(monkeypatch, served=2)

    evaluation = _play_all(_evaluation(_start(trainer)))
    assert (evaluation.state, evaluation.stop_reason) == (
        "failed",
        "sandbox_isolation_unavailable",
    )
    assert evaluation.graded == 2
    assert not rl_evaluations._counted(
        RlEvaluation.no_workspace_objects.filter(id=evaluation.id)
    ).exists()

    # Both the daily and per-target cap slots are returned, so a retry can start.
    retry = _start(trainer)
    assert retry.status_code == 202


def test_playable_stops_when_ready_world_becomes_withheld(
    trainer,
    ready,
    checkpoint,
    kicked,
    settings,  # noqa: F811
):
    response = _start(
        trainer,
        {"env_name": f"{ready.environment.name}@{ready.name}"},
    )
    assert response.status_code == 202
    evaluation = RlEvaluation.no_workspace_objects.get(
        id=response.json()["evaluation_id"]
    )

    settings.RL_READY_WITHHELD = [f"{ready.environment.name}@{ready.name}"]
    with pytest.raises(rl_test_trials._Stop, match="release_removed"):
        rl_test_trials._playable(evaluation)
