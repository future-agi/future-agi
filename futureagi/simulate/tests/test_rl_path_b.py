"""RL path B through the front door: a trainer starts a train-split run whose agent calls its model,
then reads each episode's reward. The agent, simulator and judge run in a (faked) sandbox."""

import json
import uuid

import pytest

from simulate.models import (
    CallTranscript,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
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
    assert rl_runs.policy_launch(run) == (POLICY["base_url"], KEY)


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
    for policy in ({"base_url": POLICY["base_url"]}, {**POLICY, "model": "x"}):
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

    assert grading["reward_definition"] == "futureagi.reward.v1"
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
        ("futureagi.reward.v2", rl_runs.REWARD_DEFINITION, None),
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
    assert rl_runs.policy_launch(run) == (POLICY["base_url"], KEY)


def test_an_ended_runs_calls_cannot_be_rerun(trainer, chat_agent, started, settings):
    from simulate.services.hosted_harness import HostedHarnessError, rerun_calls_in_run

    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    run = HostedHarnessJob.no_workspace_objects.get(id=_start(trainer).json()["run_id"])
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
    assert rl_runs.policy_launch(live) == (POLICY["base_url"], KEY)


@pytest.mark.parametrize(
    "body,code",
    [
        ({"trials": "many"}, "trials_invalid"),
        ({"task_specs": "one-task"}, "task_specs_invalid"),
        ({"policy": {**POLICY, "api_key": "  "}}, "policy_invalid"),
    ],
)
def test_a_malformed_run_request_is_refused_with_its_fields_code(
    trainer, chat_agent, started, body, code
):
    response = _start(trainer, body)

    assert (response.status_code, response.json()["error"]) == (400, code)
    assert not _stored_keys().exists()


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
    assert job["metadata"]["policy_endpoint"] == {"base_url": POLICY["base_url"]}
    assert job["agent"]["secret_refs"][rl_runs.POLICY_SECRET_ALIAS] == {
        "manager": "platform-config",
        "key": rl_runs.POLICY_SECRET_ALIAS,
        "purpose": "policy_endpoint",
    }
    assert "trainer.example.com" in client.params.allowed_domains
    assert "trainer.example.com" in job["metadata"]["egress_allowed_hosts"]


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
