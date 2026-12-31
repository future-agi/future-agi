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

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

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
        if isinstance(step, bytes):
            # A raw body, sent as is.
            payload = step
        else:
            payload = (
                __import__("json").dumps({"choices": [{"message": step}]}).encode()
            )
        body = __import__("io").BytesIO(payload)
        return SimpleNamespace(
            status_code=self.status,
            raw=SimpleNamespace(read=lambda size, decode_content=True: body.read(size)),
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


def test_oversized_reencoded_checkpoint_payload_is_checkpoint_bad_output_and_billed_once(
    trainer, lock, provider, checkpoint, kicked
):
    # ~800 KiB UTF-8 of non-ASCII fits under MAX_CHECKPOINT_BYTES, but json.dumps(ensure_ascii=True)
    # expands each character to \uXXXX (~2.4 MiB) past sandbox_relay.MAX_REQUEST_BYTES.
    raw = json.dumps(
        {
            "choices": [
                {
                    "message": _call(
                        {
                            "name": "say",
                            "arguments": json.dumps(
                                {"message": "é" * 400_000}, ensure_ascii=False
                            ),
                        }
                    )
                }
            ]
        },
        ensure_ascii=False,
    ).encode()
    assert len(raw) < rl_test_trials.MAX_CHECKPOINT_BYTES
    checkpoint.script = [raw]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code, trial.attempts) == (
        "ungraded",
        "checkpoint_bad_output",
        0,
    )
    assert [call["name"] for call in provider.server.calls] == ["end_conversation"]


def test_bad_checkpoint_output_is_ungraded(trainer, lock, provider, checkpoint, kicked):
    checkpoint.script = ["not a message"]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", "checkpoint_bad_output")


def _call(function):
    return {
        "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": function}],
    }


@pytest.mark.parametrize(
    "step",
    [
        pytest.param(
            _call({"name": "say", "arguments": {"message": "Hi"}}),
            id="object_arguments",
        ),
        pytest.param(_call("say"), id="function_not_a_dict"),
        pytest.param(
            {"content": None, "tool_calls": "say"}, id="tool_calls_not_a_list"
        ),
        pytest.param(b"[" * 500000, id="deeply_nested_body"),
    ],
)
def test_unparseable_checkpoint_output_is_the_checkpoints_fault(
    trainer, lock, provider, checkpoint, kicked, step
):
    # Output that does not parse is the trainer's side: ungraded at once as bad output, never
    # retried or settled as a platform failure (which would give the test place back).
    checkpoint.script = [step]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", "checkpoint_bad_output")
    assert trial.attempts == 0


def test_deeply_nested_tool_arguments_are_answered_as_invalid(
    trainer, lock, provider, checkpoint, kicked
):
    # Arguments too deep to parse get the same tool error as any unparseable arguments; the
    # episode goes on and is not a platform failure.
    checkpoint.script = [
        _call({"name": "say", "arguments": "[" * 500000}),
        {"content": None},
    ]
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert trial.state != "pending"
    assert trial.ungraded_code != "sandbox_failed"
    assert len(checkpoint.seen) == 2
    tool_replies = [
        m for m in checkpoint.seen[1]["body"]["messages"] if m["role"] == "tool"
    ]
    assert [json.loads(m["content"]) for m in tool_replies] == [
        {"error": "invalid_arguments"}
    ]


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
        "checkpoint_busy",
        "checkpoint_unreadable",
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
    """LOST_AFTER recovery and Platform/E2B faults never charge; only the retried graded run charges."""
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

    assert emitted == []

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


