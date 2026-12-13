"""'Train my model' runs in the RL access attempts list, and stopped by a disabled key or an
unlock like a session is."""

import pytest
from django.utils import timezone

from accounts.models.user import OrgApiKey
from simulate.models import HarnessLockedVersion, HostedHarnessJob
from simulate.services import rl_runs, rl_ui_runs
from simulate.services.hosted_harness import register_attempt
from simulate.tests.test_rl_front_door import _Client
from simulate.tests.test_rl_path_b import _receipt, _start, _train_tasks
from simulate.tests.test_rl_path_b import chat_agent as _chat_agent_fixture
from simulate.tests.test_rl_path_b import started as _started_fixture

pytestmark = pytest.mark.django_db

chat_agent = _chat_agent_fixture
started = _started_fixture


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture
def cancelled_workflows(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_hosted_harness_gateway_workflow",
        lambda job_id: calls.append(job_id),
    )
    return calls


def _run(trainer, lock, trials=2):
    response = _start(trainer, {"trials": trials, "task_specs": _train_tasks(lock)[:1]})
    assert response.status_code == 201, response.content
    return HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])


def _screen(user, lock):
    client = _Client()
    client.force_authenticate(user=user)
    body = client.get(
        f"/simulate/api/rl-access/{lock.environment_id}/",
        HTTP_X_WORKSPACE_ID=str(lock.environment.workspace_id),
    ).json()
    return body.get("result", body)


def _key_of(run):
    return OrgApiKey.all_objects.get(id=run.payload["metadata"]["rl_api_key_id"])


class TestAttemptsList:
    def test_each_episode_of_a_run_is_a_row_with_its_status_and_reward(
        self, trainer, chat_agent, started, user
    ):
        run = _run(trainer, chat_agent)
        attempt = register_attempt(
            run.id, endpoint_base_url="https://p.example"
        ).attempt
        first, second = run.scenario_executions.order_by("trial_index")
        _receipt(run, attempt, first, "passed", policy_calls=2)

        rows = [
            row
            for row in _screen(user, chat_agent)["sessions"]
            if row["kind"] == "train_my_model"
        ]

        assert len(rows) == 2
        by_episode = {row["episode_id"]: row for row in rows}
        done = by_episode[str(first.call_execution_id)]
        assert (done["status"], done["reward"], done["scored"]) == (
            "complete",
            1.0,
            True,
        )
        assert done["run_id"] == str(run.id)
        assert done["release"]["lock"] == chat_agent.label
        running = by_episode[str(second.call_execution_id)]
        assert (running["status"], running["reward"], running["scored"]) == (
            "running",
            None,
            False,
        )

    def test_a_grading_failure_is_not_scored_never_zero(
        self, trainer, chat_agent, started, user
    ):
        run = _run(trainer, chat_agent, trials=1)
        attempt = register_attempt(
            run.id, endpoint_base_url="https://p.example"
        ).attempt
        [execution] = run.scenario_executions.all()
        _receipt(
            run,
            attempt,
            execution,
            "errored",
            policy_calls=1,
            failure={"code": "judge_unavailable"},
        )

        [row] = [
            row
            for row in _screen(user, chat_agent)["sessions"]
            if row["kind"] == "train_my_model"
        ]

        assert (row["status"], row["reward"], row["scored"]) == (
            "grading_error",
            None,
            False,
        )

    @pytest.mark.parametrize(
        "failure,reason",
        [
            (
                {
                    "code": "evidence_missing",
                    "message": "no tool calls were captured for this scenario's call",
                },
                "evidence_missing",
            ),
            (
                {
                    "code": "world_unavailable",
                    "domain": "infrastructure",
                    "retryable": True,
                    "message": "OperationalError: could not connect to server at 10.0.0.5",
                },
                "world_unavailable",
            ),
            ({"code": "judge_unavailable"}, "judge_unavailable"),
            (None, "grading_error"),
        ],
    )
    def test_an_unscored_episode_says_why_from_its_receipt(
        self, trainer, chat_agent, started, failure, reason
    ):
        run = _run(trainer, chat_agent, trials=1)
        attempt = register_attempt(
            run.id, endpoint_base_url="https://p.example"
        ).attempt
        [execution] = run.scenario_executions.all()
        _receipt(run, attempt, execution, "errored", policy_calls=1, failure=failure)

        assert rl_ui_runs.hosted_result(run, execution) == (
            "not_scored",
            None,
            False,
            False,
            reason,
        )


