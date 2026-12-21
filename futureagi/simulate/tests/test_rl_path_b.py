"""RL path B through the front door: a trainer starts a train-split run whose agent calls its model,
then reads each episode's reward. The agent, simulator and judge run in a (faked) sandbox."""

import json
import uuid
from typing import Any

import pytest

from simulate.models import (
    CallTranscript,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    HostedHarnessAttempt,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessSecret,
)
from simulate.models.harness_versioning import HashKind
from simulate.serializers.hosted_harness import HarnessCallSerializer
from simulate.services import rl_runs
from simulate.services.harness_versioning.locked_versions import lock_version
from simulate.services.hosted_harness import (
    create_selected_harness_run,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.test_rl_front_door import (
    BASE,
    ENV,
    _Client,
    _environment,
    _key,
    _scenarios,
    _suite,
    _tenant,
)
from simulate.tests.test_rl_ready_releases import READY
from simulate.tests.test_rl_ready_releases import ready as _ready_fixture

pytestmark = pytest.mark.django_db

ready = _ready_fixture

KEY = "sk-trainer-SENTINEL-4be1"
POLICY = {"base_url": "https://trainer.example.com/v1", "api_key": KEY}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


def _chat(lock, name):
    """The lock's environment as one whose agent is chat, its code run in our sandbox."""
    environment = lock.environment
    environment.name = name
    payload = dict(environment.payload)
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    environment.payload = payload
    environment.stage_outputs = [
        *(environment.stage_outputs or []),
        {"kind": "contract", "data": {"modality": "text"}},
    ]
    environment.save(update_fields=["name", "payload", "stage_outputs", "updated_at"])
    return lock


@pytest.fixture
def chat_agent(lock):
    """An environment authored from its agent's source and locked, with no sealed release:
    its versions hash their trees."""
    for version in (lock.environment_version, lock.suite_version):
        version.hash_kind = HashKind.TREE_V1
        version.save(update_fields=["hash_kind"])
    return _chat(lock, ENV)


RELEASED = "my support bot"


@pytest.fixture
def released_chat_agent(lock):
    """The same chat environment locked as one started from a prebuilt environment is: its
    versions index the sealed release named ``ENV``, and the user named the environment
    ``RELEASED``."""
    return _chat(lock, RELEASED)


@pytest.fixture
def started(monkeypatch):
    """Workflows the routes started, instead of a scheduler."""
    calls = []
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda job_id, *args: calls.append(job_id),
    )
    return calls


def _start(client, body=None, **headers):
    return client.post(
        f"{BASE}/runs",
        json.dumps({"env_name": ENV, "policy": POLICY, **(body or {})}),
        content_type="application/json",
        **headers,
    )


def _tasks(lock, split):
    return sorted(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=lock, split=split
        ).values_list("scenario__scenario_key", flat=True)
    )


def _train_tasks(lock):
    return _tasks(lock, "train")


# --- POST /rl/runs ---------------------------------------------------------------------------


def test_a_run_is_the_locked_train_split_with_the_trainers_endpoint(
    trainer,
    chat_agent,
    started,
):
    response = _start(trainer, {"trials": 2})

    assert response.status_code == 201, response.content
    body = response.json()
    run = HostedHarnessJob.no_workspace_objects.get(id=body["run_id"])
    assert (run.split, run.locked_version_id) == ("train", chat_agent.id)
    assert body["split"] == "train"
    assert sorted(body["task_specs"]) == _train_tasks(chat_agent)
    assert body["episodes"] == 2 * len(body["task_specs"])
    assert body["policy"] == {"base_url": POLICY["base_url"]}
    assert started == [str(run.id)]


def test_a_lock_of_releases_is_named_by_its_environment_never_by_its_release(
    trainer, released_chat_agent, started
):
    """Path B names every lock by its environment, as before path A served releases: the
    user's own name for it, not the name of the prebuilt environment it started from."""
    response = _start(trainer, {"env_name": RELEASED})

    assert response.status_code == 201, response.content
    assert response.json()["env_name"] == RELEASED
    refused = _start(trainer, {"env_name": ENV})
    assert (refused.status_code, refused.json()["error"]) == (
        404,
        "environment_not_found",
    )


def test_two_copies_of_one_prebuilt_environment_are_told_apart_by_their_names(
    trainer, released_chat_agent, started, user, workspace, storage
):
    copy = _environment(user, workspace, storage, key="copy")
    _suite(copy, _scenarios(20))
    lock_version(
        copy,
        environment_version_id=copy.environment_version_id,
        suite_version_id=copy.suite_version_id,
        user=user,
    )
    for version, original in (
        (copy.environment_version, released_chat_agent.environment_version),
        (copy.suite_version, released_chat_agent.suite_version),
    ):
        version.hash, version.hash_kind = original.hash, HashKind.RELEASE
        version.save(update_fields=["hash", "hash_kind"])
    _chat(
        HarnessLockedVersion.no_workspace_objects.get(environment=copy),
        "my other support bot",
    )

    runs = [
        _start(trainer, {"env_name": name}).json()["env_name"]
        for name in (RELEASED, "my other support bot")
    ]

    assert runs == [RELEASED, "my other support bot"]


def test_a_chat_agent_whose_contract_says_chat_can_start_a_run(
    trainer, chat_agent, started
):
    # Builds record a chat agent's contract modality as "chat"; "text" is the older spelling.
    environment = chat_agent.environment
    environment.stage_outputs = [{"kind": "contract", "data": {"modality": "chat"}}]
    environment.save(update_fields=["stage_outputs", "updated_at"])

    response = _start(trainer)

    assert response.status_code == 201, response.content
    assert len(started) == 1


def test_a_ready_environment_is_refused_with_its_own_code_and_keeps_no_key(
    trainer, ready, started
):
    response = _start(trainer, {"env_name": READY})

    assert (response.status_code, response.json()["error"]) == (
        422,
        "environment_not_runnable",
    )
    # The same refusal serves hosted_agent evaluations, so it names both callers.
    assert "hosted_agent evaluation" in response.json()["message"]
    assert started == []
    assert not HostedHarnessSecret.no_workspace_objects.exists()


def test_another_organization_cannot_start_a_run_by_this_environments_name(
    chat_agent, started
):
    response = _start(_tenant())
    assert (response.status_code, response.json()["error"]) == (
        404,
        "environment_not_found",
    )
    assert started == []


def test_a_name_two_environments_share_is_refused_not_guessed(
    trainer, chat_agent, started, user, workspace, storage
):
    twin = _environment(user, workspace, storage, key="twin")
    _suite(twin, _scenarios(20))
    lock_version(
        twin,
        environment_version_id=twin.environment_version_id,
        suite_version_id=twin.suite_version_id,
        user=user,
    )
    twin.name = ENV
    twin.save(update_fields=["name"])

    response = _start(trainer)

    assert (response.status_code, response.json()["error"]) == (
        409,
        "environment_ambiguous",
    )
    assert started == []


def test_the_key_is_stored_encrypted_and_never_echoed_or_kept_in_the_run(
    trainer,
    chat_agent,
    started,
):
    response = _start(trainer)

    assert KEY not in response.content.decode()
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    assert KEY not in json.dumps(run.payload)
    [secret] = HostedHarnessSecret.no_workspace_objects.filter(
        name=run.payload["metadata"]["policy_endpoint"]["secret"]
    )
    assert (
        secret.encrypted_value.startswith("enc::") and KEY not in secret.encrypted_value
    )
    assert rl_runs.policy_launch(run) == (POLICY["base_url"], KEY, "header")


def test_a_repeated_request_answers_with_its_run_and_stores_no_second_key(
    trainer,
    chat_agent,
    started,
):
    first = _start(trainer, HTTP_IDEMPOTENCY_KEY="batch-1")
    again = _start(trainer, HTTP_IDEMPOTENCY_KEY="batch-1")

    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["run_id"] == again.json()["run_id"]
    assert (
        HostedHarnessSecret.no_workspace_objects.filter(
            name__startswith="rl-policy:"
        ).count()
        == 1
    )
    assert len(started) == 1


@pytest.mark.parametrize("split", ["test", "train"])
def test_a_split_cannot_be_requested_the_field_is_not_accepted(
    trainer,
    chat_agent,
    started,
    split,
):
    response = _start(trainer, {"split": split})

    assert response.status_code == 400
    assert response.json()["error"] == "unknown_field"
    assert not HostedHarnessJob.no_workspace_objects.filter(
        split__isnull=False
    ).exists()


def test_a_test_task_is_refused_as_the_front_door_refuses_it(
    trainer,
    chat_agent,
    started,
):
    held_out = _tasks(chat_agent, "test")[0]

    response = _start(trainer, {"task_specs": [held_out]})

    assert response.status_code == 403
    assert response.json()["error"] == "test_split_refused"
    assert started == []


@pytest.mark.parametrize(
    "agent,source,modality,code",
    [
        ({"connector": "livekit"}, None, "text", "policy_agent_not_source"),
        ({"connector": "vapi"}, None, "text", "policy_agent_not_source"),
        ({"connector": "phone"}, None, "text", "policy_agent_not_source"),
        (
            {"connector": "auto"},
            {"kind": "remote", "endpoint": "https://agent.example.com"},
            "text",
            "policy_agent_not_source",
        ),
        ({"connector": "auto"}, None, "voice", "policy_agent_not_chat"),
        ({"connector": "auto"}, None, "avatar", "policy_agent_modality_unknown"),
        ({"connector": "auto"}, None, "", "policy_agent_modality_unknown"),
    ],
)
def test_an_agent_whose_model_the_relay_cannot_front_is_refused_up_front(
    trainer,
    chat_agent,
    started,
    agent,
    source,
    modality,
    code,
):
    environment = chat_agent.environment
    payload = dict(environment.payload)
    payload["agent"] = {**agent, "config": {}, "secret_refs": {}}
    if source is not None:
        payload["source"] = source
    environment.payload = payload
    environment.stage_outputs = [{"kind": "contract", "data": {"modality": modality}}]
    environment.save(update_fields=["payload", "stage_outputs", "updated_at"])

    response = _start(trainer)

    assert response.status_code == 422
    assert response.json()["error"] == code
    if code != "policy_agent_not_source":
        # The refusal says what it saw, so a chat agent is never told it is a voice agent.
        assert (modality or "not recorded") in response.json()["message"]
    assert started == []


@pytest.mark.parametrize("modality", ["chat", "text", "CHAT"])
def test_a_built_chat_agent_is_eligible_whichever_way_its_contract_says_chat(
    trainer, chat_agent, started, modality
):
    """A real build writes ``chat`` in its contract's modality, not ``text``."""
    environment = chat_agent.environment
    environment.stage_outputs = [{"kind": "contract", "data": {"modality": modality}}]
    environment.save(update_fields=["stage_outputs", "updated_at"])

    response = _start(trainer)

    assert response.status_code == 201, response.content
    assert started


@pytest.mark.parametrize(
    "base_url,code",
    [
        ("http://trainer.example.com/v1", "policy_invalid"),
        ("trainer.example.com/v1", "policy_invalid"),
        # Not a URL at all: ``urlsplit`` raises on it.
        ("https://[", "policy_invalid"),
        ("https://10.0.0.7/v1", "policy_endpoint_private"),
        ("https://192.168.1.20:8000/v1", "policy_endpoint_private"),
        ("https://localhost/v1", "policy_endpoint_private"),
        ("https://169.254.169.254/v1", "policy_endpoint_private"),
        ("https://127.0.0.1/v1", "policy_endpoint_private"),
    ],
)
def test_a_private_or_plain_http_endpoint_is_refused_with_a_clear_code(
    trainer,
    chat_agent,
    started,
    base_url,
    code,
):
    response = _start(trainer, {"policy": {**POLICY, "base_url": base_url}})

    assert response.status_code == 400
    assert response.json()["error"] == code
    # Customers know environments, not the sandboxes they run in.
    assert "sandbox" not in response.json()["message"]
    assert not HostedHarnessSecret.no_workspace_objects.exists()
    assert started == []


def test_a_policy_without_a_key_or_with_extra_fields_is_refused(
    trainer,
    chat_agent,
    started,
):
    for policy in ({"base_url": POLICY["base_url"]}, {**POLICY, "unknown": "x"}):
        response = _start(trainer, {"policy": policy})
        assert (response.status_code, response.json()["error"]) == (
            400,
            "policy_invalid",
        )


# --- GET /rl/runs/<id>/episodes --------------------------------------------------------------


def _receipt(
    run,
    attempt,
    execution,
    status,
    *,
    policy_calls=None,
    failure=None,
    reward_definition=None,
    sub_goals=(),
    scenario_attempt=None,
):
    call = None
    if status != "skipped":
        call = {
            "started_at": "2026-12-01T00:00:00.000Z",
            "ended_at": "2026-12-01T00:00:05.000Z",
            "duration_ms": 5000,
            "turns": 2,
            "transcript_artifact": None,
            "recording_artifacts": [],
        }
        if policy_calls is not None:
            call["policy_calls"] = policy_calls
        if reward_definition is not None:
            call["reward_definition"] = reward_definition
        # The receipt's call as the ingestion route reads it: both are fields it keeps.
        serializer = HarnessCallSerializer(data=call)
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data.get("policy_calls") == policy_calls
        assert serializer.validated_data.get("reward_definition") == reward_definition
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run,
        execution=execution,
        scenario=execution.source_scenario,
        attempt=attempt,
        attempt_number=attempt.attempt_number,
        digest="sha256:" + "a" * 64,
        status=status,
        body={
            "status": status,
            "call": call,
            "failure": failure,
            "sub_goals": list(sub_goals),
            **({"reason": "not run"} if status == "skipped" else {}),
            **(
                {"scenario_attempt": scenario_attempt}
                if scenario_attempt is not None
                else {}
            ),
        },
    )


@pytest.fixture
def finished(trainer, chat_agent, started):
    response = _start(
        trainer, {"trials": 6, "task_specs": _train_tasks(chat_agent)[:1]}
    )
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    executions = list(run.scenario_executions.order_by("trial_index"))
    _receipt(run, attempt, executions[0], "passed", policy_calls=3)
    _receipt(run, attempt, executions[1], "failed", policy_calls=2)
    _receipt(
        run,
        attempt,
        executions[2],
        "errored",
        policy_calls=1,
        failure={
            "domain": "simulator",
            "code": "judge_unavailable",
            "message": "no judge",
        },
    )
    _receipt(run, attempt, executions[3], "skipped")
    _receipt(run, attempt, executions[4], "passed", policy_calls=0)
    CallTranscript.objects.create(
        call_execution=executions[0].call_execution,
        speaker_role="user",
        content="My order is late.",
        start_time_ms=0,
    )
    CallTranscript.objects.create(
        call_execution=executions[0].call_execution,
        speaker_role="assistant",
        content="Let me look.",
        start_time_ms=10,
    )
    return run, executions


def test_each_episode_maps_its_verdict_to_a_reward_and_null_is_never_zero(
    trainer,
    finished,
):
    run, executions = finished

    response = trainer.get(f"{BASE}/runs/{run.id}/episodes")

    assert response.status_code == 200, response.content
    episodes = response.json()["episodes"]
    assert [one["episode_id"] for one in episodes] == [
        str(one.call_execution_id) for one in executions
    ]
    assert [
        (one["reward"], one["grading"] and one["grading"]["code"], one["policy_calls"])
        for one in episodes
    ] == [
        (1.0, None, 3),
        (0.0, None, 2),
        (None, "judge_unavailable", 1),
        (None, "skipped", None),
        # Passed, but the trainer's model never answered for it.
        (None, "policy_not_called", 0),
        (None, None, None),
    ]
    assert [one["finished"] for one in episodes] == [True] * 5 + [False]
    assert [one["grading"]["graded"] for one in episodes[:5]] == [
        True,
        True,
        False,
        False,
        False,
    ]
    assert episodes[0]["transcript"] == [
        {"role": "user", "content": "My order is late."},
        {"role": "assistant", "content": "Let me look."},
    ]


def test_a_chat_episode_returns_its_conversation_as_harness_ingestion_stores_it(
    trainer, finished
):
    """A hosted chat run keeps its turns as chat messages, not transcript lines."""
    from simulate.models.chat_message import ChatMessageModel

    run, executions = finished
    call = executions[1].call_execution
    ChatMessageModel.objects.create(
        call_execution=call,
        role="user",
        messages=["Refund my order."],
        content=[{"role": "user", "content": "Refund my order."}],
        session_id=f"alk-chat-{call.id}",
        organization=run.organization,
        workspace=run.workspace,
    )
    ChatMessageModel.objects.create(
        call_execution=call,
        role="assistant",
        messages=["", "Done: refunded."],
        content=[
            {
                "role": "assistant",
                "content": "",
                "kind": "tool_calls",
                "tool_calls": [{"name": "refund"}],
            },
            {"role": "assistant", "content": "Done: refunded."},
        ],
        session_id=f"alk-chat-{call.id}",
        organization=run.organization,
        workspace=run.workspace,
    )

    episodes = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()["episodes"]

    assert episodes[1]["transcript"] == [
        {"role": "user", "content": "Refund my order."},
        {"role": "assistant", "content": "Done: refunded."},
    ]