def test_an_isolation_outage_above_the_coverage_floor_gives_the_place_back(
    trainer, lock, provider, checkpoint, kicked, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_PARALLELISM = 1
    settings.RL_TEST_EVALUATION_MIN_COVERAGE_PERCENT = 50
    _isolation_outage_after(monkeypatch, served=4)

    evaluation = _play_all(_evaluation(_start(trainer)))

    assert (evaluation.state, evaluation.stop_reason) == (
        "failed",
        "sandbox_isolation_unavailable",
    )
    assert evaluation.graded == 4
    assert evaluation.graded >= evaluation.total * 0.5
    assert not rl_evaluations._counted(
        RlEvaluation.no_workspace_objects.filter(id=evaluation.id)
    ).exists()


def test_an_isolation_outage_with_trainer_codes_keeps_the_place(
    trainer, lock, provider, checkpoint, kicked, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_PARALLELISM = 1
    settings.RL_TEST_EVALUATION_MIN_COVERAGE_PERCENT = 50
    _isolation_outage_after(monkeypatch, served=2)

    evaluation = _play_all(_evaluation(_start(trainer)))
    RlEvaluation.no_workspace_objects.filter(id=evaluation.id).update(
        ungraded_by={
            "checkpoint_unreachable": 1,
            "sandbox_isolation_unavailable": 1,
        }
    )

    assert (evaluation.state, evaluation.stop_reason) == (
        "failed",
        "sandbox_isolation_unavailable",
    )
    assert evaluation.graded == 2
    assert evaluation.graded < evaluation.total * 0.5
    assert rl_evaluations._counted(
        RlEvaluation.no_workspace_objects.filter(id=evaluation.id)
    ).exists()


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


def test_advance_stops_running_evaluation_when_ready_world_becomes_withheld(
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
    rl_test_trials.advance(evaluation)
    evaluation.refresh_from_db()

    assert (evaluation.state, evaluation.stop_reason) == (
        RlEvaluation.State.CANCELED,
        "release_removed",
    )


def test_release_removed_canceled_evaluation_returns_cap_slot(
    trainer,
    ready,
    checkpoint,
    kicked,
    settings,  # noqa: F811
):
    settings.RL_TEST_EVALUATIONS_PER_DAY = 1
    settings.RL_TEST_EVALUATIONS_PER_TARGET = 1
    env_name = f"{ready.environment.name}@{ready.name}"
    response = _start(trainer, {"env_name": env_name})
    assert response.status_code == 202
    evaluation = RlEvaluation.no_workspace_objects.get(
        id=response.json()["evaluation_id"]
    )

    settings.RL_READY_WITHHELD = [env_name]
    rl_test_trials._begin_stop(evaluation, "release_removed")
    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()
    assert (evaluation.state, evaluation.stop_reason) == (
        RlEvaluation.State.CANCELED,
        "release_removed",
    )
    assert not rl_evaluations._counted(
        RlEvaluation.no_workspace_objects.filter(id=evaluation.id)
    ).exists()

    # Restoring the release allows a new evaluation without losing the cap slot.
    settings.RL_READY_WITHHELD = []
    retry = _start(trainer, {"env_name": env_name})
    assert retry.status_code == 202


def test_release_removed_above_the_coverage_floor_gives_the_place_back(
    trainer,
    ready,
    checkpoint,
    kicked,
    settings,  # noqa: F811
):
    settings.RL_TEST_EVALUATION_MIN_COVERAGE_PERCENT = 50
    env_name = f"{ready.environment.name}@{ready.name}"
    evaluation = _evaluation(_start(trainer, {"env_name": env_name}))
    RlEvaluation.no_workspace_objects.filter(id=evaluation.id).update(
        state=RlEvaluation.State.CANCELED,
        stop_reason="release_removed",
        graded=4,
        total=6,
    )
    assert not rl_evaluations._counted(
        RlEvaluation.no_workspace_objects.filter(id=evaluation.id)
    ).exists()


def test_release_removed_with_trainer_codes_keeps_the_place(
    trainer,
    ready,
    checkpoint,
    kicked,
    settings,  # noqa: F811
):
    settings.RL_TEST_EVALUATION_MIN_COVERAGE_PERCENT = 50
    env_name = f"{ready.environment.name}@{ready.name}"
    evaluation = _evaluation(_start(trainer, {"env_name": env_name}))
    RlEvaluation.no_workspace_objects.filter(id=evaluation.id).update(
        state=RlEvaluation.State.CANCELED,
        stop_reason="release_removed",
        graded=1,
        total=6,
        ungraded_by={"checkpoint_unreachable": 1},
    )
    assert rl_evaluations._counted(
        RlEvaluation.no_workspace_objects.filter(id=evaluation.id)
    ).exists()


def test_running_policy_only_hides_passed_failed_and_omits_episode_id_header(
    trainer, lock, provider, checkpoint, kicked
):
    evaluation = _evaluation(_start(trainer))
    running_view = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert running_view["state"] == "running"
    assert running_view["passed"] is None
    assert running_view["failed"] is None

    trial = _claim(evaluation)[0]
    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)
    assert checkpoint.seen
    for req in checkpoint.seen:
        header_names = {k.lower() for k in (req.get("headers") or {})}
        assert "x-fi-episode-id" not in header_names


def test_slow_drip_checkpoint_aborts_at_total_deadline_and_closes_socket(
    trainer, lock, monkeypatch, settings
):
    import socket
    import threading
    import time

    settings.RL_TEST_EVALUATION_CHECKPOINT_TIMEOUT_SECONDS = 0.25
    monkeypatch.setattr(rl_test_trials, "CHECKPOINT_RETRY_SECONDS", 0)
    monkeypatch.setattr(
        "agentcc.services.url_safety.build_ssrf_safe_session",
        lambda message, **kwargs: requests.Session(),
    )

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    closed_by_client = threading.Event()

    def _serve():
        conn, _ = server.accept()
        try:
            conn.settimeout(1.0)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n"
            )
            stop_drip = threading.Event()
            for _ in range(40):
                conn.sendall(b"x")
                stop_drip.wait(0.05)
        except (BrokenPipeError, ConnectionResetError, OSError):
            closed_by_client.set()
        finally:
            conn.close()
            server.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()

    evaluation = RlEvaluation(
        policy_base_url=f"http://127.0.0.1:{port}",
        policy_model="m",
    )
    trial = RlEvaluationTrial(evaluation=evaluation, task="t", trial_index=0)
    started_at = time.monotonic()
    with pytest.raises(rl_test_trials._CheckpointFault) as exc:
        rl_test_trials._ask(evaluation, "k", trial, [], [])
    elapsed = time.monotonic() - started_at

    assert exc.value.code == "checkpoint_timeout"
    assert elapsed < 1.2
    thread.join(timeout=2.0)
    assert closed_by_client.is_set()


def test_all_sandbox_failed_policy_only_finalizes_failed_refunds_cap_and_allows_retry(
    trainer, lock, provider, checkpoint, kicked
):
    from simulate.services.rl_evaluations import _counted

    first_res = _start(trainer)
    assert first_res.status_code == 202
    evaluation = _evaluation(first_res)
    evaluation.trial_rows.update(state="ungraded", ungraded_code="sandbox_failed")

    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()

    assert evaluation.state == "failed"
    assert evaluation.stop_reason == "sandbox_failed"
    assert _counted(RlEvaluation.no_workspace_objects.all()).count() == 0

    retry_res = _start(trainer)
    assert retry_res.status_code == 202
    assert retry_res.json()["evaluation_id"] != str(evaluation.id)


def test_trial_cut_off_by_deadline_is_ungraded_evaluation_timeout(
    trainer, lock, provider, checkpoint, kicked
):
    import time

    evaluation = _evaluation(_start(trainer))
    evaluation.deadline_at = timezone.now() + timedelta(seconds=0.15)
    evaluation.save(update_fields=["deadline_at"])

    def _expire_on_turn(*args, **kwargs):
        time.sleep(0.2)
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "lookup_order",
                        "arguments": '{"order_id": "1"}',
                    },
                },
            ],
        }

    checkpoint.script = []
    from unittest.mock import patch

    trial = _claim(evaluation)[0]
    with patch.object(rl_test_trials, "_ask", side_effect=_expire_on_turn):
        rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code) == ("ungraded", "evaluation_timeout")


