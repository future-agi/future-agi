"""Blind test evaluation, hosted_agent: a trainer scores a Path B checkpoint on its environment's whole test
split. One hosted test run plays it; each trial is scored with the train reward rule, and the
trainer reads back counts only."""

import json
import uuid

import pytest

from simulate.models import (
    HarnessLockedVersionMember,
    HostedHarnessJob,
    HostedHarnessSecret,
    RlEvaluation,
    RlEvaluationTrial,
)
from simulate.services import rl_built, rl_evaluations, rl_runs
from simulate.services.hosted_harness import HostedHarnessError, register_attempt
from simulate.tests.test_rl_front_door import BASE, ENV
from simulate.tests.test_rl_path_b import _receipt
from simulate.tests.test_rl_path_b import chat_agent as _chat_agent_fixture
from simulate.tests.test_rl_path_b import started as _started_fixture

pytestmark = pytest.mark.django_db

chat_agent = _chat_agent_fixture
started = _started_fixture

KEY = "sk-checkpoint-SENTINEL-77aa"
POLICY = {"base_url": "https://checkpoint.example.com/v1", "api_key": KEY}


@pytest.fixture(autouse=True)
def evaluations_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True


def _test_tasks(lock):
    return sorted(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=lock, split="test"
        ).values_list("scenario__scenario_key", flat=True)
    )


def _start(client, body=None, **headers):
    return client.post(
        f"{BASE}/evaluations",
        json.dumps(
            {
                "env_name": ENV,
                "checkpoint_id": "ckpt-1",
                "mode": "hosted_agent",
                "policy": POLICY,
                **(body or {}),
            }
        ),
        content_type="application/json",
        **headers,
    )


def _run_of(response):
    evaluation = RlEvaluation.no_workspace_objects.get(
        id=response.json()["evaluation_id"]
    )
    return evaluation, evaluation.run


# --- start -----------------------------------------------------------------------------------


def test_an_evaluation_is_one_test_run_of_the_whole_split(trainer, chat_agent, started):
    response = _start(trainer, {"trials": 2})

    assert response.status_code == 202, response.content
    evaluation, run = _run_of(response)
    assert (run.split, run.locked_version_id) == ("test", chat_agent.id)
    metadata = run.payload["metadata"]
    assert sorted(metadata["selected_scenario_keys"]) == _test_tasks(chat_agent)
    assert metadata["rl_test_eval"] == str(evaluation.id)
    assert metadata["policy_endpoint"]["base_url"] == POLICY["base_url"]
    assert evaluation.state == RlEvaluation.State.RUNNING
    assert evaluation.total == 2 * len(_test_tasks(chat_agent))
    assert started == [str(run.id)]
    # The key is a stored secret, never in the run or the answer.
    assert KEY not in json.dumps(run.payload)
    assert KEY not in response.content.decode()
    assert (
        HostedHarnessSecret.no_workspace_objects.get(
            name=evaluation.policy_secret
        ).get_value()
        == KEY
    )


def test_no_task_appears_in_the_answer(trainer, chat_agent, started):
    """Response exposes only aggregate counts while running and opaque task_id rows once terminal."""
    response = _start(trainer)

    text = response.content.decode()
    for task in _test_tasks(chat_agent):
        assert task not in text
    body = response.json()
    assert body["per_task"] == []
    assert set(body) == {
        "evaluation_id",
        "env_name",
        "checkpoint_id",
        "mode",
        "split",
        "state",
        "stop_reason",
        "trials_per_task",
        "test_tasks",
        "total",
        "graded",
        "passed",
        "failed",
        "ungraded",
        "running",
        "waiting",
        "ungraded_by",
        "per_task",
        "pass_rate",
        "pass_rate_wilson_95",
        "mean_reward",
        "harnesses",
        "per_harness",
        "coverage_too_low",
        "limited_validation",
        "test_exposures",
        "reward_definition",
        "provenance",
        "created_at",
        "ended_at",
    }