def test_each_grading_names_its_reward_definition_and_provenance(
    trainer,
    finished,
    chat_agent,
):
    run, executions = finished

    grading = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()["episodes"][0][
        "grading"
    ]

    assert grading["reward_definition"] == "futureagi.reward.v3"
    assert grading["status"] == "passed"
    assert grading["observations"] == {"sub_goals": {}}
    assert grading["provenance"] == {
        "environment": {"name": ENV, "digest": chat_agent.environment_version.hash},
        "suite": {"name": chat_agent.label, "digest": chat_agent.suite_version.hash},
        "task": executions[0].source_scenario.scenario_key,
        "split": "train",
    }


def test_each_task_sub_goals_outcome_comes_beside_the_reward(
    trainer, chat_agent, started
):
    response = _start(
        trainer, {"trials": 1, "task_specs": _train_tasks(chat_agent)[:1]}
    )
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    executions = list(run.scenario_executions.order_by("trial_index"))
    _receipt(
        run,
        attempt,
        executions[0],
        "failed",
        policy_calls=2,
        sub_goals=[
            {
                "name": "looked_up",
                "held": True,
                "reason": "the judge's private reason",
                "judged": False,
            },
            {
                "name": "refunded",
                "held": False,
                "reason": None,
                "judged": False,
                "subject": "task",
            },
            {
                "name": "helper_logged",
                "held": False,
                "reason": None,
                "judged": False,
                "subject": "worker:w1",
            },
        ],
    )

    episode = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()["episodes"][0]

    assert episode["reward"] == 0.0
    # The task's sub-goals only, outcome only: a worker's is not the task's, and reasons stay ours.
    assert episode["grading"]["observations"] == {
        "sub_goals": {"looked_up": True, "refunded": False}
    }


def test_an_episode_with_no_label_carries_no_sub_goal_outcomes(
    trainer, chat_agent, started
):
    response = _start(
        trainer, {"trials": 1, "task_specs": _train_tasks(chat_agent)[:1]}
    )
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    execution = run.scenario_executions.get()
    # The agent never called the trainer: the verdict is not the model's, so nothing is labelled.
    _receipt(
        run,
        attempt,
        execution,
        "passed",
        policy_calls=0,
        sub_goals=[{"name": "refunded", "held": True, "reason": None, "judged": False}],
    )

    episode = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()["episodes"][0]

    assert episode["reward"] is None
    assert episode["grading"]["observations"] == {"sub_goals": {}}
    assert "private reason" not in json.dumps(episode)


def test_closed_admissions_start_no_run(trainer, chat_agent, started, settings):
    settings.RL_ADMISSIONS_OPEN = False
    response = _start(
        trainer, {"trials": 1, "task_specs": _train_tasks(chat_agent)[:1]}
    )
    assert (response.status_code, response.json()["error"]) == (
        503,
        "rl_admissions_closed",
    )
    assert started == []


def test_another_organizations_run_and_a_run_that_is_not_path_b_are_404(
    trainer,
    finished,
    chat_agent,
):
    run, _ = finished
    ordinary, _ = create_selected_harness_run(
        chat_agent.environment,
        scenario_keys=_train_tasks(chat_agent)[:1],
        trials=1,
        idempotency_key="an-ordinary-run",
        split="train",
    )

    assert _tenant().get(f"{BASE}/runs/{run.id}/episodes").status_code == 404
    assert trainer.get(f"{BASE}/runs/{ordinary.id}/episodes").status_code == 404
    assert trainer.get(f"{BASE}/runs/not-a-uuid/episodes").status_code == 404


def test_an_episode_the_platform_lost_is_not_finished_until_the_run_ends(
    trainer, finished
):
    run, executions = finished
    attempt = run.attempts.order_by("attempt_number").first()
    _receipt(
        run,
        attempt,
        executions[5],
        "errored",
        failure={
            "domain": "infrastructure",
            "code": "sandbox_disappeared",
            "message": "the sandbox went away",
        },
    )

    def last():
        response = trainer.get(f"{BASE}/runs/{run.id}/episodes")
        assert response.status_code == 200, response.content
        return response.json()["episodes"][5]

    # The run plays it again: until then it has no result, not a null one.
    assert (last()["finished"], last()["grading"]) == (False, None)
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.FAILED
    )
    ended = last()
    assert (ended["finished"], ended["reward"]) == (True, None)
    assert ended["grading"]["code"] == "sandbox_disappeared"


def test_a_lock_with_no_release_is_recorded_by_its_own_versions(chat_agent):
    from simulate.services import rl_sessions

    playable = rl_sessions.Playable.of(chat_agent)

    assert (playable.environment_release, playable.suite_release) == (None, None)
    assert playable.name == ENV
    assert playable.release_record == {
        "environment": {"name": ENV, "digest": chat_agent.environment_version.hash},
        "suite": {"name": ENV, "digest": chat_agent.suite_version.hash},
    }


def test_a_key_bound_to_another_environment_cannot_read_a_runs_episodes(
    trainer, chat_agent, started, user, workspace
):
    run_id = _start(trainer).json()["run_id"]
    key = _key(workspace.organization, workspace, user, "rl_trainer")
    key.simulation_environment_id = uuid.uuid4()
    key.save(update_fields=["simulation_environment_id"])
    client = _Client()
    client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")

    refused = client.get(f"{BASE}/runs/{run_id}/episodes")

    assert (refused.status_code, refused.json()["error"]) == (404, "run_not_found")
    # The same key bound to the run's own environment reads it.
    key.simulation_environment_id = chat_agent.environment_id
    key.save(update_fields=["simulation_environment_id"])
    assert client.get(f"{BASE}/runs/{run_id}/episodes").status_code == 200


def test_a_receipt_scored_under_either_known_reward_definition_earns_its_reward():
    # v2 (TH-12811) changed only which off-script trials ALK grades; a pass is 1 and a failure 0 under both,
    # so a receipt ALK stamped v1 before it rolled forward keeps its reward.
    assert rl_runs.reward("passed", 1, "futureagi.reward.v1") == (1.0, None)
    assert rl_runs.reward("failed", 1, "futureagi.reward.v2") == (0.0, None)
    assert rl_runs.REWARD_DEFINITION == "futureagi.reward.v3"


def test_a_receipt_scored_under_another_reward_definition_earns_no_reward(
    trainer, chat_agent, started
):
    response = _start(
        trainer, {"trials": 3, "task_specs": _train_tasks(chat_agent)[:1]}
    )
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    executions = list(run.scenario_executions.order_by("trial_index"))
    for execution, definition in zip(
        executions,
        ("futureagi.reward.v0", rl_runs.REWARD_DEFINITION, None),
        strict=True,
    ):
        _receipt(
            run,
            attempt,
            execution,
            "passed",
            policy_calls=1,
            reward_definition=definition,
        )

    episodes = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()["episodes"]

    assert [(one["reward"], one["grading"]["code"]) for one in episodes] == [
        (None, rl_runs.REWARD_DEFINITION_MISMATCH),
        (1.0, None),
        # A receipt from before ALK stamped its definition keeps today's mapping.
        (1.0, None),
    ]
    assert [one["grading"]["reward_definition"] for one in episodes] == [
        "futureagi.reward.v0",
        rl_runs.REWARD_DEFINITION,
        rl_runs.REWARD_DEFINITION,
    ]


def test_reading_episodes_costs_the_same_queries_however_many_there_are(
    trainer, finished, django_assert_max_num_queries
):
    run, _ = finished
    # As run_of reads it: with its lock's environment and versions.
    run = HostedHarnessJob.no_workspace_objects.select_related(
        "locked_version__environment",
        "locked_version__environment_version",
        "locked_version__suite_version",
    ).get(id=run.id)
    # The run's executions with their receipts and calls, then every transcript line and every
    # chat message at once.
    with django_assert_max_num_queries(3):
        episodes = rl_runs.episodes(run)
    assert len(episodes) == 6


# --- the trainer's stored key ----------------------------------------------------------------


def _stored_keys():
    # Every row, soft-deleted ones too: a soft delete keeps the encrypted key.
    return HostedHarnessSecret._base_manager.filter(name__startswith="rl-policy:")


def _scheduler_down(monkeypatch):
    def unavailable(*args):
        raise RuntimeError("temporal is down")

    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow", unavailable
    )


def test_a_run_that_cannot_be_scheduled_keeps_no_key(trainer, chat_agent, monkeypatch):
    _scheduler_down(monkeypatch)

    response = _start(trainer)

    assert response.status_code == 503
    assert response.json()["error"] == "scheduler_unavailable"
    assert not _stored_keys().exists()


def test_a_repeat_after_the_scheduler_failed_runs_the_run_with_the_new_key(
    trainer, chat_agent, monkeypatch
):
    _scheduler_down(monkeypatch)
    assert _start(trainer, HTTP_IDEMPOTENCY_KEY="retry-1").status_code == 503
    started = []
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda job_id, *args: started.append(job_id),
    )

    again = _start(trainer, HTTP_IDEMPOTENCY_KEY="retry-1")

    assert again.status_code == 200, again.content
    run = HostedHarnessJob.no_workspace_objects.get(id=again.json()["run_id"])
    assert started == [str(run.id)]
    assert (run.state, run.failure) == (HostedHarnessJob.State.QUEUED, None)
    assert list(_stored_keys().values_list("name", flat=True)) == [
        run.payload["metadata"]["policy_endpoint"]["secret"]
    ]
    assert rl_runs.policy_launch(run) == (POLICY["base_url"], KEY, "header")


def test_an_ended_runs_calls_cannot_be_rerun(trainer, chat_agent, started, settings):
    from simulate.services.hosted_harness import HostedHarnessError, rerun_calls_in_run

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    run = HostedHarnessJob.no_workspace_objects.get(id=_start(trainer).json()["run_id"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )
    calls = [one.call_execution_id for one in run.scenario_executions.all()]

    assert run.test_execution is not None
    with pytest.raises(HostedHarnessError) as refused:
        rerun_calls_in_run(run.test_execution, calls[:1])

    assert refused.value.code == "run_not_rerunnable"


def test_the_sweep_forgets_the_keys_of_ended_runs_only(trainer, chat_agent, started):
    ended = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer, HTTP_IDEMPOTENCY_KEY="ended").json()["run_id"]
    )
    live = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer, HTTP_IDEMPOTENCY_KEY="live").json()["run_id"]
    )
    HostedHarnessJob.no_workspace_objects.filter(id=ended.id).update(
        state=HostedHarnessJob.State.COMPLETED
    )

    assert rl_runs.forget_ended_policy_keys() == 1

    assert list(_stored_keys().values_list("name", flat=True)) == [
        live.payload["metadata"]["policy_endpoint"]["secret"]
    ]
    assert rl_runs.policy_launch(live) == (POLICY["base_url"], KEY, "header")


def test_sweep_queries_use_positive_active_state_filter_and_single_stop_runs_read(
    trainer, chat_agent, started
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    live = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer, HTTP_IDEMPOTENCY_KEY="sweep-live").json()["run_id"]
    )
    assert live.state in rl_runs._ACTIVE_JOB_STATES

    with CaptureQueriesContext(connection) as stop_queries:
        stopped = rl_runs.stop_runs()
    assert stopped == {"rl_unlocked": 0, "rl_key_revoked": 0}
    job_queries = [
        q["sql"]
        for q in stop_queries.captured_queries
        if "simulate_hosted_harness_job" in q["sql"]
    ]
    assert len(job_queries) == 1
    assert "NOT (" not in job_queries[0]

    with CaptureQueriesContext(connection) as forget_queries:
        assert rl_runs.forget_ended_policy_keys() == 0
    forget_job_queries = [
        q["sql"]
        for q in forget_queries.captured_queries
        if "simulate_hosted_harness_job" in q["sql"]
    ]
    # All stored keys are in use by the live job, so no terminal-job scan runs.
    assert len(forget_job_queries) == 1
    assert "NOT (" not in forget_job_queries[0]


@pytest.mark.parametrize(
    "body,code",
    [
        ({"trials": "many"}, "trials_invalid"),
        ({"trials": 0}, "trials_invalid"),
        ({"trials": 21}, "trials_invalid"),
        ({"parallelism": 9}, "parallelism_invalid"),
        ({"policy": {**POLICY, "model": ""}}, "policy_invalid"),
        ({"task_specs": "one-task"}, "task_specs_invalid"),
        ({"task_specs": []}, "task_specs_invalid"),
        ({"policy": {**POLICY, "api_key": "  "}}, "policy_invalid"),
    ],
)
def test_a_malformed_run_request_is_refused_with_its_fields_code(
    trainer, chat_agent, started, body, code
):
    response = _start(trainer, body)

    assert (response.status_code, response.json()["error"]) == (400, code)
    assert not _stored_keys().exists()


def test_null_task_specs_runs_whole_train_split_and_trials_20_is_accepted(
    trainer, chat_agent, started
):
    whole = _start(trainer, {"task_specs": None})
    assert whole.status_code == 201, whole.content
    assert sorted(whole.json()["task_specs"]) == _train_tasks(chat_agent)

    twenty = _start(trainer, {"task_specs": _train_tasks(chat_agent)[:1], "trials": 20})
    assert twenty.status_code == 201, twenty.content
    body = twenty.json()
    assert body["trials"] == 20
    assert body["episodes"] == 20


def test_composed_environment_manifest_respects_trials_cap_20(
    trainer, chat_agent, started, monkeypatch
):
    """c2 B1: composed-environment manifests accept trials=20 and reject trials=21."""
    from simulate.services import harness_releases
    from simulate.services.hosted_harness import (
        HostedHarnessError,
        create_selected_harness_run,
    )

    environment = chat_agent.environment
    environment.payload = {
        **environment.payload,
        "metadata": {
            **(environment.payload.get("metadata") or {}),
            "release_composition": {
                "environment": [{"digest": "sha256:" + "a" * 64, "name": "env"}],
                "suite": {"digest": "sha256:" + "b" * 64},
                "binding": {
                    "digest": "sha256:" + "c" * 64,
                    "agent": {"connector": "auto"},
                },
                "binding_proof": {"passed": True},
            },
        },
    }
    environment.save(update_fields=["payload", "updated_at"])
    monkeypatch.setattr(
        harness_releases,
        "freeze_run_manifest",
        lambda env, child, *, scenario_keys, trials: {
            "schema_version": "futureagi.run-manifest.v1",
            "selection": {"scenario_keys": list(scenario_keys), "trials": trials},
        },
    )

    ok = _start(trainer, {"task_specs": _train_tasks(chat_agent)[:1], "trials": 20})
    assert ok.status_code == 201, ok.content
    run = HostedHarnessJob.no_workspace_objects.get(id=ok.json()["run_id"])
    assert run.payload["metadata"]["run_manifest"]["selection"]["trials"] == 20

    too_many = _start(
        trainer, {"task_specs": _train_tasks(chat_agent)[:1], "trials": 21}
    )
    assert too_many.status_code == 400
    assert too_many.json()["error"] == "trials_invalid"

    with pytest.raises(HostedHarnessError) as exc:
        create_selected_harness_run(
            environment,
            scenario_keys=_train_tasks(chat_agent)[:1],
            split="train",
            trials=21,
            max_trials=20,
            idempotency_key="composed-21",
        )
    assert exc.value.code == "trials_out_of_range"


# --- what the sandbox gets -------------------------------------------------------------------


def test_the_launch_sends_the_key_only_in_secrets_json_and_opens_the_trainer_host(
    trainer,
    chat_agent,
    started,
    settings,
    monkeypatch,
):
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    run = HostedHarnessJob.no_workspace_objects.get(id=_start(trainer).json()["run_id"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    # The launch fetches nothing for an endpoint source; a GitHub checkout would need the App.
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "k",
        },
    )

    gateway.launch(run, endpoint_base_url="https://platform.example.com")

    uploads = client.sandbox.fs.uploads
    secrets = json.loads(uploads["/run/futureagi/secrets.json"])
    assert secrets[rl_runs.POLICY_SECRET_ALIAS] == KEY
    document = uploads["/work/job.json"]
    assert KEY.encode() not in (
        document if isinstance(document, bytes) else document.encode()
    )
    job = json.loads(document)
    assert job["metadata"]["policy_endpoint"] == {
        "base_url": POLICY["base_url"],
        "rl_attempt": 1,
    }
    assert job["agent"]["secret_refs"][rl_runs.POLICY_SECRET_ALIAS] == {
        "manager": "platform-config",
        "key": rl_runs.POLICY_SECRET_ALIAS,
        "purpose": "policy_endpoint",
    }
    assert "trainer.example.com" in client.params.allowed_domains
    assert "trainer.example.com" in job["metadata"]["egress_allowed_hosts"]