def test_mid_run_429_before_any_customer_turn_waits_instead_of_failing_trial(
    trainer, lock, provider, checkpoint, kicked, monkeypatch
):
    # No simulated customer, so nothing billable has run: the trial waits for the checkpoint.
    SANDBOX["speaks"] = False
    monkeypatch.setattr(rl_test_trials, "CHECKPOINT_RETRY_SECONDS", 0)
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    # Preflight passes (200), then _ask gets 429 twice.
    checkpoint.status = 429
    checkpoint.script = [{"content": None}, {"content": None}]
    orig_post = checkpoint.post

    def _post_with_headers(url, json=None, headers=None, **kwargs):
        resp = orig_post(url, json=json, headers=headers, **kwargs)
        if (json or {}).get("max_tokens") != 1:
            resp.headers = {"Retry-After": "12"}
        return resp

    monkeypatch.setattr(checkpoint, "post", _post_with_headers)
    before = timezone.now()
    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.attempts, trial.session_id) == ("pending", 0, None)
    assert abs((trial.not_before - before).total_seconds() - 12) < 5


def test_a_speaking_world_429_wait_requeues_charges_once_and_grades_cleanly(
    trainer,
    lock,
    provider,
    checkpoint,
    kicked,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    # A speaking world's turn-1 429 honours Retry-After within the wait budget, charges the
    # interrupted session once, requeues, and grades cleanly when the checkpoint recovers.
    monkeypatch.setattr(rl_test_trials, "CHECKPOINT_RETRY_SECONDS", 0)
    emitted = []
    monkeypatch.setattr(
        rl_sessions, "_emit_usage_event", lambda **kw: emitted.append(kw)
    )
    busy = True
    orig_post = checkpoint.post

    def _busy_once(url, json=None, headers=None, **kwargs):
        resp = orig_post(url, json=json, headers=headers, **kwargs)
        if busy and (json or {}).get("max_tokens") != 1:
            resp.status_code = 429
            resp.headers = {"Retry-After": "12"}
        return resp

    monkeypatch.setattr(checkpoint, "post", _busy_once)
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    before = timezone.now()

    with django_capture_on_commit_callbacks(execute=True):
        rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.attempts, trial.busy_waits, trial.session_id) == (
        "pending",
        0,
        1,
        None,
    )
    assert abs((trial.not_before - before).total_seconds() - 12) < 5
    assert len(emitted) == 1

    busy = False
    trial.not_before = timezone.now() - timedelta(seconds=1)
    trial.save(update_fields=["not_before"])
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.reward, trial.ungraded_code) == ("graded", 1.0, "")


def test_a_busy_checkpoint_after_the_customer_spoke_ends_the_episode_as_its_fault(
    trainer, lock, provider, checkpoint, kicked, monkeypatch
):
    # Once the per-trial wait budget is spent, a 429 after the customer spoke ends the trial
    # as the checkpoint's, charged once by the terminal call.
    monkeypatch.setattr(rl_test_trials, "CHECKPOINT_RETRY_SECONDS", 0)
    checkpoint.script = [
        _call({"name": "say", "arguments": '{"message": "Hello"}'}),
        {"content": None},
        {"content": None},
    ]
    orig_post = checkpoint.post

    def _busy_after_first_turn(url, json=None, headers=None, **kwargs):
        resp = orig_post(url, json=json, headers=headers, **kwargs)
        if (json or {}).get("max_tokens") != 1 and len(checkpoint.seen) > 1:
            resp.status_code = 429
            resp.headers = {"Retry-After": "12"}
        return resp

    monkeypatch.setattr(checkpoint, "post", _busy_after_first_turn)
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    trial.busy_waits = rl_test_trials.MAX_CHECKPOINT_WAITS
    trial.save(update_fields=["busy_waits"])

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert (trial.state, trial.ungraded_code, trial.attempts) == (
        "ungraded",
        "checkpoint_busy",
        0,
    )
    assert [call["name"] for call in provider.server.calls] == [
        "say",
        "end_conversation",
    ]
    assert trial.checkpoint_asked_at is not None


def test_play_trial_settles_before_close_and_logs_close_error(
    trainer, lock, provider, checkpoint, kicked, monkeypatch
):
    evaluation = _evaluation(_start(trainer))
    trial = _claim(evaluation)[0]
    monkeypatch.setattr(
        rl_test_trials,
        "_close",
        lambda t: (_ for _ in ()).throw(RuntimeError("transient db error")),
    )
    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    trial.refresh_from_db()
    assert trial.state == "graded"