@pytest.mark.parametrize(
    "body, status, code",
    [
        ({"task_specs": ["x"]}, 400, "evaluation_tasks_fixed"),
        ({"split": "train"}, 400, "evaluation_tasks_fixed"),
        ({"trials": 4}, 400, "trials_invalid"),
        ({"policy": {**POLICY, "extra": 1}}, 400, "policy_invalid"),
        ({"policy": {**POLICY, "model": "m"}}, 400, "policy_model_not_used"),
        ({"agent_prompt": "hi"}, 400, "agent_prompt_not_used"),
        (
            {"policy": {**POLICY, "base_url": "http://checkpoint.example.com"}},
            400,
            "policy_invalid",
        ),
        ({"env_name": "nope"}, 404, "environment_not_found"),
    ],
)
def test_refusals_create_nothing(trainer, chat_agent, started, body, status, code):
    response = _start(trainer, body)

    assert response.status_code == status, response.content
    assert response.json()["error"] == code
    assert not RlEvaluation.no_workspace_objects.exists()
    assert not HostedHarnessSecret.no_workspace_objects.exists()
    assert started == []


def test_hosted_agent_is_refused_until_switched_on(
    trainer, chat_agent, started, settings
):
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = False

    response = _start(trainer)

    assert (response.status_code, response.json()["error"]) == (
        422,
        "evaluation_mode_unavailable",
    )


def test_an_empty_test_split_is_refused(trainer, chat_agent, started):
    HarnessLockedVersionMember.no_workspace_objects.filter(
        locked_version=chat_agent, split="test"
    ).update(split="train")

    response = _start(trainer)

    assert (response.status_code, response.json()["error"]) == (
        409,
        "evaluation_no_test_tasks",
    )


def test_a_repeat_returns_the_same_evaluation_until_it_failed(
    trainer, chat_agent, started
):
    first = _start(trainer)
    again = _start(trainer)

    assert again.status_code == 200
    assert again.json()["evaluation_id"] == first.json()["evaluation_id"]
    RlEvaluation.no_workspace_objects.update(state=RlEvaluation.State.FAILED)
    retried = _start(trainer)
    assert retried.status_code == 202
    assert retried.json()["evaluation_id"] != first.json()["evaluation_id"]


def test_an_idempotency_key_is_bound_to_its_body(trainer, chat_agent, started):
    first = _start(trainer, HTTP_IDEMPOTENCY_KEY="k1")
    same = _start(trainer, HTTP_IDEMPOTENCY_KEY="k1")
    other = _start(trainer, {"trials": 2}, HTTP_IDEMPOTENCY_KEY="k1")

    assert same.json()["evaluation_id"] == first.json()["evaluation_id"]
    assert (other.status_code, other.json()["error"]) == (409, "idempotency_key_reused")
    assert RlEvaluation.no_workspace_objects.count() == 1


def test_the_daily_cap_names_when_to_retry(trainer, chat_agent, started, settings):
    settings.RL_TEST_EVALUATIONS_PER_DAY = 1
    _start(trainer)

    response = _start(trainer, {"checkpoint_id": "ckpt-2"})

    assert (response.status_code, response.json()["error"]) == (
        429,
        "evaluation_daily_cap",
    )
    assert int(response["Retry-After"]) > 0


def test_the_target_cap_has_no_retry_after(trainer, chat_agent, started, settings):
    settings.RL_TEST_EVALUATIONS_PER_TARGET = 1
    _start(trainer)

    response = _start(trainer, {"checkpoint_id": "ckpt-2"})

    assert (response.status_code, response.json()["error"]) == (
        429,
        "evaluation_target_cap",
    )
    assert not response.has_header("Retry-After")