def test_policy_url_mode_path_persists_and_forwards_through_launch(
    trainer,
    chat_agent,
    started,
    settings,
    monkeypatch,
):
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    response = _start(trainer, {"policy": {**POLICY, "url_mode": "path"}})
    assert response.status_code == 201, response.content
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    assert run.payload["metadata"]["policy_endpoint"]["url_mode"] == "path"
    assert rl_runs.policy_launch(run) == (POLICY["base_url"], KEY, "path")

    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "k",
        },
    )

    gateway.launch(run, endpoint_base_url="https://platform.example.com")

    job = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert job["metadata"]["policy_endpoint"] == {
        "base_url": POLICY["base_url"],
        "url_mode": "path",
        "rl_attempt": 1,
    }


def test_policy_url_mode_invalid_is_refused(trainer, chat_agent, started):
    response = _start(trainer, {"policy": {**POLICY, "url_mode": "query"}})
    assert response.status_code == 400
    assert response.json()["error"] == "policy_invalid"
    assert not HostedHarnessSecret.no_workspace_objects.exists()
    assert started == []


@pytest.mark.parametrize(
    ("agent_secrets", "customer_domains", "closed", "kept"),
    [
        (
            {"OPENAI_API_KEY": "o", "ANTHROPIC_API_KEY": "a", "GEMINI_API_KEY": "g"},
            [],
            {
                "api.openai.com",
                "api.anthropic.com",
                "generativelanguage.googleapis.com",
            },
            set(),
        ),
        # The agent's own base URL is the trainer's host, or our gateway: both stay open.
        (
            {
                "OPENAI_API_KEY": "o",
                "OPENAI_BASE_URL": "https://trainer.example.com/v1",
            },
            [],
            set(),
            set(),
        ),
        (
            {
                "OPENAI_API_KEY": "o",
                "OPENAI_BASE_URL": "https://gateway.example.test/v1",
            },
            [],
            set(),
            set(),
        ),
        # A model base URL closes; a tool's base URL stays open.
        (
            {
                "LLM_API_KEY": "l",
                "LLM_BASE_URL": "https://llm.example.test/v1",
                "CRM_BASE_URL": "https://crm.example.test",
                "ORDERS_API_BASE_URL": "https://orders.example.test",
            },
            [],
            {"llm.example.test"},
            {"crm.example.test", "orders.example.test"},
        ),
        # A model host closes even when the customer lists it; a listed tool host stays open.
        (
            {
                "OPENAI_API_KEY": "o",
                "LLM_BASE_URL": "https://llm.example.test/v1",
                "CRM_BASE_URL": "https://crm.example.test",
            },
            ["llm.example.test", "api.openai.com", "crm.example.test"],
            {"llm.example.test", "api.openai.com"},
            {"crm.example.test"},
        ),
    ],
)
def test_a_path_b_agent_cannot_reach_its_own_model_provider(
    trainer,
    chat_agent,
    started,
    settings,
    monkeypatch,
    agent_secrets,
    customer_domains,
    closed,
    kept,
):
    """Path B plan, decision 1: an agent that ignores the relay must not answer without the trainer."""
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    run = HostedHarnessJob.no_workspace_objects.get(id=_start(trainer).json()["run_id"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "security": {
            **(run.payload.get("security") or {}),
            "allowed_egress_domains": customer_domains,
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    monkeypatch.setattr(
        PlatformSecretResolver,
        "resolve",
        lambda self, job: dict(agent_secrets),
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "k",
        },
    )

    gateway.launch(run, endpoint_base_url="https://platform.example.com")

    allowed = set(client.params.allowed_domains)
    assert "trainer.example.com" in allowed
    assert not allowed & closed
    assert kept <= allowed
    assert "gateway.example.test" in allowed  # the simulator's model stays reachable
    assert "platform.example.com" in allowed


def test_out_of_credits_never_starts_a_run(trainer, chat_agent, started, monkeypatch):
    from simulate.services import harness_usage

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(
        harness_usage,
        "check_harness_action",
        lambda organization_id, action: {"allowed": False, "reason": "used up"},
    )
    response = _start(
        trainer, {"trials": 1, "task_specs": _train_tasks(chat_agent)[:1]}
    )
    assert response.status_code == 402
    assert (response.json()["error"], response.json()["retryable"]) == (
        "out_of_credits",
        False,
    )
    assert not HostedHarnessJob.no_workspace_objects.filter(
        payload__metadata__has_key="policy_endpoint"
    ).exists()
    assert not _stored_keys().exists()


# --- WS-3 Path B hardening: attempt_number, cancel, list runs, episode filters -------------


def test_episode_attempt_number_reflects_scenario_attempt_and_none_when_unfinished(
    trainer, chat_agent, started
):
    response = _start(
        trainer, {"trials": 4, "task_specs": _train_tasks(chat_agent)[:1]}
    )
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    # Job attempt_number=2 on the sandbox attempt; episode attempt_number must read
    # receipt.body["scenario_attempt"], not receipt.attempt_number.
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    attempt.attempt_number = 2
    attempt.save(update_fields=["attempt_number"])
    executions = list(run.scenario_executions.order_by("trial_index"))
    _receipt(run, attempt, executions[0], "passed", policy_calls=1, scenario_attempt=1)
    _receipt(run, attempt, executions[1], "failed", policy_calls=1, scenario_attempt=2)
    _receipt(
        run,
        attempt,
        executions[2],
        "errored",
        failure={
            "domain": "infrastructure",
            "code": "sandbox_disappeared",
            "message": "gone",
        },
        scenario_attempt=1,
    )

    episodes = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()["episodes"]

    assert [(one["finished"], one["attempt_number"]) for one in episodes] == [
        (True, 1),
        (True, 2),
        # Platform-lost non-terminal episode is unfinished and exposes attempt_number=None.
        (False, None),
        (False, None),
    ]


def test_cancel_run_transitions_state_signals_temporal_and_is_idempotent(
    trainer, chat_agent, started, monkeypatch
):
    cancelled_workflows = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: cancelled_workflows.append(job_id),
    )
    run_id = _start(trainer).json()["run_id"]

    response = trainer.post(f"{BASE}/runs/{run_id}/cancel")

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["run_id"] == run_id
    assert body["state"] == HostedHarnessJob.State.CLEANING_UP
    assert cancelled_workflows == [run_id]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    assert run.cancel_reason == "trainer_cancelled"

    # Terminal runs return 200 without re-signaling Temporal.
    HostedHarnessJob.no_workspace_objects.filter(id=run_id).update(
        state=HostedHarnessJob.State.CANCELED
    )
    cancelled_workflows.clear()
    again = trainer.post(f"{BASE}/runs/{run_id}/cancel")

    assert again.status_code == 200
    assert again.json()["state"] == HostedHarnessJob.State.CANCELED
    assert cancelled_workflows == []


def test_cancel_run_enforces_org_path_b_and_env_scoping(
    trainer, chat_agent, started, user, workspace
):
    run_id = _start(trainer).json()["run_id"]
    ordinary, _ = create_selected_harness_run(
        chat_agent.environment,
        scenario_keys=_train_tasks(chat_agent)[:1],
        trials=1,
        idempotency_key="ordinary-for-cancel",
        split="train",
    )
    assert _tenant().post(f"{BASE}/runs/{run_id}/cancel").status_code == 404
    assert trainer.post(f"{BASE}/runs/{ordinary.id}/cancel").status_code == 404

    key = _key(workspace.organization, workspace, user, "rl_trainer")
    key.simulation_environment_id = uuid.uuid4()
    key.save(update_fields=["simulation_environment_id"])
    client = _Client()
    client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
    assert client.post(f"{BASE}/runs/{run_id}/cancel").status_code == 404


def test_list_runs_returns_scoped_path_b_runs_newest_first_with_env_filter(
    trainer, chat_agent, started, user, workspace, storage
):
    other_env = _environment(user, workspace, storage, key="other")
    _suite(other_env, _scenarios(12))
    lock_version(
        other_env,
        environment_version_id=other_env.environment_version_id,
        suite_version_id=other_env.suite_version_id,
        user=user,
    )
    other_lock = HarnessLockedVersion.no_workspace_objects.get(environment=other_env)
    _chat(other_lock, "other-bot")

    # Non-Path-B run must be excluded.
    create_selected_harness_run(
        chat_agent.environment,
        scenario_keys=_train_tasks(chat_agent)[:1],
        trials=1,
        idempotency_key="non-path-b-run",
        split="train",
    )
    first_id = _start(trainer, {"env_name": ENV}).json()["run_id"]
    second_id = _start(trainer, {"env_name": "other-bot"}).json()["run_id"]

    all_runs = trainer.get(f"{BASE}/runs")
    assert all_runs.status_code == 200, all_runs.content
    assert [r["run_id"] for r in all_runs.json()["runs"]] == [second_id, first_id]

    filtered = trainer.get(f"{BASE}/runs?env_name=other-bot")
    assert filtered.status_code == 200
    assert [r["run_id"] for r in filtered.json()["runs"]] == [second_id]

    # Cross-org trainer sees none of this org's runs.
    assert _tenant().get(f"{BASE}/runs").json()["runs"] == []

    # Env-bound key sees only its bound environment's runs.
    key = _key(workspace.organization, workspace, user, "rl_trainer")
    key.simulation_environment_id = chat_agent.environment_id
    key.save(update_fields=["simulation_environment_id"])
    bound = _Client()
    bound.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
    assert [r["run_id"] for r in bound.get(f"{BASE}/runs").json()["runs"]] == [first_id]


def test_episodes_query_filters_pagination_and_include_tool_calls(trainer, finished):
    from simulate.models.chat_message import ChatMessageModel

    run, executions = finished
    attempt = run.attempts.order_by("attempt_number").first()
    # Mark execution[5] as platform-lost while run is non-terminal -> finished=False.
    _receipt(
        run,
        attempt,
        executions[5],
        "errored",
        failure={
            "domain": "infrastructure",
            "code": "sandbox_disappeared",
            "message": "gone",
        },
    )
    call = executions[1].call_execution
    ChatMessageModel.objects.create(
        call_execution=call,
        role="assistant",
        messages=["", "Done."],
        content=[
            {
                "role": "assistant",
                "content": "",
                "kind": "tool_calls",
                "tool_calls": [{"name": "refund"}],
            },
            {"role": "tool", "content": '{"ok": true}', "kind": "tool_call_result"},
            {"role": "assistant", "content": "Done."},
        ],
        session_id=f"alk-chat-{call.id}",
        organization=run.organization,
        workspace=run.workspace,
    )

    finished_only = trainer.get(f"{BASE}/runs/{run.id}/episodes?finished=true")
    assert finished_only.status_code == 200
    assert len(finished_only.json()["episodes"]) == 5
    assert all(ep["finished"] for ep in finished_only.json()["episodes"])

    unfinished_only = trainer.get(f"{BASE}/runs/{run.id}/episodes?finished=false")
    assert unfinished_only.status_code == 200
    assert [ep["episode_id"] for ep in unfinished_only.json()["episodes"]] == [
        str(executions[5].call_execution_id)
    ]

    paged = trainer.get(f"{BASE}/runs/{run.id}/episodes?finished=true&offset=1&limit=2")
    assert paged.status_code == 200
    assert [ep["episode_id"] for ep in paged.json()["episodes"]] == [
        str(executions[1].call_execution_id),
        str(executions[2].call_execution_id),
    ]

    # Default omits tool calls; include_tool_calls=true includes them.
    default_ep1 = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()["episodes"][1]
    assert default_ep1["transcript"] == [{"role": "assistant", "content": "Done."}]

    with_tools_ep1 = trainer.get(
        f"{BASE}/runs/{run.id}/episodes?include_tool_calls=true"
    ).json()["episodes"][1]
    assert with_tools_ep1["transcript"] == [
        {
            "role": "assistant",
            "content": "",
            "kind": "tool_calls",
            "tool_calls": [{"name": "refund"}],
        },
        {
            "role": "tool",
            "content": '{"ok": true}',
            "kind": "tool_call_result",
        },
        {"role": "assistant", "content": "Done."},
    ]

    # Invalid query params return 400.
    assert (
        trainer.get(f"{BASE}/runs/{run.id}/episodes?finished=maybe").status_code == 400
    )
    assert trainer.get(f"{BASE}/runs/{run.id}/episodes?limit=0").status_code == 400
    assert trainer.get(f"{BASE}/runs/{run.id}/episodes?offset=-1").status_code == 400


# --- B1(a), B1(b), B3, and B9 (PARALLELISM) --------------------------------------------------


def test_path_b_strips_target_model_secrets_and_simulator_hosts_from_agent_egress(
    trainer, chat_agent, started, settings, monkeypatch
):
    """B5: Path B leaves exact model-provider keys and declared target_provider keys out of
    secrets.json while preserving AWS, ADC/GCP project, HF_TOKEN, and *_GATEWAY_* tool vars."""
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    run = HostedHarnessJob.no_workspace_objects.get(id=_start(trainer).json()["run_id"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {
            **(run.payload.get("agent") or {}),
            "secret_refs": {
                "CUSTOM_LLM_SECRET": {
                    "manager": "vault",
                    "key": "custom",
                    "purpose": "target_provider",
                },
                "OPENAI_API_KEY": {
                    "manager": "vault",
                    "key": "openai",
                },
                "GOOGLE_API_KEY": {
                    "manager": "vault",
                    "key": "google",
                },
                "CRM_API_KEY": {
                    "manager": "vault",
                    "key": "crm",
                    "purpose": "tool",
                },
            },
        },
        "security": {
            **(run.payload.get("security") or {}),
            "allowed_egress_domains": [
                "crm.example.test",
                "tools.example.test",
                "embed.example.test",
                "aiplatform.googleapis.com",
                "gateway.example.test",
            ],
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    monkeypatch.setattr(
        PlatformSecretResolver,
        "resolve",
        lambda self, job: {
            "GEMINI_API_KEY": "secret-gemini",
            "GOOGLE_GENAI_API_KEY": "secret-genai",
            "GOOGLE_API_KEY": "secret-google",
            "OPENAI_API_KEY": "secret-openai",
            "ANTHROPIC_API_KEY": "secret-anthropic",
            "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
            "VERTEX_API_KEY": "secret-vertex",
            "AGENTCC_API_KEY": "secret-agentcc",
            "LITELLM_API_KEY": "secret-litellm",
            "CUSTOM_LLM_SECRET": "secret-custom-llm",
            "AWS_ACCESS_KEY_ID": "akia-customer",
            "AWS_SECRET_ACCESS_KEY": "aws-secret-customer",
            "GOOGLE_APPLICATION_CREDENTIALS": "/run/creds/gcp.json",
            "GOOGLE_CLOUD_PROJECT": "customer-bq-project",
            "HF_TOKEN": "hf-customer-token",
            "PAYMENT_GATEWAY_API_KEY": "pay-key",
            "PAYMENT_GATEWAY_SECRET": "pay-secret",
            "SMS_GATEWAY_TOKEN": "sms-token",
            "TOOLS_GATEWAY_URL": "https://tools.example.test",
            "STRIPE_GATEWAY_URL": "https://api.stripe.com",
            "EMBEDDING_MODEL_URL": "https://embed.example.test",
            "MODEL_VERSION": "v2",
            "API_GATEWAY_REGION": "us-east-1",
            "CRM_API_KEY": "secret-crm",
            "CRM_BASE_URL": "https://crm.example.test",
        },
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "sim-agentcc",
            "SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS_JSON": '{"type":"service_account"}',
        },
    )

    gateway.launch(run, endpoint_base_url="https://platform.example.com")

    uploads = client.sandbox.fs.uploads
    secrets = json.loads(uploads["/run/futureagi/secrets.json"])
    assert secrets[rl_runs.POLICY_SECRET_ALIAS] == KEY
    for kept_key, kept_val in {
        "AWS_ACCESS_KEY_ID": "akia-customer",
        "AWS_SECRET_ACCESS_KEY": "aws-secret-customer",
        "GOOGLE_APPLICATION_CREDENTIALS": "/run/creds/gcp.json",
        "GOOGLE_CLOUD_PROJECT": "customer-bq-project",
        "HF_TOKEN": "hf-customer-token",
        "PAYMENT_GATEWAY_API_KEY": "pay-key",
        "PAYMENT_GATEWAY_SECRET": "pay-secret",
        "SMS_GATEWAY_TOKEN": "sms-token",
        "TOOLS_GATEWAY_URL": "https://tools.example.test",
        "STRIPE_GATEWAY_URL": "https://api.stripe.com",
        "EMBEDDING_MODEL_URL": "https://embed.example.test",
        "MODEL_VERSION": "v2",
        "API_GATEWAY_REGION": "us-east-1",
        "CUSTOM_LLM_SECRET": "secret-custom-llm",
        "CRM_API_KEY": "secret-crm",
        "CRM_BASE_URL": "https://crm.example.test",
    }.items():
        assert secrets[kept_key] == kept_val
    for stripped in (
        "GEMINI_API_KEY",
        "GOOGLE_GENAI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "VERTEX_API_KEY",
        "AGENTCC_API_KEY",
        "LITELLM_API_KEY",
    ):
        assert stripped not in secrets

    sim_secrets = json.loads(uploads["/run/futureagi/simulator-secrets.json"])
    assert sim_secrets["AGENTCC_BASE_URL"] == "https://gateway.example.test"
    assert sim_secrets["AGENTCC_API_KEY"] != "sim-agentcc"
    assert sim_secrets["AGENTCC_API_KEY"].startswith("sk-ephemeral-")

    # Sandbox firewall keeps simulator hosts; agent egress_allowed_hosts drops them
    # while keeping customer tool hosts.
    sandbox_allowed = set(client.params.allowed_domains)
    assert "gateway.example.test" in sandbox_allowed
    assert "aiplatform.googleapis.com" in sandbox_allowed

    job = json.loads(uploads["/work/job.json"])
    agent_allowed = set(job["metadata"]["egress_allowed_hosts"])
    assert "trainer.example.com" in agent_allowed
    assert "crm.example.test" in agent_allowed
    assert "tools.example.test" in agent_allowed
    assert "embed.example.test" in agent_allowed
    assert "gateway.example.test" not in agent_allowed
    assert "aiplatform.googleapis.com" not in agent_allowed
    assert "oauth2.googleapis.com" in agent_allowed
    assert "generativelanguage.googleapis.com" not in agent_allowed
    assert "api.openai.com" not in agent_allowed

    dispatched_refs = job["agent"]["secret_refs"]
    assert rl_runs.POLICY_SECRET_ALIAS in dispatched_refs
    assert "CRM_API_KEY" in dispatched_refs
    assert "CUSTOM_LLM_SECRET" in dispatched_refs
    for stripped_ref in ("OPENAI_API_KEY", "GOOGLE_API_KEY"):
        assert stripped_ref not in dispatched_refs


def test_fail_fast_cancels_run_on_policy_not_routed(
    trainer, chat_agent, started, monkeypatch
):
    """B1(b): First 2 finished non-platform-failed episodes with policy_calls=0 (or 1 with
    policy_bypassed) fail fast and cancel the run with code policy_not_routed."""
    from simulate.services.hosted_harness_ingestion import (
        canonical_digest,
        ingest_result_receipt,
    )

    cancelled_workflows = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: cancelled_workflows.append(job_id),
    )

    run_id = _start(
        trainer, {"trials": 4, "task_specs": _train_tasks(chat_agent)[:1]}
    ).json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    executions = list(run.scenario_executions.order_by("trial_index"))

    def _ingest(execution, status, *, policy_calls=0, failure=None):
        body = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(run.id),
            "attempt_id": str(attempt.id),
            "attempt_number": attempt.attempt_number,
            "scenario_key": execution.execution_key,
            "scenario_id": str(execution.source_scenario.scenario_id),
            "scenario_attempt": 1,
            "execution_key": execution.execution_key,
            "trial_index": execution.trial_index,
            "status": status,
            "sub_goals": [],
            "evaluations": [],
            "call": (
                None
                if status == "skipped"
                else {
                    "started_at": "2026-12-01T00:00:00.000Z",
                    "ended_at": "2026-12-01T00:00:05.000Z",
                    "duration_ms": 5000,
                    "turns": 1,
                    "transcript_artifact": None,
                    "recording_artifacts": [],
                    "policy_calls": policy_calls,
                }
            ),
            "failure": failure,
        }
        body["digest"] = canonical_digest(body)
        return ingest_result_receipt(attempt, body, replay_usage=False)

    # Platform failure does not count toward the routing threshold.
    _ingest(
        executions[0],
        "errored",
        policy_calls=0,
        failure={"domain": "infrastructure", "code": "sandbox_lost", "message": "lost"},
    )
    run.refresh_from_db()
    assert run.cancel_reason is None

    # First non-platform episode with policy_calls=0 does not cancel a 4-episode run yet.
    _ingest(executions[1], "passed", policy_calls=0)
    run.refresh_from_db()
    assert run.cancel_reason is None

    # Second non-platform episode with policy_calls=0 triggers fail-fast.
    _ingest(executions[2], "passed", policy_calls=0)
    run.refresh_from_db()
    assert run.cancel_reason == "policy_not_routed"
    assert run.state == HostedHarnessJob.State.CLEANING_UP
    assert cancelled_workflows == [str(run.id)]

    ep_resp = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()
    assert ep_resp["cancel_reason"] == "policy_not_routed"
    assert ep_resp["error"]["code"] == "policy_not_routed"
    assert "OPENAI_BASE_URL" in ep_resp["error"]["message"]


def test_fail_fast_triggers_immediately_on_policy_bypassed_code(
    trainer, chat_agent, started, monkeypatch
):
    from simulate.services.hosted_harness_ingestion import (
        canonical_digest,
        ingest_result_receipt,
    )

    cancelled_workflows = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: cancelled_workflows.append(job_id),
    )

    run_id = _start(
        trainer, {"trials": 3, "task_specs": _train_tasks(chat_agent)[:1]}
    ).json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    execution = run.scenario_executions.order_by("trial_index").first()
    body = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(run.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "scenario_key": execution.execution_key,
        "scenario_id": str(execution.source_scenario.scenario_id),
        "scenario_attempt": 1,
        "execution_key": execution.execution_key,
        "trial_index": execution.trial_index,
        "status": "errored",
        "sub_goals": [],
        "evaluations": [],
        "call": {
            "started_at": "2026-12-01T00:00:00.000Z",
            "ended_at": "2026-12-01T00:00:05.000Z",
            "duration_ms": 5000,
            "turns": 1,
            "transcript_artifact": None,
            "recording_artifacts": [],
            "policy_calls": 0,
        },
        "failure": {
            "domain": "agent",
            "code": "policy_bypassed",
            "message": "agent replied without calling relay",
        },
    }
    body["digest"] = canonical_digest(body)
    ingest_result_receipt(attempt, body, replay_usage=False)

    run.refresh_from_db()
    assert run.cancel_reason == "policy_not_routed"
    assert cancelled_workflows == [str(run.id)]