def test_expired_api_key_stops_evaluation_as_key_revoked(
    trainer, lock, provider, checkpoint, kicked
):
    from accounts.models.user import OrgApiKey

    evaluation = _evaluation(_start(trainer))
    OrgApiKey.no_workspace_objects.filter(id=evaluation.api_key_id).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    assert rl_test_trials.stop_reason_of(evaluation) == "key_revoked"


def test_lost_worker_retry_graded_charges_once_total(
    trainer,
    lock,
    provider,
    checkpoint,
    kicked,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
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
        task=trial.task,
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
    assert emitted == []

    # Retry succeeds and grades -> exactly 1 usage event total.
    trial.refresh_from_db()
    assert trial.state == "pending"
    claimed_at = timezone.now()
    RlEvaluationTrial.no_workspace_objects.filter(id=trial.id).update(
        state="running", claimed_at=claimed_at
    )
    with django_capture_on_commit_callbacks(execute=True):
        rl_test_trials.play_trial(str(trial.id), claimed_at)
    assert [(e.event_type, e.amount) for e in emitted] == [("text_call", 1)]


def test_customer_spoke_terminal_with_empty_usage_bills_once_and_double_emit_same_event_id(
    trainer, lock, monkeypatch, django_capture_on_commit_callbacks
):
    emitted: list[Any] = []
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False, raising=False)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

    session = RlSession.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        locked_version=lock,
        sandbox_token="t",
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(minutes=10),
        task="refund-within-window",
    )
    rl_sessions.mark_customer_turn(session)
    session.refresh_from_db()

    # Terminal call with ungraded / empty usage still bills 1 when customer_spoke is True.
    payload_json = __import__("json").dumps(
        {
            "ok": True,
            "output": {
                "finished": True,
                "reward": None,
                "metadata": {
                    "futureagi_grading": {"graded": False},
                    "futureagi_usage": None,
                },
            },
        }
    )
    stream = f"event: end\ndata: {payload_json}\n\n".encode()
    with django_capture_on_commit_callbacks(execute=True):
        rl_sessions.record_call(session.id, b'{"name":"submit","input":{}}', stream)

    assert len(emitted) == 1
    assert emitted[0].amount == 1

    # Same-session emit_interrupted_usage uses identical event_id (and skips once finished_at is set).
    expected_id = str(rl_sessions._usage_event_id(session))
    assert emitted[0].event_id == expected_id
    session.finished_at = None
    session.save(update_fields=["finished_at"])
    with django_capture_on_commit_callbacks(execute=True):
        rl_sessions.emit_interrupted_usage(session)
    assert len(emitted) == 2
    assert emitted[1].event_id == expected_id


def test_dedupe_is_workspace_scoped_for_ready_environment(
    trainer, lock, provider, checkpoint, kicked, settings
):
    from accounts.models.user import Workspace

    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    from accounts.models.user import OrgApiKey

    other_ws = Workspace.objects.create(
        name="Other WS",
        organization=lock.environment.organization,
        created_by=lock.environment.workspace.created_by,
    )
    other_key = OrgApiKey.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=other_ws,
        name="other-ws-key",
        type="org",
    )
    # Create a ready-like release evaluation in workspace A, then verify workspace B
    # (with a workspace-scoped key) does not dedupe onto workspace A's evaluation.
    from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease

    env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        name="ready-env-scope",
        digest="sha256:" + "1" * 64,
        object_key="ready/env-scope",
        manifest={},
    )
    suite_rel = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        name="ready-suite-scope",
        digest="sha256:" + "2" * 64,
        environment=env_rel,
        object_key="ready/suite-scope",
        manifest={},
    )
    eval_a = RlEvaluation.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        mode="policy_only",
        checkpoint_id="ckpt-ws",
        env_name="ready-env-scope",
        environment_release=env_rel,
        suite_release=suite_rel,
        target_key=f"release:{suite_rel.id}",
        policy_base_url="https://checkpoint.example.com/v1",
        policy_model="m",
        trials=1,
        test_tasks=1,
        total=1,
        state="running",
        started_at=timezone.now(),
    )

    playable = SimpleNamespace(
        public_name="ready-env-scope",
        name="ready-env-scope",
        lock=None,
        environment_release=env_rel,
        suite_release=suite_rel,
        roster={"t1": "test"},
        test_tasks=lambda: ["t1"],
        release_record={
            "environment": {"name": "e", "digest": "d1"},
            "suite": {"name": "s", "digest": "s1"},
        },
        unserved=frozenset(),
    )
    with (
        __import__("unittest.mock").mock.patch.object(
            rl_sessions, "resolve_playable", return_value=playable
        ),
        __import__("unittest.mock").mock.patch.object(
            rl_sessions, "require_rl_usage", return_value=None
        ),
    ):
        from django.test import RequestFactory

        req = RequestFactory().post(f"{BASE}/evaluations")
        req.org_api_key = other_key
        req.organization = lock.environment.organization
        req.user = SimpleNamespace(
            is_authenticated=False,
            organization=lock.environment.organization,
        )
        eval_b, created = rl_evaluations.start_evaluation(
            {
                "env_name": "ready-env-scope",
                "checkpoint_id": "ckpt-ws",
                "mode": "policy_only",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": "k",
                    "model": "m",
                },
                "trials": 1,
            },
            organization=lock.environment.organization,
            workspace=other_key.workspace,
            api_key=other_key,
            env_name="ready-env-scope",
            request=req,
        )
    assert created is True
    assert eval_b.id != eval_a.id