def test_a_failed_launch_frees_its_place_and_deletes_the_key(
    trainer, chat_agent, started, monkeypatch, settings
):
    settings.RL_TEST_EVALUATIONS_PER_DAY = 1

    def refuse(*args, **kwargs):
        raise HostedHarnessError("split_empty", "nothing to play", status_code=422)

    from simulate.services import hosted_harness

    original = hosted_harness.create_selected_harness_run
    monkeypatch.setattr(hosted_harness, "create_selected_harness_run", refuse)
    response = _start(trainer)

    assert (response.status_code, response.json()["error"]) == (422, "split_empty")
    evaluation = RlEvaluation.no_workspace_objects.get()
    assert (evaluation.state, evaluation.stop_reason) == ("failed", "launch_failed")
    assert evaluation.started_at is None
    assert not HostedHarnessSecret.no_workspace_objects.exists()
    monkeypatch.setattr(hosted_harness, "create_selected_harness_run", original)
    assert _start(trainer).status_code == 202


# --- scoring ---------------------------------------------------------------------------------


def _finish(run, state="completed"):
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(state=state)
    run.refresh_from_db()


def test_each_trial_is_scored_with_the_train_reward_rule(trainer, chat_agent, started):
    evaluation, run = _run_of(_start(trainer, {"trials": 3}))
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    executions = list(run.scenario_executions.order_by("trial_index"))
    _receipt(run, attempt, executions[0], "passed", policy_calls=2)
    _receipt(run, attempt, executions[1], "failed", policy_calls=1)
    _receipt(run, attempt, executions[2], "passed", policy_calls=0)
    if len(executions) > 3:
        _receipt(
            run,
            attempt,
            executions[3],
            "passed",
            policy_calls=1,
            reward_definition="other.reward.v9",
        )
    _finish(run)

    rl_evaluations.advance_one(evaluation.id)

    body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert (body["state"], body["graded"], body["passed"], body["failed"]) == (
        "completed",
        2,
        1,
        1,
    )
    assert body["ungraded_by"]["policy_not_called"] == 1
    if len(executions) > 3:
        assert body["ungraded_by"]["reward_definition_mismatch"] == 1
    assert body["ungraded"] == body["total"] - 2
    # The checkpoint's key is gone once the evaluation ends.
    assert not HostedHarnessSecret.no_workspace_objects.exists()


def test_a_task_the_run_could_not_play_counts_as_unservable(
    trainer, chat_agent, started
):
    evaluation, run = _run_of(_start(trainer))
    dropped = run.scenario_executions.order_by("source_scenario__scenario_key").first()
    dropped.delete()
    _finish(run)

    rl_evaluations.advance_one(evaluation.id)

    body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert body["ungraded_by"]["task_unservable"] == 1
    assert body["total"] == len(_test_tasks(chat_agent))


def test_a_canceled_run_cancels_the_evaluation_with_its_reason(
    trainer, chat_agent, started
):
    evaluation, run = _run_of(_start(trainer))
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state="canceled", cancel_reason="rl_key_revoked"
    )

    rl_evaluations.advance_one(evaluation.id)

    body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert (body["state"], body["stop_reason"]) == ("canceled", "key_revoked")
    assert body["pass_rate"] is None
    assert body["ungraded_by"]["canceled"] == body["total"]


def test_revoking_the_starting_key_stops_the_test_run(trainer, chat_agent, started):
    evaluation, run = _run_of(_start(trainer))
    evaluation.api_key.enabled = False
    evaluation.api_key.save(update_fields=["enabled"])

    stopped = rl_runs.stop_runs()

    assert stopped["rl_key_revoked"] == 1
    run.refresh_from_db()
    assert run.cancel_reason == "rl_key_revoked"


def test_the_test_run_has_no_episodes_route(trainer, chat_agent, started):
    _, run = _run_of(_start(trainer))

    response = trainer.get(f"{BASE}/runs/{run.id}/episodes")

    assert response.status_code == 404


def test_another_organizations_evaluation_is_not_found(trainer, chat_agent, started):
    from simulate.tests.test_rl_front_door import _tenant

    evaluation, _ = _run_of(_start(trainer))

    response = _tenant().get(f"{BASE}/evaluations/{evaluation.id}")

    assert (response.status_code, response.json()["error"]) == (
        404,
        "evaluation_not_found",
    )


