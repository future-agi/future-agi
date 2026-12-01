"""RL path B through the front door: a trainer starts a train-split run whose agent calls its model,
then reads each episode's reward. The agent, simulator and judge run in a (faked) sandbox."""

import json

import pytest

from simulate.models import (
    CallTranscript,
    HarnessLockedVersionMember,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessSecret,
)
from simulate.serializers.hosted_harness import HarnessCallSerializer
from simulate.services import rl_runs
from simulate.services.hosted_harness import (
    create_selected_harness_run,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.test_rl_front_door import (  # noqa: F401 - fixtures
    BASE,
    ENV,
    _tenant,
    lock,
    storage,
    trainer,
    versioning_on,
)

pytestmark = pytest.mark.django_db

KEY = "sk-trainer-SENTINEL-4be1"
POLICY = {"base_url": "https://trainer.example.com/v1", "api_key": KEY}


@pytest.fixture
def chat_agent(lock):  # noqa: F811
    """The locked environment's agent: chat, its code run in our sandbox."""
    environment = lock.environment
    payload = dict(environment.payload)
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    environment.payload = payload
    environment.stage_outputs = [
        *(environment.stage_outputs or []),
        {"kind": "contract", "data": {"modality": "text"}},
    ]
    environment.save(update_fields=["payload", "stage_outputs", "updated_at"])
    return lock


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


def _tasks(lock, split):  # noqa: F811
    return sorted(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=lock, split=split
        ).values_list("scenario__scenario_key", flat=True)
    )


def _train_tasks(lock):  # noqa: F811
    return _tasks(lock, "train")


# --- POST /rl/runs ---------------------------------------------------------------------------


def test_a_run_is_the_locked_train_split_with_the_trainers_endpoint(
    trainer,
    chat_agent,
    started,  # noqa: F811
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


def test_the_key_is_stored_encrypted_and_never_echoed_or_kept_in_the_run(
    trainer,
    chat_agent,
    started,  # noqa: F811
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
    started,  # noqa: F811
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
    split,  # noqa: F811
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
    started,  # noqa: F811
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
    ],
)
def test_an_agent_whose_model_the_relay_cannot_front_is_refused_up_front(
    trainer,
    lock,
    started,
    agent,
    source,
    modality,
    code,  # noqa: F811
):
    environment = lock.environment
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
    assert started == []


@pytest.mark.parametrize(
    "base_url,code",
    [
        ("http://trainer.example.com/v1", "policy_invalid"),
        ("trainer.example.com/v1", "policy_invalid"),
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
    code,  # noqa: F811
):
    response = _start(trainer, {"policy": {**POLICY, "base_url": base_url}})

    assert response.status_code == 400
    assert response.json()["error"] == code
    assert not HostedHarnessSecret.no_workspace_objects.exists()
    assert started == []


def test_a_policy_without_a_key_or_with_extra_fields_is_refused(
    trainer,
    chat_agent,
    started,  # noqa: F811
):
    for policy in ({"base_url": POLICY["base_url"]}, {**POLICY, "model": "x"}):
        response = _start(trainer, {"policy": policy})
        assert (response.status_code, response.json()["error"]) == (
            400,
            "policy_invalid",
        )


# --- GET /rl/runs/<id>/episodes --------------------------------------------------------------


def _receipt(run, attempt, execution, status, *, policy_calls=None, failure=None):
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
        # The receipt's call as the ingestion route reads it: the count is a field it keeps.
        serializer = HarnessCallSerializer(data=call)
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data.get("policy_calls") == policy_calls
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
            **({"reason": "not run"} if status == "skipped" else {}),
        },
    )


@pytest.fixture
def finished(trainer, chat_agent, started):  # noqa: F811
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
    finished,  # noqa: F811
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


def test_each_grading_names_its_reward_definition_and_provenance(
    trainer,
    finished,
    chat_agent,  # noqa: F811
):
    run, executions = finished

    grading = trainer.get(f"{BASE}/runs/{run.id}/episodes").json()["episodes"][0][
        "grading"
    ]

    assert grading["reward_definition"] == "futureagi.reward.v1"
    assert grading["status"] == "passed"
    assert grading["provenance"] == {
        "environment": {"name": ENV, "digest": chat_agent.environment_release.digest},
        "suite": {
            "name": chat_agent.suite_release.name,
            "digest": chat_agent.suite_release.digest,
        },
        "task": executions[0].source_scenario.scenario_key,
        "split": "train",
    }


def test_another_organizations_run_and_a_run_that_is_not_path_b_are_404(
    trainer,
    finished,
    chat_agent,  # noqa: F811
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


def test_rewards_are_alks():
    """Pinned to agent-learning-kit ``fi/alk/harness/terminal_verdict.py``: a change on either
    side changes both and this test."""
    assert rl_runs.REWARD_DEFINITION == "futureagi.reward.v1"
    assert [
        rl_runs.reward(status, 1) for status in ("passed", "failed", "errored")
    ] == [
        (1.0, None),
        (0.0, None),
        (None, None),
    ]


# --- what the sandbox gets -------------------------------------------------------------------


def test_the_launch_sends_the_key_only_in_secrets_json_and_opens_the_trainer_host(
    trainer,
    chat_agent,
    started,
    settings,
    monkeypatch,  # noqa: F811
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