@pytest.mark.parametrize("phase", ["ask", "preflight"])
def test_slow_drip_headers_abort_at_total_deadline_and_close_socket(
    trainer, lock, monkeypatch, settings, phase
):
    import socket
    import threading
    import time

    settings.RL_TEST_EVALUATION_CHECKPOINT_TIMEOUT_SECONDS = 0.25
    monkeypatch.setattr(rl_test_trials, "CHECKPOINT_RETRY_SECONDS", 0)
    monkeypatch.setattr(
        "agentcc.services.url_safety.build_ssrf_safe_session",
        lambda message, **kwargs: requests.Session(),
    )

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    port = server.getsockname()[1]

    closed_by_client = threading.Event()
    stop_server = threading.Event()

    def _serve():
        conns = []
        try:
            for _ in range(2):
                if stop_server.is_set():
                    break
                server.settimeout(2.0)
                try:
                    conn, _ = server.accept()
                except OSError:
                    break
                conns.append(conn)
                try:
                    conn.settimeout(1.0)
                    buf = b""
                    while b"\r\n\r\n" not in buf:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    header_bytes = (
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"X-Drip: " + b"a" * 80 + b"\r\n\r\n"
                    )
                    for i in range(len(header_bytes)):
                        if stop_server.is_set():
                            break
                        conn.sendall(header_bytes[i : i + 1])
                        stop_server.wait(0.05)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    closed_by_client.set()
        finally:
            for c in conns:
                try:
                    c.close()
                except OSError:
                    pass
            try:
                server.close()
            except OSError:
                pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()

    evaluation = RlEvaluation(
        policy_base_url=f"http://127.0.0.1:{port}",
        policy_model="m",
    )
    trial = RlEvaluationTrial(evaluation=evaluation, task="t", trial_index=0)
    started_at = time.monotonic()
    try:
        if phase == "ask":
            with pytest.raises(rl_test_trials._CheckpointFault) as exc:
                rl_test_trials._ask(evaluation, "k", trial, [], [])
            assert exc.value.code == "checkpoint_timeout"
        else:
            code = rl_test_trials._preflight(evaluation, "k")
            assert code == "checkpoint_unreachable"
    finally:
        stop_server.set()
    elapsed = time.monotonic() - started_at

    assert elapsed < 1.2
    thread.join(timeout=2.0)
    assert closed_by_client.is_set()


def test_partly_graded_with_platform_failures_keeps_the_place_once_the_checkpoint_was_asked(
    trainer, lock, provider, checkpoint, kicked, settings
):
    # The checkpoint already saw test prompts and the graded part shows a score, so however the
    # rest failed the place is kept: no free re-run of the same checkpoint.
    from simulate.services.rl_evaluations import _counted

    settings.RL_TEST_EVALUATION_MIN_COVERAGE_PERCENT = 90
    first_res = _start(trainer, {"trials": 2, "checkpoint_id": "ckpt-partly-pf"})
    assert first_res.status_code == 202
    evaluation = _evaluation(first_res)

    rows = list(evaluation.trial_rows.order_by("trial_index", "task"))
    assert len(rows) >= 2
    evaluation.trial_rows.update(checkpoint_asked_at=timezone.now())
    rows[0].state = "graded"
    rows[0].reward = 1.0
    rows[0].save(update_fields=["state", "reward"])
    evaluation.trial_rows.exclude(id=rows[0].id).update(
        state="ungraded", ungraded_code="sandbox_failed"
    )

    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()

    assert evaluation.state == "failed"
    assert evaluation.stop_reason == "sandbox_failed"
    assert evaluation.graded == 1
    assert _counted(RlEvaluation.no_workspace_objects.all()).count() == 1

    settings.RL_TEST_EVALUATIONS_PER_TARGET = 1
    retry_res = _start(trainer, {"trials": 2, "checkpoint_id": "ckpt-partly-pf"})
    assert (retry_res.status_code, retry_res.json()["error"]) == (
        429,
        "evaluation_target_cap",
    )


def test_platform_failures_before_the_checkpoint_was_asked_give_the_place_back(
    trainer, lock, provider, checkpoint, kicked
):
    from simulate.services.rl_evaluations import _counted

    evaluation = _evaluation(_start(trainer, {"checkpoint_id": "ckpt-never-asked"}))
    evaluation.trial_rows.update(
        state="ungraded",
        ungraded_code="sandbox_failed",
        attempts=2,
        claimed_at=timezone.now(),
    )

    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()

    assert evaluation.state == "failed"
    assert _counted(RlEvaluation.no_workspace_objects.all()).count() == 0


@pytest.mark.parametrize("code", ["checkpoint_busy", "checkpoint_unreadable"])
def test_new_checkpoint_codes_keep_the_place(
    trainer, lock, provider, checkpoint, kicked, code
):
    from simulate.services.rl_evaluations import _counted

    evaluation = _evaluation(_start(trainer, {"checkpoint_id": f"ckpt-{code}"}))
    evaluation.trial_rows.update(
        state="ungraded",
        ungraded_code=code,
        claimed_at=timezone.now(),
        checkpoint_asked_at=timezone.now(),
    )

    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()

    assert (evaluation.state, evaluation.stop_reason) == ("failed", code)
    assert _counted(RlEvaluation.no_workspace_objects.all()).count() == 1