def _build_alk_receipt_body(
    *,
    run: HostedHarnessJob,
    attempt,
    execution,
    status: str,
    policy_calls: int,
    policy_attempted_calls: int,
    failure: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build a receipt matching ALK's ResultReceiptDraft + CallSummary shape and validate
    it through HarnessResultReceiptSerializer (and fi.alk.harness.outbound when importable)."""
    from simulate.serializers.hosted_harness import HarnessResultReceiptSerializer
    from simulate.services.hosted_harness_ingestion import canonical_digest

    call_payload: dict[str, Any] = {
        "started_at": "2026-12-01T00:00:00.000Z",
        "ended_at": "2026-12-01T00:00:05.000Z",
        "duration_ms": 5000,
        "turns": 1,
        "transcript_artifact": None,
        "recording_artifacts": [],
        "policy_calls": policy_calls,
        "policy_attempted_calls": policy_attempted_calls,
        "attempt_id": f"{attempt.attempt_number}.1",
        "reward_definition": rl_runs.REWARD_DEFINITION,
    }
    try:
        from fi.alk.harness.outbound import CallSummary, build_result_receipt

        draft = build_result_receipt(
            job_id=str(run.id),
            attempt_id=str(attempt.id),
            attempt_number=attempt.attempt_number,
            scenario_key=execution.execution_key,
            scenario_id=str(execution.source_scenario.scenario_id),
            scenario_attempt=1,
            world_index=0,
            status=status,
            sub_goals=[],
            evaluations=[],
            call=CallSummary.model_validate(call_payload),
            failure=failure,
        )
        body = draft.model_dump(mode="json")
    except ImportError:
        body = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(run.id),
            "attempt_id": str(attempt.id),
            "attempt_number": attempt.attempt_number,
            "scenario_key": execution.execution_key,
            "scenario_id": str(execution.source_scenario.scenario_id),
            "scenario_attempt": 1,
            "world_index": 0,
            "status": status,
            "sub_goals": [],
            "evaluations": [],
            "call": call_payload,
            "failure": failure,
        }
        body["digest"] = canonical_digest(body)

    serializer = HarnessResultReceiptSerializer(data=body)
    assert serializer.is_valid(), serializer.errors
    return body


@pytest.mark.parametrize("domain", ["trainer", "policy"])
def test_fail_fast_cancels_with_trainer_policy_unreachable_when_attempted_nonzero(
    trainer, chat_agent, started, monkeypatch, domain
):
    """B2/B6: When ALK emits failure.domain='trainer' (or 'policy') &
    code='trainer_policy_unreachable' (with policy_attempted_calls > 0 and
    policy_calls == 0), executions are NOT replayed on a new sandbox and
    fail_fast cancels cleanly with trainer_policy_unreachable."""
    from simulate.services.hosted_harness import executions_without_result
    from simulate.services.hosted_harness_ingestion import ingest_result_receipt

    cancelled_workflows = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: cancelled_workflows.append(job_id),
    )

    run_id = _start(
        trainer, {"trials": 2, "task_specs": _train_tasks(chat_agent)[:2]}
    ).json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    executions = list(run.scenario_executions.order_by("trial_index", "id"))

    for execution in executions[:2]:
        body = _build_alk_receipt_body(
            run=run,
            attempt=attempt,
            execution=execution,
            status="errored",
            policy_calls=0,
            policy_attempted_calls=2,
            failure={
                "domain": domain,
                "stage": "running",
                "code": "trainer_policy_unreachable",
                "message": "trainer returned 503",
            },
        )
        ingest_result_receipt(attempt, body, replay_usage=False)

    # FailureDomain.TRAINER / policy receipts are terminal for the episode: never replayed.
    remaining = executions_without_result(run, attempt.attempt_number)
    delivered_keys = {ex.execution_key for ex in executions[:2]}
    assert not (set(remaining or []) & delivered_keys)

    run.refresh_from_db()
    assert run.cancel_reason == "trainer_policy_unreachable"
    assert cancelled_workflows == [str(run.id)]
    ep_resp = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()
    assert ep_resp["cancel_reason"] == "trainer_policy_unreachable"
    assert ep_resp["error"]["code"] == "trainer_policy_unreachable"


def test_trainer_failure_domain_cancels_immediately_and_never_replays(
    trainer, chat_agent, started, monkeypatch
):
    """'trainer' is in HARNESS_FAILURE_DOMAINS, NOT in PLATFORM_FAILURE_DOMAINS, and
    cancels a multi-episode Path B run on the very first receipt."""
    from simulate.serializers.hosted_harness import HARNESS_FAILURE_DOMAINS
    from simulate.services.hosted_harness import (
        PLATFORM_FAILURE_DOMAINS,
        executions_without_result,
    )
    from simulate.services.hosted_harness_ingestion import ingest_result_receipt

    assert "trainer" in HARNESS_FAILURE_DOMAINS
    assert "trainer" not in PLATFORM_FAILURE_DOMAINS

    cancelled_workflows = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: cancelled_workflows.append(job_id),
    )

    run_id = _start(
        trainer, {"trials": 2, "task_specs": _train_tasks(chat_agent)[:2]}
    ).json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    execution, execution2 = list(
        run.scenario_executions.order_by("trial_index", "id")[:2]
    )

    body = _build_alk_receipt_body(
        run=run,
        attempt=attempt,
        execution=execution,
        status="errored",
        policy_calls=0,
        policy_attempted_calls=0,
        failure={
            "domain": "trainer",
            "stage": "run",
            "code": "trainer_policy_unreachable",
            "message": "trainer policy endpoint unreachable",
        },
    )
    ingest_result_receipt(attempt, body, replay_usage=False)

    remaining = executions_without_result(run, attempt.attempt_number)
    assert execution.execution_key not in set(remaining or [])

    run.refresh_from_db()
    assert run.cancel_reason is None
    assert cancelled_workflows == []

    body2 = _build_alk_receipt_body(
        run=run,
        attempt=attempt,
        execution=execution2,
        status="errored",
        policy_calls=0,
        policy_attempted_calls=0,
        failure={
            "domain": "trainer",
            "stage": "run",
            "code": "trainer_policy_unreachable",
            "message": "trainer policy endpoint unreachable",
        },
    )
    ingest_result_receipt(attempt, body2, replay_usage=False)

    run.refresh_from_db()
    assert run.cancel_reason == "trainer_policy_unreachable"
    assert cancelled_workflows == [str(run.id)]
    view = rl_runs.run_view(run)
    assert view["cancel_reason"] == "trainer_policy_unreachable"
    assert view["error"]["code"] == "trainer_policy_unreachable"


def test_fail_fast_does_not_cancel_on_partial_trainer_failure(
    trainer, chat_agent, started, monkeypatch
):
    """Partial failure where at least 1 call succeeded (policy_calls > 0) must never cancel."""
    from simulate.services.hosted_harness_ingestion import (
        canonical_digest,
        ingest_result_receipt,
    )

    cancelled_workflows = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: cancelled_workflows.append(job_id),
    )

    run_id = _start(
        trainer, {"trials": 2, "task_specs": _train_tasks(chat_agent)[:2]}
    ).json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    executions = list(run.scenario_executions.order_by("trial_index", "id"))

    for idx, (policy_calls, attempted_calls) in enumerate([(0, 2), (1, 2)]):
        execution = executions[idx]
        body = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(run.id),
            "attempt_id": str(attempt.id),
            "attempt_number": attempt.attempt_number,
            "scenario_key": execution.execution_key,
            "scenario_id": str(execution.source_scenario.scenario_id),
            "scenario_attempt": 1,
            "execution_key": execution.execution_key,
            "trial_index": execution.trial_index,
            "status": "passed" if policy_calls else "errored",
            "sub_goals": [],
            "evaluations": [],
            "call": {
                "started_at": "2026-12-01T00:00:00.000Z",
                "ended_at": "2026-12-01T00:00:05.000Z",
                "duration_ms": 5000,
                "turns": 1,
                "transcript_artifact": None,
                "recording_artifacts": [],
                "policy_calls": policy_calls,
                "policy_attempted_calls": attempted_calls,
            },
            "failure": None,
        }
        body["digest"] = canonical_digest(body)
        ingest_result_receipt(attempt, body, replay_usage=False)

    run.refresh_from_db()
    assert run.cancel_reason is None
    assert cancelled_workflows == []


def test_gateway_launch_forwards_rl_attempt_for_lost_attempt_replay(
    trainer, chat_agent, started, settings, monkeypatch
):
    """RL runs send 1-based rl_attempt (incremented on lost-attempt replay) without
    attempt_offset/FI_HARNESS_ATTEMPT_OFFSET, and preserve call.attempt_id."""
    from simulate.services.hosted_harness import executions_without_result
    from simulate.services.hosted_harness_ingestion import (
        canonical_digest,
        ingest_result_receipt,
    )
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    run = HostedHarnessJob.no_workspace_objects.get(id=_start(trainer).json()["run_id"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "k",
        },
    )

    client1 = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client1
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    gateway.launch(run, endpoint_base_url="https://platform.example.com")

    job1 = json.loads(client1.sandbox.fs.uploads["/work/job.json"])
    assert job1["metadata"]["rl_attempt"] == 1
    assert job1["metadata"]["policy_endpoint"]["rl_attempt"] == 1
    assert "attempt_offset" not in job1["metadata"]
    assert "infra_attempt" not in job1["metadata"]
    assert "platform_attempt" not in job1["metadata"]
    assert "FI_HARNESS_ATTEMPT_OFFSET" not in (
        client1.sandbox.process.session_request.env or {}
    )

    # Platform lost-attempt replay on the SAME call_execution_id: attempt1 fails with
    # PLATFORM_FAILURE_DOMAINS -> executions_without_result selects it -> attempt2 launched.
    attempt1 = run.attempts.get(attempt_number=1)
    execution = run.scenario_executions.first()
    assert execution is not None
    original_call_execution_id = execution.call_execution_id
    _receipt(
        run,
        attempt1,
        execution,
        "errored",
        scenario_attempt=1,
        failure={"domain": "infrastructure", "code": "sandbox_lost"},
    )
    assert execution.execution_key in (executions_without_result(run, 1) or [])
    assert rl_runs._episode(run, execution)["attempt_id"] is None

    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.QUEUED,
        current_stage="queued",
    )
    run.refresh_from_db()
    client2 = _Daytona()
    gateway.client = client2
    gateway.launch(run, endpoint_base_url="https://platform.example.com")

    job2 = json.loads(client2.sandbox.fs.uploads["/work/job.json"])
    assert job2["metadata"]["rl_attempt"] == 2
    assert job2["metadata"]["policy_endpoint"]["rl_attempt"] == 2
    assert "attempt_offset" not in job2["metadata"]

    attempt2 = run.attempts.get(attempt_number=2)
    HostedHarnessReceipt._base_manager.filter(execution=execution).delete()
    execution.refresh_from_db()
    body = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(run.id),
        "attempt_id": str(attempt2.id),
        "attempt_number": attempt2.attempt_number,
        "scenario_key": execution.execution_key,
        "scenario_id": str(execution.source_scenario.scenario_id),
        "scenario_attempt": 1,
        "execution_key": execution.execution_key,
        "trial_index": execution.trial_index,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "call": {
            "started_at": "2026-12-01T00:00:00.000Z",
            "ended_at": "2026-12-01T00:00:05.000Z",
            "duration_ms": 5000,
            "turns": 1,
            "transcript_artifact": None,
            "recording_artifacts": [],
            "attempt_id": "2.1",
            "policy_calls": 2,
            "policy_attempted_calls": 2,
        },
        "failure": None,
    }
    body["digest"] = canonical_digest(body)
    ingest_result_receipt(attempt2, body, replay_usage=False)
    execution.refresh_from_db()
    assert execution.call_execution_id == original_call_execution_id
    ep2 = rl_runs._episode(run, execution)
    assert ep2["finished"] is True
    assert ep2["attempt_number"] == 1
    assert ep2["attempt_id"] == "2.1"


def test_old_receipts_and_non_rl_backfill_degrade_safely(
    trainer, chat_agent, started, monkeypatch
):
    """Old receipts without call.attempt_id show attempt_id=None (null in JSON),
    and non-RL backfill keeps scenario_attempt=1."""
    from simulate.services.hosted_harness_ingestion import (
        _backfill_missing_receipts,
        canonical_digest,
        ingest_result_receipt,
    )

    run_id = _start(
        trainer, {"trials": 1, "task_specs": _train_tasks(chat_agent)[:1]}
    ).json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    execution = run.scenario_executions.first()
    assert execution is not None

    # Old ALK + New Platform: no attempt_id or policy_attempted_calls in call.
    old_body = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(run.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "scenario_key": execution.execution_key,
        "scenario_id": str(execution.source_scenario.scenario_id),
        "scenario_attempt": 1,
        "execution_key": execution.execution_key,
        "trial_index": execution.trial_index,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "call": {
            "started_at": "2026-12-01T00:00:00.000Z",
            "ended_at": "2026-12-01T00:00:05.000Z",
            "duration_ms": 5000,
            "turns": 1,
            "transcript_artifact": None,
            "recording_artifacts": [],
            "policy_calls": 1,
        },
        "failure": None,
    }
    old_body["digest"] = canonical_digest(old_body)
    ingest_result_receipt(attempt, old_body, replay_usage=False)
    ep_resp = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()
    assert ep_resp["episodes"][0]["attempt_id"] is None

    # Non-RL backfill on attempt_number=2 keeps scenario_attempt=1.
    non_rl_job, _ = create_selected_harness_run(
        run.environment,
        scenario_keys=[execution.source_scenario.scenario_key],
        split="train",
        trials=1,
        idempotency_key=f"non-rl:{uuid.uuid4()}",
    )
    attempt2 = register_attempt(
        non_rl_job.id, endpoint_base_url="https://p.example"
    ).attempt
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt2.id).update(
        attempt_number=2
    )
    attempt2.refresh_from_db()
    non_rl_exec = non_rl_job.scenario_executions.first()
    assert non_rl_exec is not None
    _backfill_missing_receipts(attempt2)
    backfilled = HostedHarnessReceipt.no_workspace_objects.get(
        job=non_rl_job, execution=non_rl_exec
    )
    assert backfilled.body["scenario_attempt"] == 1


def test_start_run_sets_parallelism_bounded_by_slots_org_cap_and_episodes(
    trainer, chat_agent, started, settings
):
    """B9: Path B runs set parallelism = min(HARNESS_MAX_WORLD_SLOTS, org_session_cap,
    task_count * trials) and accept optional parallelism bounded by the same caps."""
    settings.HARNESS_MAX_WORLD_SLOTS = 8
    settings.RL_MAX_LIVE_SANDBOXES = 20
    tasks = _train_tasks(chat_agent)
    assert len(tasks) >= 4

    # 4 tasks * 2 trials = 8 -> parallelism=8.
    resp1 = _start(trainer, {"task_specs": tasks[:4], "trials": 2})
    assert resp1.status_code == 201, resp1.content
    assert resp1.json()["parallelism"] == 8

    # 1 task * 2 trials = 2 -> parallelism=2 (bounded by episode count).
    resp2 = _start(trainer, {"task_specs": tasks[:1], "trials": 2})
    assert resp2.status_code == 201, resp2.content
    assert resp2.json()["parallelism"] == 2

    # Optional parallelism=3 is honored when below caps.
    resp3 = _start(trainer, {"task_specs": tasks[:4], "trials": 2, "parallelism": 3})
    assert resp3.status_code == 201, resp3.content
    assert resp3.json()["parallelism"] == 3

    # Optional parallelism=8 is bounded by org_session_cap (4 here); >8 is refused.
    settings.RL_MAX_LIVE_SANDBOXES = 4
    resp4 = _start(trainer, {"task_specs": tasks[:4], "trials": 2, "parallelism": 8})
    assert resp4.status_code == 201, resp4.content
    assert resp4.json()["parallelism"] == 4

    resp5 = _start(trainer, {"task_specs": tasks[:4], "trials": 2, "parallelism": 9})
    assert resp5.status_code == 400
    assert resp5.json()["error"] == "parallelism_invalid"


def test_policy_model_persists_forwards_and_exposes_declared_model(
    trainer, chat_agent, started, settings, monkeypatch
):
    """GAPS B11: optional policy.model is validated, stored, forwarded, and exposed."""
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    resp = _start(
        trainer,
        {"policy": {**POLICY, "model": "Qwen/Qwen2.5-3B-Instruct"}},
    )
    assert resp.status_code == 201, resp.content
    assert resp.json()["policy"] == {
        "base_url": POLICY["base_url"],
        "model": "Qwen/Qwen2.5-3B-Instruct",
    }

    listed = trainer.get(f"{BASE}/runs")
    assert listed.status_code == 200
    assert listed.json()["runs"][0]["policy"]["model"] == "Qwen/Qwen2.5-3B-Instruct"

    run = HostedHarnessJob.no_workspace_objects.get(id=resp.json()["run_id"])
    assert rl_runs.policy_model(run) == "Qwen/Qwen2.5-3B-Instruct"
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "k",
        },
    )
    gateway.launch(run, endpoint_base_url="https://platform.example.com")
    job_doc = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert job_doc["metadata"]["policy_endpoint"]["model"] == "Qwen/Qwen2.5-3B-Instruct"


def test_hosted_agent_evaluation_accepts_policy_without_unpack_error(
    trainer, chat_agent, started, settings
):
    """hosted_agent blind evaluation unpacks rl_runs._policy's 4-tuple and returns 202."""
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True

    response = trainer.post(
        f"{BASE}/evaluations",
        json.dumps(
            {
                "env_name": ENV,
                "checkpoint_id": "ckpt-path-b",
                "mode": "hosted_agent",
                "policy": {
                    "base_url": POLICY["base_url"],
                    "api_key": POLICY["api_key"],
                },
                "trials": 1,
            }
        ),
        content_type="application/json",
    )

    assert response.status_code == 202, response.content
    assert response.json()["mode"] == "hosted_agent"


def test_live_e2b_source_chat_lock_starts_run_with_certify_enabled_and_world_ir(
    settings, storage, user, workspace, started
):
    """_create_source_chat_lock certifies cleanly and ships generic-harness/world-ir.json."""
    from simulate.services.harness_environment import environment_name
    from simulate.services.harness_versioning import archives, assembly
    from simulate.tests.test_rl_path_b_live_e2b import _create_source_chat_lock

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True

    lock, _uploaded = _create_source_chat_lock(user, workspace)
    client = _Client()
    key = _key(workspace.organization, workspace, user, "rl_trainer")
    client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")

    resp = client.post(
        f"{BASE}/runs",
        json.dumps(
            {
                "env_name": environment_name(lock.environment),
                "policy": POLICY,
                "trials": 1,
            }
        ),
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content

    run = HostedHarnessJob.no_workspace_objects.get(id=resp.json()["run_id"])
    assert run.payload["source"]["kind"] == "archive"
    assert run.payload["source"]["archive_artifact_id"]
    assembled = assembly.prepare_launch(run)
    assert assembled is not None and assembled.outcome == "hit"
    run.refresh_from_db()
    archive_key = run.payload["metadata"]["authoring_object_key"]
    tree = archives.read_archive(archives.get_archive(archive_key))
    assert "generic-harness/world-ir.json" in tree
    assert "world.sqlite" in tree
    assert assembly.SEALED_MANIFEST in tree
    assert "environment-bundle/contract.json" in tree
    assert "environment-bundle/seed/world.sql" in tree
    manifest = json.loads(tree[assembly.SEALED_MANIFEST])
    assert manifest["runtime"]["control_service"] == "agent"
    assert any(
        p["name"] == "agent" and p["user"] == "svc-agent" for p in manifest["processes"]
    )
    assert len(manifest["files"]) > 0
    source_model = json.loads(tree["generic-harness/source-model.json"])
    assert any(p["name"] == "agent" for p in source_model["processes"])


def test_live_e2b_storage_guard_rejects_non_local_and_cached_cloud_clients(monkeypatch):
    """Live E2B storage guard must check S3_ENDPOINT/S3_ENDPOINT_URL and cached client state."""
    from minio import Minio

    from simulate.tests.test_rl_path_b_live_e2b import _require_local_minio_storage
    from tfc.utils import storage_client

    monkeypatch.setenv("STORAGE_BACKEND", "minio")
    monkeypatch.setenv("MINIO_URL", "http://localhost:9000")
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "_client", None)

    with pytest.raises(pytest.skip.Exception):
        _require_local_minio_storage()

    monkeypatch.setenv("S3_ENDPOINT", "http://localhost:9000")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")
    with pytest.raises(pytest.skip.Exception):
        _require_local_minio_storage()

    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(
        storage_client, "_client", Minio("s3.amazonaws.com", secure=True)
    )
    with pytest.raises(pytest.skip.Exception):
        _require_local_minio_storage()

    monkeypatch.setattr(storage_client, "_client", None)
    client = _require_local_minio_storage()
    assert client._base_url.host == "localhost:9000"


def _isolation_boot(
    monkeypatch,
    settings,
    *,
    require_isolation: bool,
    health_payload: dict | None = None,
    command_error: Exception | None = None,
):
    """Run one RL session boot through the front door with a faked provider and /health."""
    from simulate.models import RlSession
    from simulate.services import hosted_harness_gateway, hosted_sandbox, rl_sessions
    from simulate.tests.test_rl_front_door import (
        FakeProvider,
        FakeSandbox,
        _call,
        _open,
        _Response,
    )

    settings.RL_SESSION_REQUIRE_ISOLATION = require_isolation
    monkeypatch.setattr(
        hosted_harness_gateway,
        "_platform_simulator_material",
        lambda: {"AGENTCC_BASE_URL": "https://gateway.example", "AGENTCC_API_KEY": "k"},
    )
    provider = FakeProvider()
    monkeypatch.setattr(hosted_sandbox, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(rl_sessions, "_PREVIEWS", {})
    monkeypatch.setattr(rl_sessions, "_start_boot", rl_sessions.boot)
    monkeypatch.setattr(rl_sessions, "_start_tools_discovery", lambda *_a, **_kw: None)

    def _sandbox_call(method, url, headers=None, data=b"", json=None, **_kwargs):
        body = data if json is None else __import__("json").dumps(json)
        bearer = (headers or {}).get("Authorization", "")
        server = next(
            (one for one in provider.servers if bearer == f"Bearer {one.token}"),
            provider.server,
        )
        assert server is not None, "no sandbox is up to take the call"
        return server.handle(method, url, headers or {}, body or b"")

    monkeypatch.setattr(
        rl_sessions.requests, "request", lambda m, u, **kw: _sandbox_call(m, u, **kw)
    )
    monkeypatch.setattr(
        rl_sessions.requests, "get", lambda u, **kw: _sandbox_call("GET", u, **kw)
    )
    monkeypatch.setattr(
        rl_sessions.requests, "post", lambda u, **kw: _sandbox_call("POST", u, **kw)
    )
    requests_sent = []

    orig_create = provider.create

    def recording_create(spec, *, timeout):
        sandbox = orig_create(spec, timeout=timeout)
        orig_exec = sandbox.process.execute_session_command

        def wrapped_exec(session_id, request):
            requests_sent.append(request)
            if command_error is not None:
                raise command_error
            return orig_exec(session_id, request)

        sandbox.process.execute_session_command = wrapped_exec
        return sandbox

    monkeypatch.setattr(provider, "create", recording_create)

    if health_payload is not None:
        orig_handle = FakeSandbox.handle

        def custom_health(self, method, url, headers, body):
            if url.removeprefix(FakeSandbox.URL + "/").partition("?")[0] == "health":
                return _Response(200, health_payload)
            return orig_handle(self, method, url, headers, body)

        monkeypatch.setattr(FakeSandbox, "handle", custom_health)

    def run_boot(trainer_client):
        sid = _open(trainer_client)
        # First call triggers synchronous boot in test eager mode or returns 503;
        # second call sees READY or 410.
        first = _call(
            trainer_client, "post", "/create", sid, {"split": "train", "index": 0}
        )
        second = _call(
            trainer_client, "post", "/create", sid, {"split": "train", "index": 0}
        )
        session = RlSession.no_workspace_objects.get(id=sid)
        return sid, session, first, second, requests_sent, provider

    return run_boot


def test_boot_sends_harness_step_and_requires_isolation(
    trainer, lock, monkeypatch, settings
):
    from simulate.services.hosted_sandbox import SandboxCommandStep
    from simulate.services.rl_sessions import SERVER_COMMAND

    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=True,
        health_payload={"status": "ok", "isolation": "per_user"},
    )
    _sid, session, _first, second, requests_sent, _provider = run_boot(trainer)

    assert session.state == session.State.READY
    assert second.status_code == 200
    assert len(requests_sent) == 1
    assert requests_sent[0].steps == (SandboxCommandStep(SERVER_COMMAND, harness=True),)
    assert requests_sent[0].require_isolation is True


def test_boot_fails_session_when_health_lacks_isolation(
    trainer, lock, monkeypatch, settings
):
    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=True,
        health_payload={"status": "ok"},
    )
    _sid, session, _first, second, _requests_sent, provider = run_boot(trainer)

    assert session.state == session.State.FAILED
    assert session.failure is not None
    assert session.failure["code"] == "sandbox_isolation_unavailable"
    assert provider.deleted == ["sbx-0"]
    assert second.status_code == 410
    assert second.json()["error"] == "sandbox_isolation_unavailable"
    assert "RL_SESSION_REQUIRE_ISOLATION" not in second.json()["message"]
    assert "E2B" not in second.json()["message"]
    assert "retry shortly" not in second.json()["message"]