@pytest.mark.parametrize(
    "headers, status, code",
    [
        ({}, 401, "not_authenticated"),
        (
            {"HTTP_X_API_KEY": "nope", "HTTP_X_SECRET_KEY": "nope"},
            401,
            "authentication_failed",
        ),
    ],
)
def test_a_missing_or_wrong_key_gets_the_same_error_body_as_every_refusal(
    db, headers, status, code
):
    from django.test import Client

    response = Client().post(
        f"{BASE}/evaluations",
        json.dumps({}),
        content_type="application/json",
        **headers,
    )

    assert response.status_code == status
    body = response.json()
    assert body["error"] == code
    assert set(body) == {"error", "message", "retryable"}
    assert body["retryable"] is False


def test_running_hosted_evaluation_hides_passed_failed_and_unplayed_ungraded(
    trainer, chat_agent, started
):
    evaluation, run = _run_of(_start(trainer))
    running_body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert running_body["state"] == "running"
    assert running_body["passed"] is None
    assert running_body["failed"] is None
    assert running_body["ungraded"] == 0

    run.scenario_executions.all().delete()
    run.state = "failed"
    run.save(update_fields=["state"])
    rl_evaluations.advance_one(evaluation.id)
    failed_body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert failed_body["state"] == "failed"
    assert failed_body["ungraded_by"]["task_unservable"] == failed_body["total"]


def test_idempotency_key_with_different_x_deployment_returns_409(
    trainer, chat_agent, started
):
    from simulate.models import HarnessLockedVersion

    lock_orig = chat_agent
    env2 = HostedHarnessJob.objects.get(pk=lock_orig.environment_id)
    env2.pk = None
    env2.run_id = uuid.uuid4()
    env2.idempotency_key = f"rel-{uuid.uuid4()}"
    env2.name = "other-env"
    env2.payload = {
        **(lock_orig.environment.payload or {}),
        "environment": {"name": "other-env"},
    }
    env2.save()
    env_ver2 = type(lock_orig.environment_version).no_workspace_objects.get(
        pk=lock_orig.environment_version_id
    )
    env_ver2.pk = None
    env_ver2.job = env2
    env_ver2.version_number = 2
    env_ver2.hash = f"sha256:other-{uuid.uuid4()}"
    env_ver2.save()
    lock2 = HarnessLockedVersion.no_workspace_objects.get(pk=lock_orig.pk)
    lock2.pk = None
    lock2.environment = env2
    lock2.environment_version = env_ver2
    lock2.label = "2026.12.2"
    lock2.save()
    for member in HarnessLockedVersionMember.no_workspace_objects.filter(
        locked_version=lock_orig
    ):
        HarnessLockedVersionMember.no_workspace_objects.create(
            locked_version=lock2,
            scenario=member.scenario,
            split=member.split,
        )

    first = trainer.post(
        f"{BASE}/evaluations",
        json.dumps(
            {
                "checkpoint_id": "ckpt-xdep",
                "mode": "hosted_agent",
                "policy": POLICY,
            }
        ),
        content_type="application/json",
        HTTP_IDEMPOTENCY_KEY="idem-xdep-1",
        HTTP_X_DEPLOYMENT=ENV,
    )
    assert first.status_code == 202

    second = trainer.post(
        f"{BASE}/evaluations",
        json.dumps(
            {
                "checkpoint_id": "ckpt-xdep",
                "mode": "hosted_agent",
                "policy": POLICY,
            }
        ),
        content_type="application/json",
        HTTP_IDEMPOTENCY_KEY="idem-xdep-1",
        HTTP_X_DEPLOYMENT="other-env",
    )
    assert (second.status_code, second.json()["error"]) == (
        409,
        "idempotency_key_reused",
    )


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://user:pass@checkpoint.example.com/v1",
        "https://checkpoint.example.com/v1?token=secret",
        "https://checkpoint.example.com/" + "a" * 2050,
    ],
)
def test_policy_url_rejects_userinfo_query_and_excess_length(
    trainer, chat_agent, bad_url
):
    response = _start(
        trainer,
        {"policy": {"base_url": bad_url, "api_key": KEY}},
    )
    assert response.status_code == 400