def test_preflight_429_exhausted_refunds_the_place_when_checkpoint_was_never_asked(
    trainer, lock, provider, checkpoint, kicked, monkeypatch, settings
):
    # Preflight exhausting its 429 wait budget ends checkpoint_busy without ever sending a test
    # prompt, so checkpoint_asked_at stays None and the evaluation gives its place back.
    from simulate.services.rl_evaluations import _counted

    settings.RL_TEST_EVALUATION_PARALLELISM = 1
    monkeypatch.setattr(rl_test_trials, "CHECKPOINT_RETRY_SECONDS", 0)
    checkpoint.preflight = 429
    evaluation = _evaluation(_start(trainer, {"checkpoint_id": "ckpt-preflight-429"}))
    trial = _claim(evaluation)[0]
    trial.busy_waits = rl_test_trials.MAX_CHECKPOINT_WAITS
    trial.save(update_fields=["busy_waits"])

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    evaluation.refresh_from_db()
    assert (evaluation.state, evaluation.stop_reason) == ("failed", "checkpoint_busy")
    assert not evaluation.trial_rows.filter(checkpoint_asked_at__isnull=False).exists()
    assert _counted(RlEvaluation.no_workspace_objects.all()).count() == 0


def test_preflight_403_refused_refunds_the_place_when_checkpoint_was_never_asked(
    trainer, lock, provider, checkpoint, kicked, settings
):
    # Preflight 403/401/404 fails with checkpoint_refused before booting any sandbox or
    # sending any test prompt, so checkpoint_asked_at stays None and the place comes back.
    from simulate.services.rl_evaluations import _counted

    settings.RL_TEST_EVALUATION_PARALLELISM = 1
    checkpoint.preflight = 403
    evaluation = _evaluation(_start(trainer, {"checkpoint_id": "ckpt-preflight-403"}))
    trial = _claim(evaluation)[0]

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)

    evaluation.refresh_from_db()
    assert (evaluation.state, evaluation.stop_reason) == (
        "failed",
        "checkpoint_refused",
    )
    assert not evaluation.trial_rows.filter(checkpoint_asked_at__isnull=False).exists()
    assert _counted(RlEvaluation.no_workspace_objects.all()).count() == 0


def test_mid_episode_checkpoint_refused_keeps_the_place_after_prompt(
    trainer, lock, provider, checkpoint, kicked
):
    # Once any trial sent a test prompt (checkpoint_asked_at set), checkpoint_refused
    # still consumes its place under the held-out cap.
    from simulate.services.rl_evaluations import _counted

    evaluation = _evaluation(_start(trainer, {"checkpoint_id": "ckpt-asked-refused"}))
    evaluation.trial_rows.update(
        state="ungraded",
        ungraded_code="checkpoint_refused",
        claimed_at=timezone.now(),
        checkpoint_asked_at=timezone.now(),
    )

    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()

    assert (evaluation.state, evaluation.stop_reason) == (
        "failed",
        "checkpoint_refused",
    )
    assert _counted(RlEvaluation.no_workspace_objects.all()).count() == 1


def test_all_checkpoint_faults_finalize_failed_with_checkpoint_stop_reason_and_keep_cap(
    trainer, lock, provider, checkpoint, kicked
):
    from simulate.services.rl_evaluations import _counted

    res = _start(trainer, {"checkpoint_id": "ckpt-all-timeout"})
    assert res.status_code == 202
    evaluation = _evaluation(res)
    evaluation.trial_rows.update(
        state="ungraded",
        ungraded_code="checkpoint_timeout",
        claimed_at=timezone.now(),
    )

    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()

    assert evaluation.state == "failed"
    assert evaluation.stop_reason == "checkpoint_timeout"
    assert _counted(RlEvaluation.no_workspace_objects.all()).count() == 1


@pytest.mark.parametrize("worker", ["finishes", "lost"])
def test_a_release_removed_stop_always_ends_the_evaluation(
    trainer, lock, provider, checkpoint, kicked, monkeypatch, settings, worker
):
    # While trials are still running the evaluation stays running with the rest canceled; it
    # ends CANCELED once each running trial settles, or once a lost worker's trial is recovered.
    settings.RL_TEST_EVALUATION_PARALLELISM = 2
    evaluation = _evaluation(_start(trainer))
    running = _claim(evaluation)
    assert len(running) == 2
    monkeypatch.setattr(rl_test_trials, "stop_reason_of", lambda e: "release_removed")

    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()
    assert (evaluation.state, evaluation.stop_reason) == ("running", "release_removed")
    assert evaluation.ended_at is None

    if worker == "finishes":
        # The cancel closed their sessions, so each worker's next call fails on the platform's
        # side and settles under the stop.
        def _session_gone(*args, **kwargs):
            raise rl_test_trials._PlatformFault("session_closed")

        monkeypatch.setattr(rl_test_trials, "_play", _session_gone)
        for trial in running:
            rl_test_trials.play_trial(str(trial.id), trial.claimed_at)
    else:
        old = timezone.now() - rl_test_trials.LOST_AFTER - timedelta(seconds=1)
        evaluation.trial_rows.filter(state="running").update(claimed_at=old)

    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()

    assert evaluation.state == "canceled"
    assert evaluation.ended_at is not None
    assert not evaluation.trial_rows.filter(state__in=("pending", "running")).exists()
    assert set(evaluation.trial_rows.values_list("ungraded_code", flat=True)) == {
        "canceled"
    }