def test_the_attempts_list_reads_every_runs_episodes_in_a_fixed_number_of_queries(
    trainer, chat_agent, started
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    _run(trainer, chat_agent)
    with CaptureQueriesContext(connection) as one:
        rl_runs.attempt_rows(chat_agent.environment)
    _run(trainer, chat_agent)
    _run(trainer, chat_agent)
    with CaptureQueriesContext(connection) as three:
        rows = rl_runs.attempt_rows(chat_agent.environment)
    assert len({row["run_id"] for row in rows}) == 3
    assert len(three.captured_queries) == len(one.captured_queries)


class TestStoppingRuns:
    def test_disabling_the_key_stops_its_live_run_as_cancelled(
        self, trainer, chat_agent, started, cancelled_workflows, user
    ):
        run = _run(trainer, chat_agent)
        OrgApiKey.all_objects.filter(id=_key_of(run).id).update(enabled=False)

        stopped = rl_runs.stop_runs()

        run.refresh_from_db()
        assert stopped == {"rl_unlocked": 0, "rl_key_revoked": 1}
        assert run.cancel_reason == "rl_key_revoked"
        assert cancelled_workflows == [str(run.id)]
        rows = [
            row
            for row in _screen(user, chat_agent)["sessions"]
            if row["kind"] == "train_my_model"
        ]
        assert {
            (row["status"], row["cancel_reason"], row["scored"]) for row in rows
        } == {("cancelled", "rl_key_revoked", False)}

    def test_hard_deleting_the_key_stops_its_live_run_as_cancelled(
        self, trainer, chat_agent, started, cancelled_workflows
    ):
        run = _run(trainer, chat_agent)
        OrgApiKey.all_objects.filter(id=_key_of(run).id).delete()

        stopped = rl_runs.stop_runs()

        run.refresh_from_db()
        assert stopped == {"rl_unlocked": 0, "rl_key_revoked": 1}
        assert run.cancel_reason == "rl_key_revoked"
        assert cancelled_workflows == [str(run.id)]

    def test_a_leftover_workspace_context_never_stops_a_valid_run(
        self, trainer, chat_agent, started, cancelled_workflows, user
    ):
        from accounts.models.workspace import Workspace
        from tfc.middleware.workspace_context import (
            clear_workspace_context,
            set_workspace_context,
        )

        run = _run(trainer, chat_agent)
        elsewhere = Workspace.objects.create(
            name="Elsewhere",
            organization=chat_agent.environment.organization,
            is_default=False,
            created_by=user,
        )
        set_workspace_context(workspace=elsewhere)
        try:
            stopped = rl_runs.stop_runs()
        finally:
            clear_workspace_context()

        run.refresh_from_db()
        assert stopped == {"rl_unlocked": 0, "rl_key_revoked": 0}
        assert run.cancel_reason in (None, "")
        assert cancelled_workflows == []

    @pytest.mark.parametrize("unlock", [False, True])
    def test_a_stopped_runs_receipted_episode_reads_cancelled_with_why(
        self, trainer, chat_agent, started, cancelled_workflows, user, unlock
    ):
        run = _run(trainer, chat_agent, trials=1)
        attempt = register_attempt(
            run.id, endpoint_base_url="https://p.example"
        ).attempt
        if unlock:
            HarnessLockedVersion.no_workspace_objects.filter(id=chat_agent.id).update(
                unlocked_at=timezone.now()
            )
        else:
            OrgApiKey.all_objects.filter(id=_key_of(run).id).update(enabled=False)
        rl_runs.stop_runs()
        # The gateway closes the cancelled run's episode with a receipt that carries no reward.
        [execution] = run.scenario_executions.all()
        _receipt(run, attempt, execution, "errored", policy_calls=1)
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state=HostedHarnessJob.State.CANCELED
        )

        [row] = [
            row
            for row in rl_runs.attempt_rows(chat_agent.environment)
            if row["run_id"] == str(run.id)
        ]

        assert (row["status"], row["cancel_reason"], row["scored"]) == (
            "cancelled",
            "rl_unlocked" if unlock else "rl_key_revoked",
            False,
        )

    def test_unlocking_the_environment_stops_its_live_run(
        self, trainer, chat_agent, started, cancelled_workflows
    ):
        run = _run(trainer, chat_agent)
        HarnessLockedVersion.no_workspace_objects.filter(id=chat_agent.id).update(
            unlocked_at=timezone.now()
        )

        stopped = rl_runs.stop_runs()

        run.refresh_from_db()
        assert stopped == {"rl_unlocked": 1, "rl_key_revoked": 0}
        assert run.cancel_reason == "rl_unlocked"

    def test_a_run_with_an_enabled_key_on_a_locked_environment_keeps_running(
        self, trainer, chat_agent, started, cancelled_workflows
    ):
        run = _run(trainer, chat_agent)

        assert rl_runs.stop_runs() == {"rl_unlocked": 0, "rl_key_revoked": 0}

        run.refresh_from_db()
        assert run.cancel_requested_at is None
        assert cancelled_workflows == []

    def test_an_ended_run_is_left_alone(
        self, trainer, chat_agent, started, cancelled_workflows
    ):
        run = _run(trainer, chat_agent)
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        OrgApiKey.all_objects.filter(id=_key_of(run).id).update(enabled=False)

        assert rl_runs.stop_runs() == {"rl_unlocked": 0, "rl_key_revoked": 0}