def test_boot_fails_session_when_marker_missing(trainer, lock, monkeypatch, settings):
    from simulate.services.hosted_sandbox import SandboxIsolationUnavailable

    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=True,
        command_error=SandboxIsolationUnavailable("isolation marker missing"),
    )
    _sid, session, _first, second, _requests_sent, provider = run_boot(trainer)

    assert session.state == session.State.FAILED
    assert session.failure is not None
    assert session.failure["code"] == "sandbox_isolation_unavailable"
    assert provider.deleted == ["sbx-0"]
    assert second.status_code == 410
    assert second.json()["error"] == "sandbox_isolation_unavailable"
    assert "RL_SESSION_REQUIRE_ISOLATION" not in second.json()["message"]
    assert "E2B" not in second.json()["message"]
    assert "retry shortly" not in second.json()["message"]


def test_boot_serves_when_health_per_user(trainer, lock, monkeypatch, settings):
    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=True,
        health_payload={"status": "ok", "isolation": "per_user"},
    )
    _sid, session, _first, second, _requests_sent, _provider = run_boot(trainer)

    assert session.state == session.State.READY
    assert second.status_code == 200


def test_setting_off_sends_steps_without_requirement(
    trainer, lock, monkeypatch, settings
):
    import structlog.testing

    from simulate.services.hosted_sandbox import SandboxCommandStep
    from simulate.services.rl_sessions import SERVER_COMMAND

    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=False,
        health_payload={"status": "ok", "isolation": "fixed_user"},
    )
    with structlog.testing.capture_logs() as logged:
        _sid, session, _first, second, requests_sent, _provider = run_boot(trainer)

    assert session.state == session.State.READY
    assert second.status_code == 200
    assert requests_sent[0].steps == (SandboxCommandStep(SERVER_COMMAND, harness=True),)
    assert requests_sent[0].require_isolation is False
    assert any(entry["event"] == "rl_session_unisolated" for entry in logged)