def test_interrupted_usage_skips_moves_without_customer_turn_and_release_removed_stop(
    trainer, lock, provider, checkpoint, kicked, monkeypatch
):
    from django.db import transaction

    from simulate.models import RlSession

    emitted = []
    monkeypatch.setattr(
        rl_sessions, "_emit_usage_event", lambda **kw: emitted.append(kw)
    )

    evaluation = _evaluation(_start(trainer, {"checkpoint_id": "ckpt-s3"}))
    session_moves = RlSession.no_workspace_objects.create(
        organization=evaluation.organization,
        workspace=evaluation.workspace,
        locked_version=lock,
        sandbox_token="t-moves",
        last_seen_at=timezone.now(),
        expires_at=timezone.now(),
        task="t1",
        test_evaluation=evaluation,
        moves=[{"tool": "lookup", "args": {}}],
        grading={},
    )
    with transaction.atomic():
        rl_sessions.emit_interrupted_usage(session_moves)
    assert emitted == []

    trial = _claim(evaluation)[0]
    session_rel = RlSession.no_workspace_objects.create(
        organization=evaluation.organization,
        workspace=evaluation.workspace,
        locked_version=lock,
        sandbox_token="t-rel",
        last_seen_at=timezone.now(),
        expires_at=timezone.now(),
        task=trial.task,
        test_evaluation=evaluation,
        grading={"customer_spoke": True},
    )
    trial.session = session_rel
    trial.save(update_fields=["session"])

    def _stop_release_removed(*args, **kwargs):
        raise rl_test_trials._Stop("release_removed")

    monkeypatch.setattr(rl_test_trials, "_play", _stop_release_removed)
    monkeypatch.setattr(rl_test_trials, "_safe_close", lambda *a, **k: None)

    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)
    assert emitted == []


def test_read_bounded_fails_closed_without_accessing_response_content():
    import time

    content_accessed = False

    class _UnreadableResponse:
        raw = object()

        @property
        def content(self) -> bytes:
            nonlocal content_accessed
            content_accessed = True
            raise AssertionError("response.content must not be accessed")

    with pytest.raises(rl_test_trials._CheckpointFault) as exc:
        rl_test_trials._read_bounded(
            _UnreadableResponse(),
            deadline=time.monotonic() + 5.0,
            max_bytes=1024,
        )

    assert exc.value.code == "checkpoint_unreadable"
    assert content_accessed is False


def test_policy_only_evaluation_returns_per_task_counts(trainer, lock, monkeypatch):
    monkeypatch.setattr(rl_test_trials, "_kick", lambda eid: None)
    resp = trainer.post(
        f"{BASE}/evaluations",
        {
            "env_name": ENV,
            "checkpoint_id": "ckpt-per-task-po",
            "mode": "policy_only",
            "policy": POLICY,
            "trials": 3,
        },
        format="json",
    )
    assert resp.status_code == 202, resp.content
    evaluation = RlEvaluation.no_workspace_objects.get(id=resp.json()["evaluation_id"])

    by_task: dict[str, list[RlEvaluationTrial]] = {}
    for trial in evaluation.trial_rows.order_by("task", "trial_index"):
        by_task.setdefault(trial.task, []).append(trial)
    task_keys = sorted(by_task)
    assert len(task_keys) >= 3
    train_keys = set(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=lock, split="train"
        ).values_list("scenario__scenario_key", flat=True)
    )
    assert set(task_keys).isdisjoint(train_keys)

    # Task 0: 2 passed, 1 failed
    RlEvaluationTrial.objects.filter(id=by_task[task_keys[0]][0].id).update(
        state=RlEvaluationTrial.State.GRADED, reward=1.0
    )
    RlEvaluationTrial.objects.filter(id=by_task[task_keys[0]][1].id).update(
        state=RlEvaluationTrial.State.GRADED, reward=1.0
    )
    RlEvaluationTrial.objects.filter(id=by_task[task_keys[0]][2].id).update(
        state=RlEvaluationTrial.State.GRADED, reward=0.0
    )
    # Task 1: 1 passed, 1 failed, 1 ungraded (checkpoint_timeout)
    RlEvaluationTrial.objects.filter(id=by_task[task_keys[1]][0].id).update(
        state=RlEvaluationTrial.State.GRADED, reward=1.0
    )
    RlEvaluationTrial.objects.filter(id=by_task[task_keys[1]][1].id).update(
        state=RlEvaluationTrial.State.GRADED, reward=0.0
    )
    RlEvaluationTrial.objects.filter(id=by_task[task_keys[1]][2].id).update(
        state=RlEvaluationTrial.State.UNGRADED, ungraded_code="checkpoint_timeout"
    )
    # Task 2: 1 passed, 1 ungraded while trial 2 stays pending (for live check)
    RlEvaluationTrial.objects.filter(id=by_task[task_keys[2]][0].id).update(
        state=RlEvaluationTrial.State.GRADED, reward=1.0
    )
    RlEvaluationTrial.objects.filter(id=by_task[task_keys[2]][1].id).update(
        state=RlEvaluationTrial.State.UNGRADED, ungraded_code="checkpoint_timeout"
    )

    live_body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert live_body["passed"] is None
    assert live_body["failed"] is None
    assert live_body["graded"] == 6
    assert live_body["per_task"] == []

    # Finish remaining trials as graded failures/passes and finalize.
    RlEvaluationTrial.objects.filter(
        evaluation=evaluation, state=RlEvaluationTrial.State.PENDING
    ).update(state=RlEvaluationTrial.State.GRADED, reward=0.0)
    counts = rl_test_trials.counts(evaluation)
    rl_evaluations.finalize_finished(evaluation, counts)

    final_body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert final_body["state"] == RlEvaluation.State.COMPLETED
    assert final_body["graded"] == evaluation.total - 2
    assert final_body["passed"] == 4
    assert final_body["failed"] == evaluation.total - 6
    assert final_body["ungraded"] == 2
    assert final_body["ungraded_by"] == {"checkpoint_timeout": 2}
    per_task_text = json.dumps(final_body["per_task"])
    for key in [*task_keys, *train_keys]:
        assert key not in per_task_text
    assert [row["task_id"] for row in final_body["per_task"]] == sorted(
        row["task_id"] for row in final_body["per_task"]
    )
    assert all(
        row["trials"] == row["passed"] + row["failed"] + row["ungraded"]
        for row in final_body["per_task"]
    )
    assert sum(row["trials"] for row in final_body["per_task"]) == final_body["total"]
    assert sum(row["passed"] for row in final_body["per_task"]) == final_body["passed"]
    assert sum(row["failed"] for row in final_body["per_task"]) == final_body["failed"]
    assert (
        sum(row["ungraded"] for row in final_body["per_task"]) == final_body["ungraded"]
    )
    by_id = {row["task_id"]: row for row in final_body["per_task"]}

    def id_of(key):
        return rl_evaluations._opaque_task_id(evaluation, key)

    assert by_id[id_of(task_keys[0])] == {
        "task_id": id_of(task_keys[0]),
        "trials": 3,
        "passed": 2,
        "failed": 1,
        "ungraded": 0,
    }
    assert by_id[id_of(task_keys[1])] == {
        "task_id": id_of(task_keys[1]),
        "trials": 3,
        "passed": 1,
        "failed": 1,
        "ungraded": 1,
    }
    assert by_id[id_of(task_keys[2])] == {
        "task_id": id_of(task_keys[2]),
        "trials": 3,
        "passed": 1,
        "failed": 1,
        "ungraded": 1,
    }