@pytest.mark.parametrize("graded_count", [0, 1])
def test_hosted_platform_failed_receipts_finalize_failed_refund_cap_and_allow_retry(
    trainer, chat_agent, started, graded_count
):
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS
    from simulate.services.rl_evaluations import _counted

    res = _start(trainer, {"checkpoint_id": f"ckpt-hosted-pf-{graded_count}"})
    assert res.status_code == 202
    evaluation, run = _run_of(res)

    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt
    executions = list(run.scenario_executions.order_by("source_scenario__scenario_key"))
    assert len(executions) >= 2
    platform_domain = next(iter(PLATFORM_FAILURE_DOMAINS))
    for idx, execution in enumerate(executions):
        if idx < graded_count:
            _receipt(
                run,
                attempt,
                execution,
                "passed",
                policy_calls=2,
            )
        else:
            _receipt(
                run,
                attempt,
                execution,
                "failed",
                policy_calls=0,
                failure={"domain": platform_domain, "message": "sandbox died"},
            )
    _finish(run)

    rl_evaluations.advance_one(evaluation.id)
    evaluation.refresh_from_db()

    assert evaluation.state == RlEvaluation.State.FAILED
    assert evaluation.stop_reason == "sandbox_failed"
    assert evaluation.graded == graded_count
    assert evaluation.ungraded_by == {"sandbox_failed": len(executions) - graded_count}
    assert _counted(RlEvaluation.no_workspace_objects.all()).count() == 0

    retry = _start(trainer, {"checkpoint_id": f"ckpt-hosted-pf-{graded_count}"})
    assert retry.status_code == 202
    assert retry.json()["evaluation_id"] != str(evaluation.id)


def test_forget_ended_policy_keys_sweeps_terminal_evaluations(
    trainer, chat_agent, started
):
    res = _start(trainer, {"checkpoint_id": "ckpt-sweep"})
    assert res.status_code == 202
    evaluation, _ = _run_of(res)
    secret_name = evaluation.policy_secret
    assert HostedHarnessSecret.no_workspace_objects.filter(name=secret_name).exists()

    RlEvaluation.no_workspace_objects.filter(id=evaluation.id).update(
        state=RlEvaluation.State.COMPLETED
    )
    deleted = rl_runs.forget_ended_policy_keys()

    assert deleted == 1
    assert not HostedHarnessSecret.no_workspace_objects.filter(
        name=secret_name
    ).exists()
    evaluation.refresh_from_db()
    assert evaluation.policy_secret == ""