def test_boot_fails_when_health_unavailable_even_with_setting_off(
    trainer, lock, monkeypatch, settings
):
    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=False,
        health_payload={"status": "ok", "isolation": "unavailable"},
    )
    _sid, session, _first, second, _requests_sent, provider = run_boot(trainer)

    assert session.state == session.State.FAILED
    assert session.failure is not None
    assert session.failure["code"] == "sandbox_isolation_unavailable"
    assert provider.deleted == ["sbx-0"]
    assert second.status_code == 410


def test_setting_off_serves_fixed_user(trainer, lock, monkeypatch, settings):
    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=False,
        health_payload={"status": "ok", "isolation": "fixed_user"},
    )
    _sid, session, _first, second, _requests_sent, _provider = run_boot(trainer)

    assert session.state == session.State.READY
    assert second.status_code == 200


def test_boot_logs_isolation(trainer, lock, monkeypatch, settings):
    import structlog.testing

    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=True,
        health_payload={"status": "ok", "isolation": "per_user"},
    )
    with structlog.testing.capture_logs() as logged:
        _sid, session, _first, _second, _requests_sent, _provider = run_boot(trainer)

    assert session.state == session.State.READY
    booted = [entry for entry in logged if entry["event"] == "rl_session_booted"]
    assert len(booted) == 1
    assert booted[0]["isolation"] == "per_user"


def test_boot_refuses_missing_health_isolation_when_setting_off(
    trainer, lock, monkeypatch, settings
):
    from simulate.services.hosted_sandbox import SandboxCommandStep
    from simulate.services.rl_sessions import SERVER_COMMAND

    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=False,
        health_payload={"status": "ok"},
    )
    _sid, session, _first, second, requests_sent, provider = run_boot(trainer)

    assert requests_sent[0].steps == (SandboxCommandStep(SERVER_COMMAND, harness=True),)
    assert session.state == session.State.FAILED
    assert session.failure is not None
    assert session.failure["code"] == "sandbox_isolation_unavailable"
    assert provider.deleted == ["sbx-0"]
    assert second.status_code == 410


def test_setting_off_does_not_log_unisolated_when_per_user(
    trainer, lock, monkeypatch, settings
):
    import structlog.testing

    run_boot = _isolation_boot(
        monkeypatch,
        settings,
        require_isolation=False,
        health_payload={"status": "ok", "isolation": "per_user"},
    )
    with structlog.testing.capture_logs() as logged:
        _sid, session, _first, second, _requests_sent, _provider = run_boot(trainer)

    assert session.state == session.State.READY
    assert second.status_code == 200
    assert not any(entry["event"] == "rl_session_unisolated" for entry in logged)


def test_runs_pinning_accepts_matching_lock_and_digest(trainer, chat_agent, started):
    from simulate.services.rl_sessions import Playable

    record = Playable.of(chat_agent).release_record
    env_digest = record["environment"]["digest"]
    suite_digest = record["suite"]["digest"]

    assert _start(trainer, {"lock_id": str(chat_agent.id)}).status_code == 201
    assert _start(trainer, {"lock_id": str(chat_agent.id).upper()}).status_code == 201
    assert _start(trainer, HTTP_X_LOCK_ID=str(chat_agent.id)).status_code == 201
    assert _start(trainer, HTTP_X_LOCK_ID=str(chat_agent.id).upper()).status_code == 201
    assert (
        _start(
            trainer,
            {"lock_id": str(chat_agent.id)},
            HTTP_X_LOCK_ID=str(chat_agent.id).upper(),
        ).status_code
        == 201
    )
    assert _start(trainer, {"lock_id": None, "release_digest": None}).status_code == 201
    assert _start(trainer, {"lock_id": "", "release_digest": ""}).status_code == 201
    for digest in (env_digest, suite_digest, f"{env_digest}:{suite_digest}"):
        assert _start(trainer, {"release_digest": digest}).status_code == 201
    assert _start(trainer, HTTP_X_RELEASE_DIGEST=env_digest).status_code == 201
    assert (
        _start(
            trainer,
            {"lock_id": str(chat_agent.id), "release_digest": env_digest},
            HTTP_X_LOCK_ID=str(chat_agent.id).upper(),
            HTTP_X_RELEASE_DIGEST=env_digest,
        ).status_code
        == 201
    )


def test_runs_pinning_refuses_malformed_and_mismatched_pins(
    trainer, chat_agent, started
):
    bad_header = _start(trainer, HTTP_X_LOCK_ID="not-a-uuid")
    assert bad_header.status_code == 400
    assert bad_header.json()["error"] == "invalid_lock_id"
    assert "Invalid lock id" in bad_header.json()["message"]

    bad_body = _start(trainer, {"lock_id": "not-a-uuid"})
    assert bad_body.status_code == 400
    assert bad_body.json()["error"] == "invalid_lock_id"
    assert "Invalid lock id" in bad_body.json()["message"]

    other_id = str(uuid.uuid4())
    cases = [
        ({"lock_id": other_id}, {}),
        ({}, {"HTTP_X_LOCK_ID": other_id}),
        ({"release_digest": "sha256:" + "0" * 64}, {}),
        ({}, {"HTTP_X_RELEASE_DIGEST": "sha256:" + "0" * 64}),
        ({"lock_id": other_id}, {"HTTP_X_LOCK_ID": str(chat_agent.id)}),
        ({"lock_id": str(chat_agent.id)}, {"HTTP_X_LOCK_ID": other_id}),
        (
            {"release_digest": "sha256:" + "1" * 64},
            {"HTTP_X_RELEASE_DIGEST": "sha256:" + "2" * 64},
        ),
    ]
    for body, headers in cases:
        response = _start(trainer, body, **headers)
        assert response.status_code == 409, (body, headers, response.content)
        assert response.json()["error"] == "lock_mismatch"

    assert not started
    assert not HostedHarnessJob.no_workspace_objects.filter(
        payload__metadata__has_key="policy_endpoint"
    ).exists()
    assert not _stored_keys().exists()


def test_runs_pinning_targets_older_active_lock(
    trainer, chat_agent, started, user, monkeypatch
):
    from simulate.models import HarnessEnvironmentVersion
    from simulate.services.rl_sessions import Playable

    monkeypatch.setattr(
        "simulate.services.harness_versioning.assembly.bundle_ready",
        lambda *args: True,
    )

    environment = chat_agent.environment
    older_lock = chat_agent
    older_record = Playable.of(older_lock).release_record
    older_env_digest = older_record["environment"]["digest"]
    older_suite_digest = older_record["suite"]["digest"]

    old_env_version = older_lock.environment_version
    new_env_version = HarnessEnvironmentVersion.no_workspace_objects.create(
        job=environment,
        organization=environment.organization,
        workspace=environment.workspace,
        version_number=2,
        status="active",
        origin="manual",
        hash="sha256:" + "f" * 64,
        hash_kind=HashKind.TREE_V1,
        archive_object_key=f"{old_env_version.archive_object_key}-v2",
        archive_sha256="f" * 64,
        archive_size=old_env_version.archive_size,
        parent=old_env_version,
    )
    environment.environment_version = new_env_version
    environment.save(update_fields=["environment_version", "updated_at"])
    _suite(environment, _scenarios(20))
    lock_version(
        environment,
        environment_version_id=new_env_version.id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )
    newer_lock = (
        HarnessLockedVersion.no_workspace_objects.filter(environment=environment)
        .order_by("-locked_at")
        .first()
    )
    assert newer_lock is not None and newer_lock.id != older_lock.id
    assert older_lock.unlocked_at is None
    assert newer_lock.unlocked_at is None
    assert newer_lock.locked_at > older_lock.locked_at

    # Without a pin, the newest active lock is used.
    unpinned = _start(trainer)
    assert unpinned.status_code == 201
    unpinned_run = HostedHarnessJob.no_workspace_objects.get(
        id=unpinned.json()["run_id"]
    )
    assert unpinned_run.locked_version_id == newer_lock.id

    # Pinning the older active lock by body lock_id or X-Lock-Id targets that older lock.
    for body, headers in (
        ({"lock_id": str(older_lock.id)}, {}),
        ({}, {"HTTP_X_LOCK_ID": str(older_lock.id).upper()}),
        (
            {
                "lock_id": str(older_lock.id),
                "release_digest": f"{older_env_digest}:{older_suite_digest}",
            },
            {},
        ),
        (
            {"release_digest": f"{older_env_digest}:{older_suite_digest}"},
            {},
        ),
    ):
        response = _start(trainer, body, **headers)
        assert response.status_code == 201, (body, headers, response.content)
        run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
        assert run.locked_version_id == older_lock.id
        assert run.environment_version_id == older_lock.environment_version_id
        assert run.suite_version_id == older_lock.suite_version_id

    # Pinning older lock_id with newer lock's digest must still be refused with 409.
    newer_digest = Playable.of(newer_lock).release_record["environment"]["digest"]
    mismatch = _start(
        trainer,
        {"lock_id": str(older_lock.id), "release_digest": newer_digest},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["error"] == "lock_mismatch"


def test_runs_pinning_release_digest_when_scenarios_changed(
    trainer, chat_agent, started, user, monkeypatch
):
    from simulate.services.rl_sessions import Playable

    monkeypatch.setattr(
        "simulate.services.harness_versioning.assembly.bundle_ready",
        lambda *args: True,
    )

    environment = chat_agent.environment
    older_lock = chat_agent
    older_record = Playable.of(older_lock).release_record
    env_digest = older_record["environment"]["digest"]
    older_suite_digest = older_record["suite"]["digest"]

    # New lock shares the same environment_version (same env_digest) with changed scenarios.
    _suite(environment, _scenarios(22))
    lock_version(
        environment,
        environment_version_id=older_lock.environment_version_id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )
    newer_lock = (
        HarnessLockedVersion.no_workspace_objects.filter(environment=environment)
        .order_by("-locked_at")
        .first()
    )
    assert newer_lock is not None and newer_lock.id != older_lock.id
    newer_suite_digest = Playable.of(newer_lock).release_record["suite"]["digest"]
    assert newer_suite_digest != older_suite_digest

    # Pinning the full env:suite digest (or suite digest) selects the older lock.
    for digest in (older_suite_digest, f"{env_digest}:{older_suite_digest}"):
        response = _start(trainer, {"release_digest": digest})
        assert response.status_code == 201, (digest, response.content)
        run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
        assert run.locked_version_id == older_lock.id
        assert run.suite_version_id == older_lock.suite_version_id

    # Env-only release_digest is ambiguous when active locks have different suites: refuse 409.
    env_only = _start(trainer, {"release_digest": env_digest})
    assert env_only.status_code == 409
    assert env_only.json()["error"] == "lock_mismatch"
    assert "lock_id" in env_only.json()["message"]

    from simulate.services import rl_sessions
    from simulate.services.hosted_harness import HostedHarnessError

    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions.verify_playable_pin(
            Playable.of(newer_lock),
            release_digest=env_digest,
            check_ambiguous=True,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "lock_mismatch"


def test_open_session_env_only_pin_survives_new_suite_lock(
    trainer, lock, monkeypatch, user
):
    from types import SimpleNamespace

    from simulate.models import RlSession
    from simulate.services import hosted_sandbox, rl_sessions
    from simulate.tests.test_rl_front_door import (
        STREAM,
        FakeProvider,
        FakeSandbox,
        _content,
        _events,
    )

    provider = FakeProvider()
    monkeypatch.setattr(hosted_sandbox, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(rl_sessions, "_PREVIEWS", {})

    def _sandbox_call(method, url, headers=None, data=b"", json=None, **_kwargs):
        body = data if json is None else __import__("json").dumps(json)
        return provider.server.handle(method, url, headers or {}, body or b"")

    monkeypatch.setattr(
        rl_sessions.requests, "request", lambda m, u, **kw: _sandbox_call(m, u, **kw)
    )
    monkeypatch.setattr(
        rl_sessions.requests, "get", lambda u, **kw: _sandbox_call("GET", u, **kw)
    )
    monkeypatch.setattr(
        rl_sessions.requests, "post", lambda u, **kw: _sandbox_call("POST", u, **kw)
    )

    environment = lock.environment
    env_digest = lock.environment_version.hash

    # Open a session with an environment-only pin while only one active lock exists.
    opened = trainer.post(
        f"{BASE}/create_session",
        {},
        format="json",
        HTTP_X_DEPLOYMENT=ENV,
        HTTP_X_RELEASE_DIGEST=env_digest,
        **STREAM,
    )
    assert opened.status_code == 200, _content(opened)
    sid = dict(_events(_content(opened)))["task_id"]

    session_obj = RlSession.no_workspace_objects.get(id=sid)
    server = FakeSandbox(session_obj.bearer())
    server.served = {"environment": ENV}
    server.sessions[session_obj.sandbox_session_id] = {"finished": False}
    provider.server = server
    RlSession.no_workspace_objects.filter(id=sid).update(
        state=RlSession.State.READY,
        provider_ref="sbx-live-pin",
    )
    rl_sessions._PREVIEWS["sbx-live-pin"] = (
        SimpleNamespace(url=server.URL, headers={}),
        __import__("time").monotonic(),
    )

    # Lock a second suite on the same environment version while the session is open.
    _suite(environment, _scenarios(22))
    lock_version(
        environment,
        environment_version_id=lock.environment_version_id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )

    # The already-open session must still succeed on /ping and /call with the env-only pin.
    ping_resp = trainer.post(
        f"{BASE}/ping",
        {},
        format="json",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_RELEASE_DIGEST=env_digest,
    )
    assert ping_resp.status_code == 200, ping_resp.content
    assert ping_resp.json() == {"status": "ok"}

    call_resp = trainer.post(
        f"{BASE}/call",
        {"name": "lookup_order", "input": {}},
        format="json",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_RELEASE_DIGEST=env_digest,
    )
    assert call_resp.status_code == 200, call_resp.content

    # Opening a NEW session with the now-ambiguous env-only pin must be refused with 409.
    new_opened = trainer.post(
        f"{BASE}/create_session",
        {},
        format="json",
        HTTP_X_DEPLOYMENT=ENV,
        HTTP_X_RELEASE_DIGEST=env_digest,
        **STREAM,
    )
    assert new_opened.status_code == 409, _content(new_opened)
    assert new_opened.json()["error"] == "lock_mismatch"


def test_x_lock_id_selects_older_active_lock_across_all_rl_endpoints(
    trainer, chat_agent, started, user, monkeypatch, settings
):
    from simulate.models import HarnessEnvironmentVersion, RlEvaluation, RlSession
    from simulate.services import hosted_sandbox, rl_built, rl_sessions
    from simulate.tests.test_rl_front_door import (
        STREAM,
        FakeProvider,
        FakeSandbox,
        _content,
        _events,
    )

    monkeypatch.setattr(
        "simulate.services.harness_versioning.assembly.bundle_ready",
        lambda *args: True,
    )
    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)
    monkeypatch.setattr(
        rl_built,
        "published_tools",
        lambda lock: (
            {
                "tools": [
                    {
                        "name": "older_tool",
                        "description": "older",
                        "input_schema": {"type": "object", "properties": {}},
                    }
                ],
                "speech_tool": None,
                "terminal_tool": None,
            }
            if lock is not None and lock.id == older_lock.id
            else {
                "tools": [
                    {
                        "name": "newer_tool",
                        "description": "newer",
                        "input_schema": {"type": "object", "properties": {}},
                    }
                ],
                "speech_tool": None,
                "terminal_tool": None,
            }
        ),
    )
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True

    provider = FakeProvider()
    server = FakeSandbox("tok-older-pin")
    provider.server = server
    monkeypatch.setattr(hosted_sandbox, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(rl_sessions, "_PREVIEWS", {})

    def _sandbox_call(method, url, headers=None, data=b"", json=None, **_kwargs):
        body = data if json is None else __import__("json").dumps(json)
        return provider.server.handle(method, url, headers or {}, body or b"")

    monkeypatch.setattr(
        rl_sessions.requests, "request", lambda m, u, **kw: _sandbox_call(m, u, **kw)
    )
    monkeypatch.setattr(
        rl_sessions.requests, "get", lambda u, **kw: _sandbox_call("GET", u, **kw)
    )
    monkeypatch.setattr(
        rl_sessions.requests, "post", lambda u, **kw: _sandbox_call("POST", u, **kw)
    )

    environment = chat_agent.environment
    older_lock = chat_agent
    older_train_tasks = sorted(rl_sessions.Playable.of(older_lock).train_tasks())

    old_env_version = older_lock.environment_version
    new_env_version = HarnessEnvironmentVersion.no_workspace_objects.create(
        job=environment,
        organization=environment.organization,
        workspace=environment.workspace,
        version_number=2,
        status="active",
        origin="manual",
        hash="sha256:" + "b" * 64,
        hash_kind=HashKind.TREE_V1,
        archive_object_key=f"{old_env_version.archive_object_key}-v2",
        archive_sha256="b" * 64,
        archive_size=old_env_version.archive_size,
        parent=old_env_version,
    )
    environment.environment_version = new_env_version
    environment.save(update_fields=["environment_version", "updated_at"])
    _suite(environment, _scenarios(22))
    lock_version(
        environment,
        environment_version_id=new_env_version.id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )
    newer_lock = (
        HarnessLockedVersion.no_workspace_objects.filter(environment=environment)
        .order_by("-locked_at")
        .first()
    )
    assert newer_lock is not None and newer_lock.id != older_lock.id
    newer_train_tasks = sorted(rl_sessions.Playable.of(newer_lock).train_tasks())
    assert len(newer_train_tasks) > len(older_train_tasks)

    pin_header = {"HTTP_X_LOCK_ID": str(older_lock.id).upper()}

    # 1. POST /runs
    run_resp = _start(trainer, {}, **pin_header)
    assert run_resp.status_code == 201, run_resp.content
    assert (
        HostedHarnessJob.no_workspace_objects.get(
            id=run_resp.json()["run_id"]
        ).locked_version_id
        == older_lock.id
    )

    # 2. hosted_agent evaluation
    hosted_eval_resp = trainer.post(
        f"{BASE}/evaluations",
        {
            "env_name": ENV,
            "checkpoint_id": "ckpt-older",
            "mode": "hosted_agent",
            "policy": {
                "base_url": "https://checkpoint.example.com/v1",
                "api_key": "sk-test",
            },
        },
        format="json",
        **pin_header,
    )
    assert hosted_eval_resp.status_code == 202, hosted_eval_resp.content
    hosted_eval = RlEvaluation.no_workspace_objects.get(
        id=hosted_eval_resp.json()["evaluation_id"]
    )
    assert hosted_eval.run.locked_version_id == older_lock.id

    # 3. create_session
    session_resp = trainer.post(
        f"{BASE}/create_session",
        {},
        format="json",
        HTTP_X_DEPLOYMENT=ENV,
        **pin_header,
        **STREAM,
    )
    assert session_resp.status_code == 200, _content(session_resp)
    sid = dict(_events(_content(session_resp)))["task_id"]
    assert RlSession.no_workspace_objects.get(id=sid).locked_version_id == older_lock.id

    # 4. tasks
    tasks_resp = trainer.post(
        f"{BASE}/tasks",
        {"split": "train"},
        format="json",
        HTTP_X_DEPLOYMENT=ENV,
        **pin_header,
    )
    assert tasks_resp.status_code == 200, tasks_resp.content
    assert sorted(tasks_resp.json()["tasks"]) == older_train_tasks

    # 5. splits
    splits_resp = trainer.get(
        f"{BASE}/splits",
        HTTP_X_DEPLOYMENT=ENV,
        **pin_header,
    )
    assert splits_resp.status_code == 200, splits_resp.content
    assert splits_resp.json() == [{"name": "train", "type": "train"}]

    # 6. tools
    tools_resp = trainer.get(
        f"{BASE}/tools",
        HTTP_X_DEPLOYMENT=ENV,
        **pin_header,
    )
    assert tools_resp.status_code == 200, tools_resp.content
    assert [t["name"] for t in tools_resp.json()["tools"]] == ["older_tool"]

    # 7. policy_only evaluation
    policy_eval_resp = trainer.post(
        f"{BASE}/evaluations",
        {
            "env_name": ENV,
            "checkpoint_id": "ckpt-older-policy",
            "mode": "policy_only",
            "policy": {
                "base_url": "https://checkpoint.example.com/v1",
                "api_key": "sk-test",
                "model": "gpt-4o-mini",
            },
        },
        format="json",
        **pin_header,
    )
    assert policy_eval_resp.status_code == 202, policy_eval_resp.content
    policy_eval = RlEvaluation.no_workspace_objects.get(
        id=policy_eval_resp.json()["evaluation_id"]
    )
    assert policy_eval.target_key == f"lock:{older_lock.id}"

    # Unknown X-Lock-Id must still refuse 409 lock_mismatch across session endpoints.
    bad_pin = {"HTTP_X_LOCK_ID": str(uuid.uuid4())}
    for resp in (
        trainer.post(
            f"{BASE}/create_session",
            {},
            format="json",
            HTTP_X_DEPLOYMENT=ENV,
            **bad_pin,
            **STREAM,
        ),
        trainer.post(
            f"{BASE}/tasks",
            {"split": "train"},
            format="json",
            HTTP_X_DEPLOYMENT=ENV,
            **bad_pin,
        ),
        trainer.get(f"{BASE}/splits", HTTP_X_DEPLOYMENT=ENV, **bad_pin),
        trainer.get(f"{BASE}/tools", HTTP_X_DEPLOYMENT=ENV, **bad_pin),
        trainer.post(
            f"{BASE}/evaluations",
            {
                "env_name": ENV,
                "checkpoint_id": "ckpt-bad",
                "mode": "policy_only",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": "sk-test",
                    "model": "gpt-4o-mini",
                },
            },
            format="json",
            **bad_pin,
        ),
    ):
        assert resp.status_code == 409, resp.content
        assert resp.json()["error"] == "lock_mismatch"


def test_runs_pinning_refuses_ambiguous_suite_only_release_digest(
    trainer, chat_agent, started, user, monkeypatch
):
    from simulate.models import HarnessEnvironmentVersion
    from simulate.services import rl_sessions
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.rl_sessions import Playable

    monkeypatch.setattr(
        "simulate.services.harness_versioning.assembly.bundle_ready",
        lambda *args: True,
    )

    environment = chat_agent.environment
    older_lock = chat_agent
    older_record = Playable.of(older_lock).release_record
    older_env_digest = older_record["environment"]["digest"]
    suite_digest = older_record["suite"]["digest"]

    # Lock a new environment version with the SAME suite_version_id (same suite_digest).
    old_env_version = older_lock.environment_version
    new_env_version = HarnessEnvironmentVersion.no_workspace_objects.create(
        job=environment,
        organization=environment.organization,
        workspace=environment.workspace,
        version_number=2,
        status="active",
        origin="manual",
        hash="sha256:" + "d" * 64,
        hash_kind=HashKind.TREE_V1,
        archive_object_key=f"{old_env_version.archive_object_key}-v2-suite",
        archive_sha256="d" * 64,
        archive_size=old_env_version.archive_size,
        parent=old_env_version,
    )
    environment.environment_version = new_env_version
    environment.save(update_fields=["environment_version", "updated_at"])
    lock_version(
        environment,
        environment_version_id=new_env_version.id,
        suite_version_id=older_lock.suite_version_id,
        user=user,
    )
    newer_lock = (
        HarnessLockedVersion.no_workspace_objects.filter(environment=environment)
        .order_by("-locked_at")
        .first()
    )
    assert newer_lock is not None and newer_lock.id != older_lock.id
    assert newer_lock.suite_version_id == older_lock.suite_version_id

    # Suite-only release_digest is ambiguous across different environment versions: refuse 409.
    suite_only = _start(trainer, {"release_digest": suite_digest})
    assert suite_only.status_code == 409, suite_only.content
    assert suite_only.json()["error"] == "lock_mismatch"
    assert "lock_id" in suite_only.json()["message"]

    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions.verify_playable_pin(
            Playable.of(newer_lock),
            release_digest=suite_digest,
            check_ambiguous=True,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "lock_mismatch"

    # Full env:suite digest or lock_id disambiguates to the older active lock.
    for body in (
        {"release_digest": f"{older_env_digest}:{suite_digest}"},
        {"lock_id": str(older_lock.id), "release_digest": suite_digest},
    ):
        resp = _start(trainer, body)
        assert resp.status_code == 201, (body, resp.content)
        run = HostedHarnessJob.no_workspace_objects.get(id=resp.json()["run_id"])
        assert run.locked_version_id == older_lock.id


def test_path_b_preserves_non_model_target_provider_secrets_while_stripping_model_aliases(
    trainer, chat_agent, started, monkeypatch, settings
):
    """Regression: harness_credentials stores every customer secret with purpose='target_provider'.
    Path B must strip only exact model aliases, preserving AWS_*, HF_TOKEN, CRM keys, etc."""
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        PlatformSecretResolver,
    )
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda self, job: (b"tar", "sha"),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "sim-agentcc",
        },
    )

    resp = _start(trainer, {"trials": 1})
    assert resp.status_code == 201, resp.content
    run = HostedHarnessJob.no_workspace_objects.get(id=resp.json()["run_id"])
    # Production harness_credentials.store_secret_refs assigns purpose="target_provider" to ALL refs.
    target_provider_refs = {
        alias: {
            "manager": "platform-vault",
            "key": f"k-{alias.lower()}",
            "purpose": "target_provider",
        }
        for alias in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "HF_TOKEN",
            "CRM_API_KEY",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
        )
    }
    run.payload = {
        **(run.payload or {}),
        "agent": {
            **(run.payload.get("agent") or {}),
            "secret_refs": target_provider_refs,
        },
    }
    run.save(update_fields=["payload", "updated_at"])

    monkeypatch.setattr(
        PlatformSecretResolver,
        "resolve",
        lambda self, job: {
            "AWS_ACCESS_KEY_ID": "akia-prod",
            "AWS_SECRET_ACCESS_KEY": "aws-secret-prod",
            "HF_TOKEN": "hf-prod",
            "CRM_API_KEY": "crm-prod",
            "OPENAI_API_KEY": "sk-openai-prod",
            "ANTHROPIC_API_KEY": "sk-ant-prod",
            "GEMINI_API_KEY": "gem-prod",
            "GOOGLE_API_KEY": "goog-prod",
        },
    )

    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    gateway.launch(run, endpoint_base_url="https://platform.example.com")

    secrets = json.loads(client.sandbox.fs.uploads["/run/futureagi/secrets.json"])
    for kept in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "HF_TOKEN",
        "CRM_API_KEY",
    ):
        assert kept in secrets
    for stripped in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        assert stripped not in secrets

    dispatched_refs = json.loads(client.sandbox.fs.uploads["/work/job.json"])["agent"][
        "secret_refs"
    ]
    for kept in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "HF_TOKEN",
        "CRM_API_KEY",
    ):
        assert kept in dispatched_refs
    for stripped in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        assert stripped not in dispatched_refs