def test_blind_evaluation_session_never_stores_or_relays_weighted_reward(
    trainer, lock, provider, checkpoint, kicked
):
    """U69: open_session_for(test_evaluation=..., weighted_reward=...) keeps '' and create_body omits it."""
    evaluation = _evaluation(_start(trainer, {"checkpoint_id": "ckpt-u69"}))
    playable = rl_sessions.Playable.of(lock)
    session = rl_sessions.open_session_for(
        playable,
        organization=evaluation.organization,
        api_key=None,
        test_evaluation=evaluation,
        weighted_reward=rl_sessions.WEIGHTED_REWARD_V1,
    )
    assert session.weighted_reward == ""
    assert "weighted_reward" not in rl_sessions.create_body(
        session, {"task_spec": "t1"}
    )
    # Even if forced on the model row, create_body still refuses for test_evaluation sessions.
    session.weighted_reward = rl_sessions.WEIGHTED_REWARD_V1
    assert "weighted_reward" not in rl_sessions.create_body(
        session, {"task_spec": "t1"}
    )


def test_policy_only_blind_eval_trial_never_relays_or_stores_weighted_reward(
    trainer, lock, provider, checkpoint, kicked, monkeypatch
):
    """Real policy_only trial through rl_test_trials never relays or stores weighted_reward."""
    orig_handle = FakeSandbox.handle

    def handle_with_weighted_block(self, method, url, headers, body):
        response = orig_handle(self, method, url, headers, body)
        if b"futureagi_grading" in (response.content or b""):
            text = response.content.decode("utf-8")
            marker = "data: "
            idx = text.rfind(marker)
            payload = json.loads(text[idx + len(marker) :].splitlines()[0])
            payload["output"]["metadata"]["futureagi_grading"]["weighted_reward"] = {
                "definition": rl_sessions.WEIGHTED_REWARD_V1,
                "value": 0.5,
                "reason": "partial",
            }
            new_body = (
                text[: idx + len(marker)] + json.dumps(payload) + "\n\n"
            ).encode("utf-8")
            return _Response(
                response.status_code,
                new_body,
                response.headers.get("Content-Type", "text/event-stream"),
            )
        return response

    monkeypatch.setattr(FakeSandbox, "handle", handle_with_weighted_block)
    evaluation = _evaluation(_start(trainer, {"checkpoint_id": "ckpt-b3"}))
    trial = _claim(evaluation)[0]
    rl_test_trials.play_trial(str(trial.id), trial.claimed_at)
    trial.refresh_from_db()
    assert provider.server is not None
    assert "weighted_reward" not in provider.server.created
    assert trial.session is not None
    assert trial.session.weighted_reward == ""
    assert "weighted_reward" not in (trial.session.grading or {})


@pytest.mark.parametrize(
    "module_name",
    ["simulate.services.rl_runs", "simulate.services.rl_evaluations"],
)
def test_rl_services_import_cleanly_in_fresh_subprocesses(module_name):
    """Importing rl_runs or rl_evaluations first in a fresh process must not hit circular imports."""
    import os
    import subprocess
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import django; django.setup(); import {module_name}",
        ],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