def test_hosted_evaluation_returns_per_task_counts_for_held_out_tasks_only(
    trainer, chat_agent, started
):
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

    evaluation, run = _run_of(_start(trainer, {"trials": 3}))
    attempt = register_attempt(run.id, endpoint_base_url="https://p.example").attempt

    by_task: dict[str, list] = {}
    for execution in run.scenario_executions.select_related("source_scenario").order_by(
        "source_scenario__scenario_key", "trial_index"
    ):
        by_task.setdefault(execution.source_scenario.scenario_key, []).append(execution)

    task_keys = sorted(by_task)
    assert len(task_keys) >= 3
    train_keys = set(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=chat_agent, split="train"
        ).values_list("scenario__scenario_key", flat=True)
    )
    assert set(task_keys).isdisjoint(train_keys)

    platform_domain = next(iter(PLATFORM_FAILURE_DOMAINS))
    # Task 0: 2 passed, 1 failed
    _receipt(run, attempt, by_task[task_keys[0]][0], "passed", policy_calls=2)
    _receipt(run, attempt, by_task[task_keys[0]][1], "passed", policy_calls=2)
    _receipt(run, attempt, by_task[task_keys[0]][2], "failed", policy_calls=2)
    # Task 1: 1 passed, 1 failed, 1 ungraded (policy_not_called)
    _receipt(run, attempt, by_task[task_keys[1]][0], "passed", policy_calls=2)
    _receipt(run, attempt, by_task[task_keys[1]][1], "failed", policy_calls=2)
    _receipt(run, attempt, by_task[task_keys[1]][2], "passed", policy_calls=0)
    # Task 2: 1 passed, 1 platform failure (excluded while live, ungraded once finished), 1 ungraded (reward_definition_mismatch)
    _receipt(run, attempt, by_task[task_keys[2]][0], "passed", policy_calls=2)
    _receipt(
        run,
        attempt,
        by_task[task_keys[2]][1],
        "failed",
        policy_calls=0,
        failure={"domain": platform_domain, "message": "sandbox died"},
    )
    _receipt(
        run,
        attempt,
        by_task[task_keys[2]][2],
        "passed",
        policy_calls=2,
        reward_definition="wrong.v0",
    )

    # While running: top-level passed/failed stay None and per_task stays empty (no live leak).
    live_body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert live_body["passed"] is None
    assert live_body["failed"] is None
    assert live_body["graded"] == 6
    assert live_body["ungraded"] == 2
    assert live_body["per_task"] == []

    # Drop one task's executions to verify unplayed tasks (task_unservable) still appear in per_task.
    unplayed_key = task_keys[-1]
    run.scenario_executions.filter(source_scenario__scenario_key=unplayed_key).delete()

    _finish(run)
    rl_evaluations.advance_one(evaluation.id)
    final_body = trainer.get(f"{BASE}/evaluations/{evaluation.id}").json()
    assert final_body["state"] == RlEvaluation.State.COMPLETED
    assert final_body["graded"] == 6
    assert final_body["passed"] == 4
    assert final_body["failed"] == 2
    assert final_body["ungraded"] == final_body["total"] - 6
    assert final_body["ungraded_by"]["task_unservable"] == 3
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
        "failed": 0,
        "ungraded": 2,
    }
    assert by_id[id_of(unplayed_key)] == {
        "task_id": id_of(unplayed_key),
        "trials": 3,
        "passed": 0,
        "failed": 0,
        "ungraded": 3,
    }

    # A second evaluation on the same lock emits the exact same opaque task_id set for pairing.
    eval2, run2 = _run_of(
        _start(trainer, {"checkpoint_id": "ckpt-pair-2", "trials": 3})
    )
    _finish(run2)
    rl_evaluations.advance_one(eval2.id)
    body2 = trainer.get(f"{BASE}/evaluations/{eval2.id}").json()
    assert [row["task_id"] for row in body2["per_task"]] == [
        row["task_id"] for row in final_body["per_task"]
    ]


def test_path_a_unserved_cache_does_not_block_hosted_agent_evaluation(
    trainer, chat_agent, started, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    monkeypatch.setattr(rl_built, "refusal", lambda lock: None)
    test_tasks = _test_tasks(chat_agent)
    assert test_tasks
    all_tasks = list(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=chat_agent
        ).values_list("scenario__scenario_key", flat=True)
    )
    rl_built.remember_unserved(
        chat_agent, dict.fromkeys(all_tasks, "tools run in-process")
    )

    hosted_res = _start(trainer, {"checkpoint_id": "ckpt-hosted-unserved"})
    assert hosted_res.status_code == 202, hosted_res.content
    hosted_eval, hosted_run = _run_of(hosted_res)
    assert hosted_eval.state == RlEvaluation.State.RUNNING
    assert (
        sorted(hosted_run.payload["metadata"]["selected_scenario_keys"]) == test_tasks
    )

    policy_res = _start(
        trainer,
        {
            "checkpoint_id": "ckpt-policy-unserved",
            "mode": "policy_only",
            "policy": {**POLICY, "model": "my-policy"},
        },
    )
    assert policy_res.status_code == 202, policy_res.content
    trials = list(
        RlEvaluationTrial.no_workspace_objects.filter(
            evaluation_id=policy_res.json()["evaluation_id"]
        )
    )
    assert len(trials) == len(test_tasks)
    assert all(
        trial.state == RlEvaluationTrial.State.UNGRADED
        and trial.ungraded_code == "task_unservable"
        for trial in trials
    )