def test_fail_fast_does_not_cancel_run_when_other_episodes_routed_to_trainer(
    trainer, chat_agent, started, monkeypatch
):
    from simulate.services.hosted_harness import RL_TRAINER_UNREACHABLE_REASON

    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda run_id: None,
    )
    resp = _start(trainer, {"trials": 2})
    assert resp.status_code == 201, resp.content
    run = HostedHarnessJob.no_workspace_objects.get(id=resp.json()["run_id"])
    attempt = register_attempt(
        run.id, endpoint_base_url="https://platform.example.com"
    ).attempt
    executions = list(run.scenario_executions.order_by("trial_index")[:2])
    assert len(executions) == 2

    # Episode 0 routed successfully to the trainer; episode 1 hit trainer_policy_unreachable.
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run,
        execution=executions[0],
        scenario=executions[0].source_scenario,
        attempt=attempt,
        attempt_number=1,
        digest="sha256:" + "1" * 64,
        status="passed",
        body={"status": "passed", "call": {"policy_calls": 2}, "failure": None},
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run,
        execution=executions[1],
        scenario=executions[1].source_scenario,
        attempt=attempt,
        attempt_number=1,
        digest="sha256:" + "2" * 64,
        status="failed",
        body={
            "status": "failed",
            "call": {"policy_calls": 0, "policy_attempted_calls": 1},
            "failure": {"domain": "trainer", "code": RL_TRAINER_UNREACHABLE_REASON},
        },
    )
    assert rl_runs.fail_fast_if_policy_not_routed(run) is None
    run.refresh_from_db()
    assert run.cancel_requested_at is None

    # When routed_count == 0 and only one episode of a multi-episode run is
    # trainer_policy_unreachable, it does not cancel yet; a second failure cancels.
    HostedHarnessReceipt.no_workspace_objects.filter(execution=executions[0]).delete()
    assert rl_runs.fail_fast_if_policy_not_routed(run) is None
    HostedHarnessReceipt.no_workspace_objects.create(
        job=run,
        execution=executions[0],
        scenario=executions[0].source_scenario,
        attempt=attempt,
        attempt_number=1,
        digest="sha256:" + "3" * 64,
        status="failed",
        body={
            "status": "failed",
            "call": {"policy_calls": 0, "policy_attempted_calls": 1},
            "failure": {"domain": "trainer", "code": RL_TRAINER_UNREACHABLE_REASON},
        },
    )
    cancelled = rl_runs.fail_fast_if_policy_not_routed(run)
    assert cancelled is not None
    assert cancelled.cancel_reason == RL_TRAINER_UNREACHABLE_REASON


def test_episodes_pagination_filters_and_slices_in_sql_with_default_limit(
    trainer, finished, monkeypatch
):
    from simulate.serializers.rl_runs import RlRunEpisodesQuerySerializer

    serializer = RlRunEpisodesQuerySerializer(data={})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["limit"] == 100

    run, _ = finished
    built_calls: list[Any] = []
    orig_episode = rl_runs._episode

    def _counting_episode(r, execution, *, include_tool_calls=False):
        built_calls.append(execution.id)
        return orig_episode(r, execution, include_tool_calls=include_tool_calls)

    monkeypatch.setattr(rl_runs, "_episode", _counting_episode)
    page = rl_runs.episodes(run, finished=True, limit=2, offset=1)
    assert len(page) == 2
    assert len(built_calls) == 2

    page_meta = rl_runs.episodes_page(run, finished=True, limit=2, offset=1)
    assert len(page_meta["episodes"]) == 2
    assert page_meta["total"] == 5
    assert page_meta["has_more"] is True
    assert page_meta["next_offset"] == 3


def test_episodes_endpoint_returns_pagination_metadata_and_pages_past_default_limit(
    trainer, finished
):
    from simulate.models import CallExecution

    run, _ = finished
    first_page = trainer.get(f"{BASE}/runs/{run.id}/episodes?limit=2&offset=0").json()
    assert len(first_page["episodes"]) == 2
    assert first_page["total"] == 6
    assert first_page["has_more"] is True
    assert first_page["next_offset"] == 2

    last_page = trainer.get(f"{BASE}/runs/{run.id}/episodes?limit=2&offset=4").json()
    assert len(last_page["episodes"]) == 2
    assert last_page["total"] == 6
    assert last_page["has_more"] is False
    assert last_page["next_offset"] is None

    first_exec = run.scenario_executions.order_by("trial_index").first()
    assert first_exec is not None
    template_call = CallExecution.objects.get(id=first_exec.call_execution_id)
    for idx in range(7, 111):
        template_call.pk = None
        template_call.id = uuid.uuid4()
        template_call.save()
        first_exec.__class__.no_workspace_objects.create(
            job=run,
            source_scenario=first_exec.source_scenario,
            execution_key=f"{first_exec.source_scenario.scenario_key}-t{idx}",
            trial_index=idx,
            call_execution=template_call,
        )

    default_page = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()
    assert len(default_page["episodes"]) == 100
    assert default_page["total"] == 110
    assert default_page["has_more"] is True
    assert default_page["next_offset"] == 100

    tail_page = trainer.get(
        f"{BASE}/runs/{run.id}/episodes?offset={default_page['next_offset']}"
    ).json()
    assert len(tail_page["episodes"]) == 10
    assert tail_page["total"] == 110
    assert tail_page["has_more"] is False
    assert tail_page["next_offset"] is None

    full_page = trainer.get(f"{BASE}/runs/{run.id}/episodes?limit=500&offset=0").json()
    assert len(full_page["episodes"]) == 110
    assert full_page["total"] == 110
    assert full_page["has_more"] is False
    assert full_page["next_offset"] is None


def test_episodes_pagination_tiebreaks_by_id_across_page_boundary(finished):
    from django.utils import timezone

    from simulate.models import CallExecution, HostedHarnessJob, HostedHarnessScenario

    run, _ = finished
    first_exec = run.scenario_executions.order_by("trial_index", "id").first()
    assert first_exec is not None
    template_call = CallExecution.objects.get(id=first_exec.call_execution_id)
    scenario = first_exec.source_scenario
    exec_cls = first_exec.__class__

    exec_cls.no_workspace_objects.filter(job=run).delete()
    tied_ts = timezone.now()
    # Tie both source_scenario__scenario_key and trial_index across 4 rows and
    # insert in descending id order so omitting "id" from .order_by(...) returns
    # insertion (reverse-id) order and fails across the page boundary.
    reverse_uuids = [
        uuid.UUID(f"00000000-0000-0000-0000-00000000000{n}") for n in (4, 3, 2, 1)
    ]
    created_ids = []
    for idx, exec_id in enumerate(reverse_uuids):
        if idx == 0:
            row_scenario = scenario
        else:
            helper_job = HostedHarnessJob.no_workspace_objects.get(id=run.id)
            helper_job.pk = None
            helper_job.id = uuid.uuid4()
            helper_job.run_id = uuid.uuid4()
            helper_job.idempotency_key = f"{run.idempotency_key}-tied-{idx}"
            helper_job.test_execution = None
            helper_job.verify_of = None
            helper_job.save()
            row_scenario = HostedHarnessScenario.no_workspace_objects.create(
                job=helper_job,
                scenario_key=scenario.scenario_key,
            )
        template_call.pk = None
        template_call.id = uuid.uuid4()
        template_call.save()
        created = exec_cls.no_workspace_objects.create(
            id=exec_id,
            job=run,
            source_scenario=row_scenario,
            execution_key=f"{scenario.scenario_key}-tied-{idx}",
            trial_index=1,
            call_execution=template_call,
        )
        created_ids.append(created.id)
    exec_cls.no_workspace_objects.filter(id__in=created_ids).update(created_at=tied_ts)

    expected_episode_ids = [
        str(cid)
        for cid in exec_cls.no_workspace_objects.filter(job=run)
        .order_by("source_scenario__scenario_key", "trial_index", "id")
        .values_list("call_execution_id", flat=True)
    ]

    page0 = rl_runs.episodes_page(run, limit=2, offset=0)
    page1 = rl_runs.episodes_page(run, limit=2, offset=2)
    ep_ids_0 = [ep["episode_id"] for ep in page0["episodes"]]
    ep_ids_1 = [ep["episode_id"] for ep in page1["episodes"]]
    assert len(ep_ids_0) == 2
    assert len(ep_ids_1) == 2
    assert set(ep_ids_0).isdisjoint(set(ep_ids_1))
    assert ep_ids_0 + ep_ids_1 == expected_episode_ids

    slice0 = [ep["episode_id"] for ep in rl_runs.episodes(run, limit=2, offset=0)]
    slice1 = [ep["episode_id"] for ep in rl_runs.episodes(run, limit=2, offset=2)]
    assert slice0 + slice1 == expected_episode_ids


def test_path_b_closes_model_base_url_egress_hosts(
    trainer, chat_agent, started, monkeypatch, settings
):
    """F2: Path B closes egress for model base URLs matched by _MODEL_BASE_URL_ALIAS
    (GROQ/MISTRAL/OPENROUTER/DEEPSEEK/TOGETHER/MODEL_*) while keeping tool URLs open."""
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    run = HostedHarnessJob.no_workspace_objects.get(id=_start(trainer).json()["run_id"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {
            **(run.payload.get("agent") or {}),
            "secret_refs": {
                alias: {
                    "manager": "platform-vault",
                    "key": f"k-{alias.lower()}",
                    "purpose": "target_provider",
                }
                for alias in (
                    "GOOGLE_GENERATIVE_AI_API_KEY",
                    "GOOGLE_GENERATIVE_AI_BASE_URL",
                    "CRM_API_KEY",
                )
            },
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    monkeypatch.setattr(
        PlatformSecretResolver,
        "resolve",
        lambda self, job: {
            "GROQ_BASE_URL": "https://api.groq.com/openai/v1",
            "MISTRAL_BASE_URL": "https://api.mistral.ai/v1",
            "OPENROUTER_BASE_URL": "https://openrouter.ai/api/v1",
            "DEEPSEEK_BASE_URL": "https://api.deepseek.com/v1",
            "TOGETHER_BASE_URL": "https://api.together.xyz/v1",
            "MODEL_BASE_URL": "https://custom-model.example.test/v1",
            "GOOGLE_GENERATIVE_AI_API_KEY": "google-key",
            "GOOGLE_GENERATIVE_AI_BASE_URL": "https://google-model.example.test/v1beta",
            "CRM_BASE_URL": "https://crm.example.test",
        },
    )
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "sim",
        },
    )

    gateway.launch(run, endpoint_base_url="https://platform.example.com")

    sandbox_allowed = set(client.params.allowed_domains)
    job = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    agent_allowed = set(job["metadata"]["egress_allowed_hosts"])
    for closed_host in (
        "api.groq.com",
        "api.mistral.ai",
        "openrouter.ai",
        "api.deepseek.com",
        "api.together.xyz",
        "custom-model.example.test",
        "google-model.example.test",
        "generativelanguage.googleapis.com",
    ):
        assert closed_host not in sandbox_allowed
        assert closed_host not in agent_allowed
    assert "crm.example.test" in agent_allowed
    secrets = json.loads(client.sandbox.fs.uploads["/run/futureagi/secrets.json"])
    assert "GOOGLE_GENERATIVE_AI_API_KEY" not in secrets
    assert "GOOGLE_GENERATIVE_AI_BASE_URL" not in secrets
    # The refs were seeded, so this fails if the Google ones are not stripped; the
    # ordinary ref staying shows the check is not just an empty dict.
    dispatched_refs = job["agent"]["secret_refs"]
    assert "GOOGLE_GENERATIVE_AI_API_KEY" not in dispatched_refs
    assert "GOOGLE_GENERATIVE_AI_BASE_URL" not in dispatched_refs
    assert "CRM_API_KEY" in dispatched_refs


def test_path_b_simulator_only_hosts_keeps_agent_and_customer_egress(
    trainer, chat_agent, started, monkeypatch, settings
):
    """F3: simulator_only_hosts drops simulator-only provider hosts, but never hosts
    implied by the agent's kept credentials or listed by the customer."""
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "sim-agentcc",
            "SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS_JSON": '{"type":"service_account"}',
        },
    )

    # Without agent GCP credentials or customer listing, simulator hosts are dropped from agent egress.
    run1 = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer).json()["run_id"]
    )
    run1.payload = {
        **run1.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run1.save(update_fields=["payload", "updated_at"])
    monkeypatch.setattr(
        PlatformSecretResolver,
        "resolve",
        lambda self, job: {"CRM_BASE_URL": "https://crm.example.test"},
    )
    client1 = _Daytona()
    gateway1 = object.__new__(HostedHarnessGateway)
    gateway1.client = client1
    gateway1.snapshot = "alk-hosted-v1"
    gateway1.snapshot_digest = "sha256:" + "b" * 64
    gateway1.launch(run1, endpoint_base_url="https://platform.example.com")
    agent_allowed_1 = set(
        json.loads(client1.sandbox.fs.uploads["/work/job.json"])["metadata"][
            "egress_allowed_hosts"
        ]
    )
    assert "oauth2.googleapis.com" not in agent_allowed_1
    assert "gateway.example.test" not in agent_allowed_1

    # With kept GOOGLE_APPLICATION_CREDENTIALS_JSON and customer-listed simulator model host
    # (gateway.example.test) plus a custom tool host (crm.example.test):
    # - oauth2.googleapis.com and crm.example.test stay open to the agent,
    # - Vertex aiplatform hosts and the simulator model gateway stay closed.
    run2 = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer).json()["run_id"]
    )
    run2.payload = {
        **run2.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "security": {
            **(run2.payload.get("security") or {}),
            "allowed_egress_domains": ["gateway.example.test", "crm.example.test"],
        },
    }
    run2.save(update_fields=["payload", "updated_at"])
    monkeypatch.setattr(
        PlatformSecretResolver,
        "resolve",
        lambda self, job: {
            "GOOGLE_APPLICATION_CREDENTIALS_JSON": '{"type":"service_account"}',
            "CRM_BASE_URL": "https://crm.example.test",
        },
    )
    client2 = _Daytona()
    gateway2 = object.__new__(HostedHarnessGateway)
    gateway2.client = client2
    gateway2.snapshot = "alk-hosted-v1"
    gateway2.snapshot_digest = "sha256:" + "b" * 64
    gateway2.launch(run2, endpoint_base_url="https://platform.example.com")
    agent_allowed_2 = set(
        json.loads(client2.sandbox.fs.uploads["/work/job.json"])["metadata"][
            "egress_allowed_hosts"
        ]
    )
    assert "oauth2.googleapis.com" in agent_allowed_2
    assert "crm.example.test" in agent_allowed_2
    assert "aiplatform.googleapis.com" not in agent_allowed_2
    assert "us-east5-aiplatform.googleapis.com" not in agent_allowed_2
    assert "gateway.example.test" not in agent_allowed_2

    # Customer explicitly listing a simulator model host (aiplatform.googleapis.com) must not reopen it.
    run3 = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer).json()["run_id"]
    )
    run3.payload = {
        **run3.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "security": {
            **(run3.payload.get("security") or {}),
            "allowed_egress_domains": ["aiplatform.googleapis.com"],
        },
    }
    run3.save(update_fields=["payload", "updated_at"])
    monkeypatch.setattr(
        PlatformSecretResolver,
        "resolve",
        lambda self, job: {"CRM_BASE_URL": "https://crm.example.test"},
    )
    client3 = _Daytona()
    gateway3 = object.__new__(HostedHarnessGateway)
    gateway3.client = client3
    gateway3.snapshot = "alk-hosted-v1"
    gateway3.snapshot_digest = "sha256:" + "b" * 64
    gateway3.launch(run3, endpoint_base_url="https://platform.example.com")
    agent_allowed_3 = set(
        json.loads(client3.sandbox.fs.uploads["/work/job.json"])["metadata"][
            "egress_allowed_hosts"
        ]
    )
    assert "aiplatform.googleapis.com" not in agent_allowed_3
    assert "gateway.example.test" not in agent_allowed_3


def test_fail_fast_ignores_non_agent_failures_and_single_trainer_failure(
    trainer, chat_agent, started, monkeypatch
):
    """F4: fail_fast ignores simulator/environment/grading/agent-errored receipts
    and requires >1 trainer-domain failure on multi-episode runs."""
    from simulate.services.hosted_harness import register_attempt

    cancelled_ids: list[str] = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: cancelled_ids.append(job_id),
    )
    run_id = _start(
        trainer, {"trials": 4, "task_specs": _train_tasks(chat_agent)[:1]}
    ).json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    attempt = register_attempt(
        run.id, endpoint_base_url="https://platform.example.com"
    ).attempt
    executions = list(run.scenario_executions.order_by("trial_index")[:4])

    for idx, (status_val, call_val, failure_val) in enumerate(
        [
            ("errored", None, {"domain": "simulator", "code": "sim_crash"}),
            ("errored", None, {"domain": "environment", "code": "env_boot_failed"}),
            ("failed", {"policy_calls": 0}, {"domain": "grading", "code": "judge_err"}),
            (
                "errored",
                {"policy_calls": 0},
                {"domain": "agent", "code": "agent_crashed"},
            ),
        ]
    ):
        HostedHarnessReceipt.no_workspace_objects.create(
            job=run,
            execution=executions[idx],
            scenario=executions[idx].source_scenario,
            attempt=attempt,
            attempt_number=1,
            digest=f"sha256:{idx:064x}",
            status=status_val,
            body={"status": status_val, "call": call_val, "failure": failure_val},
        )
    assert rl_runs.fail_fast_if_policy_not_routed(run) is None
    run.refresh_from_db()
    assert run.cancel_reason is None


def test_cancel_run_preserves_existing_cancel_reason_when_already_cancelling(
    trainer, chat_agent, started, monkeypatch
):
    """F5: cancel_run returns early when cancel_requested_at is already set so an
    existing cancel_reason (e.g. policy_not_routed) is not overwritten."""
    from django.utils import timezone

    cancelled_ids: list[str] = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: cancelled_ids.append(job_id),
    )
    run = HostedHarnessJob.no_workspace_objects.get(id=_start(trainer).json()["run_id"])
    run.payload = {
        **run.payload,
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
    }
    run.save(update_fields=["payload", "updated_at"])
    run.cancel_requested_at = timezone.now()
    run.cancel_reason = "policy_not_routed"
    run.state = HostedHarnessJob.State.CLEANING_UP
    run.current_stage = HostedHarnessJob.State.CLEANING_UP
    run.save(
        update_fields=[
            "cancel_requested_at",
            "cancel_reason",
            "state",
            "current_stage",
            "updated_at",
        ]
    )

    resp = trainer.post(f"{BASE}/runs/{run.id}/cancel")
    assert resp.status_code == 200
    run.refresh_from_db()
    assert run.cancel_reason == "policy_not_routed"
    assert resp.json()["cancel_reason"] == "policy_not_routed"
    assert cancelled_ids == [str(run.id)]


def test_runs_of_filters_env_name_and_slices_in_sql(
    trainer, chat_agent, started, monkeypatch
):
    """F6: runs_of filters env_name and slices limit in SQL before serializing."""
    run1 = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer).json()["run_id"]
    )
    run2 = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer).json()["run_id"]
    )
    run3 = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer).json()["run_id"]
    )
    env = run1.locked_version.environment
    target_name = rl_runs.environment_name(env)

    # Create a second environment with a different name so env_name filter is exercised.
    other_env = HostedHarnessJob.no_workspace_objects.get(id=env.id)
    other_env.pk = None
    other_env.id = uuid.uuid4()
    other_env.run_id = uuid.uuid4()
    other_env.idempotency_key = f"{env.idempotency_key}-other"
    other_env.name = "other-env-name"
    other_env.test_execution = None
    other_env.verify_of = None
    other_env.save()
    other_env_ver = run3.locked_version.environment_version
    other_env_ver.pk = None
    other_env_ver.id = uuid.uuid4()
    other_env_ver.job = other_env
    other_env_ver.hash = f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}"
    other_env_ver.save()
    other_lock = run3.locked_version
    other_lock.pk = None
    other_lock.id = uuid.uuid4()
    other_lock.environment = other_env
    other_lock.environment_version = other_env_ver
    other_lock.save()
    run3.locked_version = other_lock
    run3.save(update_fields=["locked_version", "updated_at"])

    seen_ids: list[str] = []
    orig_run_view = rl_runs.run_view

    def _counting_run_view(r):
        seen_ids.append(str(r.id))
        return orig_run_view(r)

    monkeypatch.setattr(rl_runs, "run_view", _counting_run_view)
    resp = trainer.get(f"{BASE}/runs?env_name={target_name}")
    assert resp.status_code == 200
    assert {r["run_id"] for r in resp.json()["runs"]} >= {str(run1.id), str(run2.id)}
    assert str(run3.id) not in seen_ids

    seen_ids.clear()
    # Direct runs_of call with limit=1 must serialize only 1 row.
    monkeypatch.setattr(rl_runs.rl_sessions, "rl_scope", lambda _req, qs, _field: qs)
    limited = rl_runs.runs_of(object(), env_name=target_name, limit=1)
    assert len(limited) == 1
    assert len(seen_ids) == 1


def test_episodes_page_transcript_uses_prefetch_without_n_plus_one(
    trainer, chat_agent, started, monkeypatch
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.models import CallExecution, CallTranscript, ChatMessageModel
    from simulate.services.hosted_harness import register_attempt

    run = HostedHarnessJob.no_workspace_objects.get(id=_start(trainer).json()["run_id"])
    attempt = register_attempt(
        run.id, endpoint_base_url="https://platform.example.com"
    ).attempt
    execs = list(
        run.scenario_executions.select_related("call_execution").order_by("id")
    )
    assert len(execs) >= 2
    for idx, ex in enumerate(execs):
        call = ex.call_execution
        if call is None:
            call = CallExecution.objects.create(
                organization=run.organization,
                workspace=run.workspace,
            )
            ex.call_execution = call
            ex.save(update_fields=["call_execution", "updated_at"])
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role="user",
            content=f"hello {idx}",
            start_time_ms=100,
        )
        ChatMessageModel.objects.create(
            organization=run.organization,
            workspace=run.workspace,
            call_execution=call,
            role="assistant",
            content=[{"role": "assistant", "content": f"reply {idx}"}],
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=run,
            execution=ex,
            scenario=ex.source_scenario,
            attempt=attempt,
            attempt_number=1,
            digest=f"sha256:{idx:064x}",
            status="passed",
            body={"status": "passed", "call": {"policy_calls": 1}},
        )

    # Warm up run-level FK caches so q_one and q_many measure only episode queries.
    rl_runs.episodes_page(run, limit=1, offset=0)
    with CaptureQueriesContext(connection) as q_one:
        page_one = rl_runs.episodes_page(run, limit=1, offset=0)
    with CaptureQueriesContext(connection) as q_many:
        page_many = rl_runs.episodes_page(run, limit=len(execs), offset=0)

    assert len(page_one["episodes"]) == 1
    assert len(page_many["episodes"]) == len(execs)
    assert all(ep["transcript"] for ep in page_many["episodes"])
    assert len(q_many) == len(q_one)
