"""Targeted unit tests for PR #4: RL UI read endpoints A (support, lock add_scenarios,
scenarios, pass-rules, attempts, attempt replay, and logs)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import (
    CallExecution,
    CallLogEntry,
    ChatMessageModel,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    RlEvaluation,
    RlSession,
    RlTrainingRun,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.models.harness_versioning import (
    HarnessLockedVersion,
    HarnessTaskSplit,
    TaskSplit,
)
from simulate.services import rl_built, rl_runs, rl_sessions
from simulate.services.harness_versioning.locked_versions import (
    MIN_TEST_TASKS,
    Task,
    _add_scenarios_needed,
    plan_with_choices,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_rl_front_door import _key

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _enable_versioning(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


def _user_client(workspace, user) -> APIClient:
    key = _key(workspace.organization, workspace, user, "user")
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )
    return client


def _create_hosted_run(
    lock: HarnessLockedVersion,
    *,
    scenario_keys: list[str],
    split: str = TaskSplit.TRAIN,
    rl_test_eval: bool = False,
    created_at=None,
) -> tuple[HostedHarnessJob, list[HostedHarnessExecution]]:
    env = lock.environment
    metadata: dict[str, object] = {"policy_endpoint": "https://example.com/v1"}
    if rl_test_eval:
        metadata["rl_test_eval"] = str(uuid.uuid4())
    run_test = RunTest.objects.create(
        organization=env.organization,
        workspace=env.workspace,
        name=f"run-{uuid.uuid4()}",
    )
    run = HostedHarnessJob.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        idempotency_key=str(uuid.uuid4()),
        run_id=uuid.uuid4(),
        run_test=run_test,
        seed=1,
        scenario_count=len(scenario_keys),
        artifact_level="summary",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        environment=env,
        locked_version=lock,
        split=split,
        state=HostedHarnessJob.State.COMPLETED,
        payload={"metadata": metadata},
    )
    if created_at is not None:
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            created_at=created_at
        )
        run.refresh_from_db()

    test_exec = TestExecution.objects.create(run_test=run_test)
    executions: list[HostedHarnessExecution] = []
    for idx, key in enumerate(scenario_keys):
        source = HostedHarnessScenario.no_workspace_objects.filter(
            job=env, scenario_key=key
        ).first()
        if source is None:
            source = HostedHarnessScenario.no_workspace_objects.create(
                job=env, scenario_key=key, name=key
            )
        scenario_row = Scenarios.objects.create(organization=env.organization, name=key)
        call_exec = CallExecution.objects.create(
            test_execution=test_exec, scenario=scenario_row
        )
        ex = HostedHarnessExecution.no_workspace_objects.create(
            job=run,
            source_scenario=source,
            execution_key=key,
            trial_index=idx,
            call_execution=call_exec,
        )
        executions.append(ex)
    return run, executions


def _attach_receipt(
    execution: HostedHarnessExecution,
    *,
    passed: bool,
    sub_goals: list[dict[str, object]],
    status: str | None = None,
):
    from simulate.models import HostedHarnessAttempt, HostedHarnessReceipt

    attempt, _ = HostedHarnessAttempt.no_workspace_objects.get_or_create(
        job=execution.job,
        attempt_number=1,
        defaults={
            "token_hash": uuid.uuid4().hex,
            "fence_hash": uuid.uuid4().hex,
            "expires_at": timezone.now() + timedelta(hours=1),
            "state": HostedHarnessAttempt.State.COMPLETED,
        },
    )
    receipt = HostedHarnessReceipt.objects.create(
        job=execution.job,
        execution=execution,
        scenario=execution.source_scenario,
        attempt=attempt,
        attempt_number=1,
        status=status or ("passed" if passed else "failed"),
        body={
            "call": {
                "policy_calls": 1,
                "reward_definition": rl_runs.REWARD_DEFINITION,
            },
            "sub_goals": sub_goals,
        },
    )
    return receipt


class _FakeLogStorage:
    def __init__(self, payload: bytes):
        self.payload = payload

    def get_object(self, bucket_name: str, object_name: str):
        data = self.payload

        class _Obj:
            def read(self):
                return data

            def close(self):
                return None

            def release_conn(self):
                return None

        return _Obj()


def test_support_not_locked_other_org_and_trainer_refused(
    lock, user, workspace, monkeypatch, settings
):
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = False
    environment = lock.environment
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{environment.id}"

    # Trainer key is refused.
    trainer_key = _key(workspace.organization, workspace, user, "rl_trainer")
    trainer_client = APIClient()
    trainer_client.credentials(
        HTTP_X_API_KEY=trainer_key.api_key,
        HTTP_X_SECRET_KEY=trainer_key.secret_key,
    )
    assert trainer_client.get(f"{base}/support/").status_code == 403

    # Other organization gets 404.
    other_org = type(workspace.organization).objects.create(name="Other Org")
    other_user = User.objects.create_user(
        email="other@example.com", password="pw", organization=other_org
    )
    Workspace.objects.create(
        organization=other_org, name="Other WS", created_by=other_user
    )
    other_client = APIClient()
    other_client.force_authenticate(user=other_user)
    assert other_client.get(f"{base}/support/").status_code == 404
    assert other_client.get(f"{base}/scenarios/").status_code == 404

    # Locked support response.
    res = client.get(f"{base}/support/")
    assert res.status_code == 200
    body = res.json()
    assert body["locked"] is True
    assert body["lock"]["label"] == lock.label
    assert body["outside_agent"]["supported"] is True
    assert body["outside_agent"]["unserved_scenarios"] == {
        "known": False,
        "count": 0,
        "items": [],
    }
    assert body["held_out"]["available"] is False
    assert body["held_out"]["reason_code"] == "setting_off"

    # Unlocking -> support returns locked=False; the run's tabs stay readable.
    HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
        unlocked_at=timezone.now()
    )
    unlocked_res = client.get(f"{base}/support/")
    assert unlocked_res.status_code == 200
    assert unlocked_res.json()["locked"] is False
    assert unlocked_res.json()["lock"] is None
    missing_id = uuid.uuid4()
    for subpath in ("scenarios/", "pass-rules/", "attempts/", "runs/untagged/logs/"):
        r = client.get(f"{base}/{subpath}")
        assert r.status_code == 200
        assert r.json()["results"] == []
    for subpath in (f"attempts/s_{missing_id}/", f"attempts/s_{missing_id}/log/"):
        r = client.get(f"{base}/{subpath}")
        assert r.status_code == 404
        assert r.json()["error"] == "attempt_not_found"


def test_a_run_stays_readable_after_unlock_and_reads_the_roster_once(
    lock, user, workspace
):
    """The RL training page lists the runs of an unlocked environment, so each run's tabs
    open too: train attempts only, by the split their own lock gave them, and without
    reading that lock again for every attempt."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    splits = locked_version_splits(lock.id).splits
    train_key = next(k for k, v in splits.items() if v == TaskSplit.TRAIN)
    test_key = next(k for k, v in splits.items() if v == TaskSplit.TEST)
    HostedHarnessScenario.no_workspace_objects.filter(
        job=lock.environment, scenario_key=train_key
    ).update(name="Rebook a delayed flight")
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{lock.environment_id}"

    def _make_session(task: str) -> RlSession:
        now = timezone.now()
        return RlSession.no_workspace_objects.create(
            organization=workspace.organization,
            workspace=workspace,
            locked_version=lock,
            sandbox_token=f"tok-{uuid.uuid4()}",
            last_seen_at=now,
            expires_at=now + timedelta(hours=1),
            task=task,
            split=TaskSplit.TRAIN,
            finished_at=now,
            reward=1.0,
            grading={
                "graded": True,
                "passed": True,
                "observations": {"sub_goals": {"rebooked": True}},
            },
            log_key=f"rl-logs/{workspace.organization_id}/{uuid.uuid4()}.jsonl",
            log_error_count=0,
        )

    first = _make_session(train_key)
    hidden = _make_session(test_key)
    HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
        unlocked_at=timezone.now()
    )
    tabs = (
        "scenarios/?run=untagged",
        "pass-rules/?run=untagged",
        "attempts/?run=untagged",
        "runs/untagged/logs/",
    )

    def _queries(path: str) -> int:
        with CaptureQueriesContext(connection) as queries:
            assert client.get(f"{base}/{path}").status_code == 200
        return len(queries)

    bodies = {path: client.get(f"{base}/{path}").json()["results"] for path in tabs}
    (scenario,) = bodies["scenarios/?run=untagged"]
    assert (scenario["scenario"], scenario["passed"]) == (train_key, 1)
    (rule,) = bodies["pass-rules/?run=untagged"]
    assert (rule["rule"], rule["passed"]) == ("rebooked", 1)
    (attempt,) = bodies["attempts/?run=untagged"]
    assert attempt["attempt_ref"] == f"s_{first.id}"
    assert attempt["title"] == "Rebook a delayed flight"
    (log,) = bodies["runs/untagged/logs/"]
    assert log["attempt_ref"] == f"s_{first.id}"
    # The Logs tab names the scenario as the other tabs do, not by its key.
    assert log["scenario"] == "Rebook a delayed flight"
    detail = client.get(f"{base}/attempts/s_{first.id}/")
    assert detail.status_code == 200
    assert detail.json()["result"] == "passed"
    assert client.get(f"{base}/attempts/s_{hidden.id}/").status_code == 404

    with_one = {path: _queries(path) for path in tabs}
    for _ in range(4):
        _make_session(train_key)
    assert {path: _queries(path) for path in tabs} == with_one


def test_support_unserved_scenarios_known_and_bundle_change(
    lock, user, workspace, monkeypatch
):
    environment = lock.environment
    cache.clear()
    client = _user_client(workspace, user)
    monkeypatch.setattr(rl_built, "is_built", lambda _lock: True)
    monkeypatch.setattr(rl_built, "_bundle_key", lambda _lock: "bundle-v1")

    res1 = client.get(f"/simulate/api/rl-ui/{environment.id}/support/")
    assert res1.status_code == 200
    assert res1.json()["outside_agent"]["unserved_scenarios"] == {
        "known": False,
        "count": 0,
        "items": [],
    }

    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    scenario_key = sorted(locked_version_splits(lock.id).splits.keys())[0]
    rl_built.remember_unserved(lock, {scenario_key: "tool missing"})
    res2 = client.get(f"/simulate/api/rl-ui/{environment.id}/support/")
    assert res2.status_code == 200
    assert res2.json()["outside_agent"]["unserved_scenarios"] == {
        "known": True,
        "count": 1,
        "items": [{"scenario": scenario_key, "reason": "tool missing"}],
    }

    # Bundle key changes -> known becomes False again.
    monkeypatch.setattr(rl_built, "_bundle_key", lambda _lock: "bundle-v2")
    res3 = client.get(f"/simulate/api/rl-ui/{environment.id}/support/")
    assert res3.status_code == 200
    assert res3.json()["outside_agent"]["unserved_scenarios"] == {
        "known": False,
        "count": 0,
        "items": [],
    }


def test_add_scenarios_real_planner_and_ready_lock_refusal(lock, user, workspace):
    environment = lock.environment
    # Verify real planner computation for 3, 7, and 10 runnable scenarios.
    for n in (3, 7, 10):
        tasks = [
            Task(
                uuid.uuid5(uuid.NAMESPACE_URL, f"task-{n}-{i}"),
                f"sc-{i}",
                "routine",
            )
            for i in range(n)
        ]
        k = _add_scenarios_needed(tasks, str(environment.id))
        assert k is not None and k >= 1
        plan = plan_with_choices(
            tasks
            + [
                Task(
                    uuid.uuid5(uuid.NAMESPACE_URL, f"extra-{i}"),
                    f"extra-{i}",
                    "",
                )
                for i in range(k)
            ],
            str(environment.id),
        )
        assert plan.test >= MIN_TEST_TASKS
        if k > 1:
            prev_plan = plan_with_choices(
                tasks
                + [
                    Task(
                        uuid.uuid5(uuid.NAMESPACE_URL, f"extra-{i}"),
                        f"extra-{i}",
                        "",
                    )
                    for i in range(k - 1)
                ],
                str(environment.id),
            )
            assert prev_plan.test < MIN_TEST_TASKS

    # Re-lock with retained test tasks: retained test tasks count toward MIN_TEST_TASKS.
    retained_tasks: list[Task] = []
    for i in range(5):
        sc = HostedHarnessScenario.no_workspace_objects.create(
            job=environment,
            scenario_key=f"ret-{i}",
            name=f"Retained {i}",
            use_case="routine",
        )
        retained_tasks.append(Task(sc.id, sc.scenario_key, "routine"))
        if i < 2:
            HarnessTaskSplit.no_workspace_objects.create(
                scenario=sc,
                split=TaskSplit.TEST,
                first_locked_version=lock,
            )
    k_relock = _add_scenarios_needed(retained_tasks, str(environment.id))
    assert k_relock is not None
    assert k_relock >= 1


def test_lock_too_few_test_and_ready_test_details(lock, user, workspace, monkeypatch):
    from simulate.services.harness_versioning import locked_versions

    environment = lock.environment

    # Mock _plan_lock inputs for user-built environment with 3 runnable tasks.
    tasks_3 = [
        Task(uuid.uuid5(uuid.NAMESPACE_URL, f"t-{i}"), f"sc-{i}", "routine")
        for i in range(3)
    ]
    pair = SimpleNamespace(
        environment=SimpleNamespace(id=uuid.uuid4()),
        suite=SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(locked_versions, "default_run_pins", lambda _job: None)
    monkeypatch.setattr(locked_versions, "production_bound", lambda _job, _pins: set())
    monkeypatch.setattr(
        locked_versions, "scorable_tasks", lambda *_args, **_kwargs: tasks_3
    )
    monkeypatch.setattr(locked_versions, "ready_line", lambda _job: None)

    with pytest.raises(HostedHarnessError) as exc_info:
        locked_versions._plan_lock(environment, pair)
    assert exc_info.value.code == "lock_too_few_test"
    assert exc_info.value.details["min_test_tasks"] == 4
    assert exc_info.value.details["runnable"] == 3
    assert exc_info.value.details["add_scenarios"] >= 1

    # Ready environment refusal has min_test_tasks=4 and NO add_scenarios.
    ready_line = locked_versions.ReadyLine(
        release=None,
        splits={t.key: TaskSplit.TEST for t in tasks_3[:1]},
        keys=frozenset(t.key for t in tasks_3),
        comparable=True,
    )
    monkeypatch.setattr(locked_versions, "ready_line", lambda _job: ready_line)
    monkeypatch.setattr(
        locked_versions,
        "_ready_plan",
        lambda _tasks, _assigned, _line: locked_versions.SplitPlan(
            train=2, test=1, test_target=1, assign={}, splits={}
        ),
    )
    with pytest.raises(HostedHarnessError) as ready_exc:
        locked_versions._plan_lock(environment, pair)
    assert ready_exc.value.code == "lock_too_few_ready_test"
    assert ready_exc.value.details == {
        "train": 2,
        "test": 1,
        "min_test_tasks": 4,
    }
    assert "add_scenarios" not in ready_exc.value.details
    assert "runnable" not in ready_exc.value.details
    assert "can't be locked" in ready_exc.value.message


def test_scenarios_pass_rules_attempts_and_leak_prevention(
    lock, user, workspace, monkeypatch
):
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    environment = lock.environment
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{environment.id}"
    splits = locked_version_splits(lock.id).splits
    train_keys = [k for k, v in splits.items() if v == TaskSplit.TRAIN]
    test_keys = [k for k, v in splits.items() if v == TaskSplit.TEST]
    assert len(train_keys) >= 2 and len(test_keys) >= 1
    sc_a, sc_b = train_keys[0], train_keys[1]
    sc_test = test_keys[0]

    # Attach scenario title/category and sub-goal metadata.
    HostedHarnessScenario.no_workspace_objects.filter(
        job=environment, scenario_key=sc_a
    ).update(name="Scenario A Title", use_case="billing")
    monkeypatch.setattr(
        "simulate.services.rl_ui.environment_sub_goals",
        lambda _env: {
            "rule_alpha": {"what": "Alpha check", "kind": "checkpoint"},
            "rule_beta": {"what": "Beta judge", "kind": "judge"},
        },
    )

    now = timezone.now()
    # Outside-agent sessions: 2 on sc_a (newest failed, older passed), 1 running (null in last_20).
    s_old = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        sandbox_token="tok",
        last_seen_at=now - timedelta(minutes=30),
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(minutes=29),
        reward=1.0,
        grading={
            "graded": True,
            "ended": "done",
            "observations": {"sub_goals": {"rule_alpha": True, "rule_beta": True}},
        },
        speech_tool="say_",
        first_message="Hello from customer",
        moves=[
            {
                "tool": "say_",
                "arguments": {"message": "Hi"},
                "ok": True,
                "output": "Need help",
            },
            {
                "tool": "lookup_order",
                "arguments": {"id": "1"},
                "ok": True,
                "output": "ok",
            },
            {
                "tool": "end_conversation",
                "arguments": {"message": "Bye"},
                "ok": True,
                "output": "",
            },
        ],
    )
    RlSession.no_workspace_objects.filter(id=s_old.id).update(
        created_at=now - timedelta(minutes=30)
    )

    s_new = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        sandbox_token="tok",
        last_seen_at=now - timedelta(minutes=10),
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(minutes=9),
        reward=0.0,
        grading={
            "graded": True,
            "ended": "done",
            "observations": {
                "sub_goals": {"rule_alpha": False, "rule_beta": False},
                "sub_goal_reasons": {
                    "rule_alpha": "Alpha missed",
                    "rule_beta": "Beta missed",
                },
            },
        },
        log_key=f"rl-logs/{workspace.organization_id}/s_new.jsonl",
        log_error_count=1,
    )
    RlSession.no_workspace_objects.filter(id=s_new.id).update(
        created_at=now - timedelta(minutes=10)
    )

    s_running = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        sandbox_token="tok",
        state=RlSession.State.READY,
        last_seen_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
    )
    RlSession.no_workspace_objects.filter(id=s_running.id).update(
        created_at=now - timedelta(minutes=5)
    )

    # Hosted-agent run (train) on sc_b, plus an earlier hosted run.
    prev_run, prev_execs = _create_hosted_run(
        lock, scenario_keys=[sc_b], created_at=now - timedelta(hours=2)
    )
    _attach_receipt(
        prev_execs[0],
        passed=False,
        sub_goals=[{"name": "rule_alpha", "held": False, "reason": "Earlier fail"}],
    )
    run, execs = _create_hosted_run(
        lock, scenario_keys=[sc_b], created_at=now - timedelta(minutes=2)
    )
    _attach_receipt(
        execs[0],
        passed=True,
        sub_goals=[{"name": "rule_alpha", "held": True, "reason": ""}],
    )

    # LEAK OBJECTS: blind evaluation session + test-split session + rl_test_eval hosted run.
    evaluation = RlEvaluation.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        test_tasks=1,
        trials=1,
    )
    leak_session = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        test_evaluation=evaluation,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task=sc_test,
        split=TaskSplit.TEST,
        finished_at=now,
        reward=0.0,
        grading={
            "graded": True,
            "observations": {
                "sub_goals": {"secret_test_rule": False},
                "sub_goal_reasons": {"secret_test_rule": "LEAKED SENTENCE"},
            },
        },
        log_key="rl-logs/leak.jsonl",
    )
    _, leak_execs = _create_hosted_run(
        lock, scenario_keys=[sc_test], split=TaskSplit.TEST, rl_test_eval=True
    )
    _attach_receipt(
        leak_execs[0],
        passed=False,
        sub_goals=[
            {"name": "secret_test_rule", "held": False, "reason": "LEAKED HOSTED"}
        ],
    )

    # 1. scenarios/
    sc_res = client.get(f"{base}/scenarios/")
    assert sc_res.status_code == 200
    sc_rows = {row["scenario"]: row for row in sc_res.json()["results"]}
    assert sc_test not in sc_rows
    assert sc_a in sc_rows and sc_b in sc_rows
    assert sc_rows[sc_a]["title"] == "Scenario A Title"
    assert sc_rows[sc_a]["category"] == "billing"
    assert sc_rows[sc_a]["attempts"] == 3
    assert sc_rows[sc_a]["scored"] == 2
    assert sc_rows[sc_a]["passed"] == 1
    assert sc_rows[sc_a]["not_scored"] == 0
    assert sc_rows[sc_a]["pass_rate"] == 0.5
    # last_20 newest first: failed (0), passed (1); the running attempt has no dot yet.
    assert sc_rows[sc_a]["last_20"] == [0, 1]
    # Tie between rule_alpha (1) and rule_beta (1) breaks alphabetically -> rule_alpha.
    assert sc_rows[sc_a]["most_common_failure"] == {
        "rule": "rule_alpha",
        "what": "Alpha check",
        "kind": "code",
        "missed": 1,
        "sentence": "Alpha missed",
    }

    # 2. pass-rules/ (whole lock + hosted run)
    pr_res = client.get(f"{base}/pass-rules/")
    assert pr_res.status_code == 200
    rules = {row["rule"]: row for row in pr_res.json()["results"]}
    assert "secret_test_rule" not in rules
    assert rules["rule_alpha"]["checked"] == 4  # 2 outside + 2 hosted
    assert rules["rule_alpha"]["passed"] == 2
    assert rules["rule_alpha"]["common_sentence"] == "Alpha missed"
    assert "change_vs_previous" not in rules["rule_alpha"]

    pr_hosted = client.get(f"{base}/pass-rules/?run=hr_{run.id}")
    assert pr_hosted.status_code == 200
    hosted_rules = {row["rule"]: row for row in pr_hosted.json()["results"]}
    assert hosted_rules["rule_alpha"]["pass_rate"] == 1.0
    assert "change_vs_previous" not in hosted_rules["rule_alpha"]

    # 3. attempts/ (list, filtering, leak check)
    att_res = client.get(f"{base}/attempts/")
    assert att_res.status_code == 200
    att_refs = {row["attempt_ref"]: row for row in att_res.json()["results"]}
    assert f"s_{leak_session.id}" not in att_refs
    assert f"e_{leak_execs[0].call_execution_id}" not in att_refs
    assert f"s_{s_old.id}" in att_refs
    assert f"e_{execs[0].call_execution_id}" in att_refs

    # 4. attempts/<ref>/ replay (say_ + first_message + end_conversation) + leak 404
    detail = client.get(f"{base}/attempts/s_{s_old.id}/")
    assert detail.status_code == 200
    assert detail.json()["replay"] == [
        {"role": "customer", "text": "Hello from customer"},
        {"role": "agent", "text": "Hi"},
        {"role": "customer", "text": "Need help"},
        {
            "role": "tool",
            "tool": "lookup_order",
            "arguments": {"id": "1"},
            "ok": True,
            "output": "ok",
        },
        {"role": "agent", "text": "Bye"},
    ]
    assert client.get(f"{base}/attempts/s_{leak_session.id}/").status_code == 404
    assert (
        client.get(f"{base}/attempts/e_{leak_execs[0].call_execution_id}/").status_code
        == 404
    )

    # 5. logs (attempt log + run logs + leak 404)
    log_payload = (
        json.dumps({"at": "2026-12-10T00:00:00Z", "level": "error", "text": "boom"})
        + "\n"
    ).encode()
    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client",
        lambda: _FakeLogStorage(log_payload),
    )
    log_res = client.get(f"{base}/attempts/s_{s_new.id}/log/")
    assert log_res.status_code == 200
    assert log_res.json() == {
        "lines": [{"at": "2026-12-10T00:00:00Z", "level": "error", "text": "boom"}],
        "truncated": False,
    }
    assert client.get(f"{base}/attempts/s_{s_old.id}/log/").status_code == 404
    assert client.get(f"{base}/attempts/s_{leak_session.id}/log/").status_code == 404

    run_logs_res = client.get(f"{base}/runs/untagged/logs/")
    assert run_logs_res.status_code == 200
    assert run_logs_res.json()["count"] == 1
    assert run_logs_res.json()["results"][0]["attempt_ref"] == f"s_{s_new.id}"
    assert run_logs_res.json()["results"][0]["errors"] == 1


def test_hosted_attempt_replay_and_logs(lock, user, workspace):
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    environment = lock.environment
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{environment.id}"
    splits = locked_version_splits(lock.id).splits
    train_keys = [k for k, v in splits.items() if v == TaskSplit.TRAIN]
    sc = train_keys[0]
    run, execs = _create_hosted_run(lock, scenario_keys=[sc])
    ex = execs[0]
    _attach_receipt(
        ex,
        passed=False,
        sub_goals=[{"name": "g1", "held": False, "reason": "Wrong answer"}],
    )
    ChatMessageModel.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        call_execution=ex.call_execution,
        role="user",
        content=[{"role": "user", "content": "Where is my refund?"}],
    )
    ChatMessageModel.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        call_execution=ex.call_execution,
        role="assistant",
        content=[
            {
                "kind": "tool_calls",
                "tool_calls": [{"name": "get_refund", "arguments": {"id": "9"}}],
            },
            {"kind": "tool_call_result", "content": "pending"},
            {"role": "assistant", "content": "It is pending."},
        ],
    )
    CallLogEntry.objects.create(
        call_execution=ex.call_execution,
        source=CallLogEntry.LogSource.CUSTOMER,
        logged_at=timezone.now(),
        level=40,
        severity_text="ERROR",
        body="sandbox failed",
        payload={},
    )

    detail = client.get(f"{base}/attempts/e_{ex.call_execution_id}/")
    assert detail.status_code == 200
    body = detail.json()
    assert body["has_log"] is True
    assert body["replay"] == [
        {"role": "customer", "text": "Where is my refund?"},
        {
            "role": "tool",
            "tool": "get_refund",
            "arguments": {"id": "9"},
            "ok": True,
            "output": "pending",
        },
        {"role": "agent", "text": "It is pending."},
    ]
    assert body["rules"][0]["sentence"] == "Wrong answer"

    log_res = client.get(f"{base}/attempts/e_{ex.call_execution_id}/log/")
    assert log_res.status_code == 200
    assert log_res.json()["lines"][0]["level"] == "error"
    assert log_res.json()["lines"][0]["text"] == "sandbox failed"

    run_logs = client.get(f"{base}/runs/hr_{run.id}/logs/")
    assert run_logs.status_code == 200
    assert run_logs.json()["count"] == 1
    assert run_logs.json()["results"][0]["errors"] == 1


def test_hosted_attempt_logs_fall_back_to_hosted_harness_events(
    lock, user, workspace, monkeypatch
):
    from simulate.models import HostedHarnessAttempt, HostedHarnessEvent
    from simulate.services import sandbox_logs
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    environment = lock.environment
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{environment.id}"
    splits = locked_version_splits(lock.id).splits
    train_keys = [k for k, v in splits.items() if v == TaskSplit.TRAIN]
    assert len(train_keys) >= 2
    run, execs = _create_hosted_run(lock, scenario_keys=train_keys[:2])
    for ex in execs:
        _attach_receipt(ex, passed=True, sub_goals=[{"name": "g1", "held": True}])
    ex, ex2 = execs[0], execs[1]
    attempt = HostedHarnessAttempt.no_workspace_objects.get(job=run, attempt_number=1)
    HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"ev-{uuid.uuid4().hex[:12]}",
        attempt=attempt,
        sequence=1,
        stage="executing",
        event_type="log",
        payload={
            "message": "Agent turn started",
            "level": "info",
            "trial_key": ex.execution_key,
        },
        digest="sha256:" + "1" * 64,
        emitted_at=timezone.now(),
    )
    HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"ev-{uuid.uuid4().hex[:12]}",
        attempt=attempt,
        sequence=2,
        stage="executing",
        event_type="log",
        payload={
            "message": "Tool call failed",
            "level": "error",
            "trial_key": ex.execution_key,
        },
        digest="sha256:" + "2" * 64,
        emitted_at=timezone.now(),
    )
    HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"ev-{uuid.uuid4().hex[:12]}",
        attempt=attempt,
        sequence=3,
        stage="executing",
        event_type="log",
        payload={
            "message": "Second trial ok",
            "level": "info",
            "trial_key": ex2.execution_key,
        },
        digest="sha256:" + "3" * 64,
        emitted_at=timezone.now(),
    )

    detail = client.get(f"{base}/attempts/e_{ex.call_execution_id}/")
    assert detail.status_code == 200
    assert detail.json()["has_log"] is True

    orig_build = sandbox_logs.build_trial_sandbox_logs

    def _forbid_build(*args, **kwargs):
        raise AssertionError("build_trial_sandbox_logs must not be called here")

    with monkeypatch.context() as m:
        m.setattr(sandbox_logs, "build_trial_sandbox_logs", _forbid_build)
        run_logs = client.get(f"{base}/runs/hr_{run.id}/logs/")
        assert run_logs.status_code == 200
        assert run_logs.json()["count"] == 2
        by_ref = {r["attempt_ref"]: r for r in run_logs.json()["results"]}
        assert by_ref[f"e_{ex.call_execution_id}"]["errors"] == 1
        assert by_ref[f"e_{ex2.call_execution_id}"]["errors"] == 0

    assert sandbox_logs.build_trial_sandbox_logs is orig_build
    log_res = client.get(f"{base}/attempts/e_{ex.call_execution_id}/log/")
    assert log_res.status_code == 200
    lines = log_res.json()["lines"]
    assert any(
        ln["level"] == "info" and "Agent turn started" in ln["text"] for ln in lines
    )
    assert any(
        ln["level"] == "error" and "Tool call failed" in ln["text"] for ln in lines
    )


def test_hosted_attempt_log_fallback_is_scoped_to_the_trial(
    lock, user, workspace, monkeypatch
):
    from simulate.models import HostedHarnessAttempt, HostedHarnessEvent
    from simulate.services import sandbox_logs
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    environment = lock.environment
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{environment.id}"
    splits = locked_version_splits(lock.id).splits
    train_keys = [k for k, v in splits.items() if v == TaskSplit.TRAIN]
    assert len(train_keys) >= 2
    run, execs = _create_hosted_run(lock, scenario_keys=train_keys[:2])
    for ex in execs:
        _attach_receipt(ex, passed=True, sub_goals=[{"name": "g1", "held": True}])
    with_events, without_events = execs[0], execs[1]

    attempt = HostedHarnessAttempt.no_workspace_objects.get(job=run, attempt_number=1)
    HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"ev-{uuid.uuid4().hex[:12]}",
        attempt=attempt,
        sequence=1,
        stage="executing",
        event_type="log",
        payload={
            "message": "Tool call failed",
            "level": "error",
            "execution_key": with_events.execution_key,
        },
        digest="sha256:" + "4" * 64,
        emitted_at=timezone.now(),
    )
    attempt.diagnostics_object_key = "diagnostics/pathb-scoped.json"
    attempt.save(update_fields=["diagnostics_object_key"])
    monkeypatch.setattr(sandbox_logs, "_load_cached_diagnostics", lambda *a, **k: None)

    detail = client.get(f"{base}/attempts/e_{without_events.call_execution_id}/")
    assert detail.status_code == 200
    assert detail.json()["has_log"] is False
    log_res = client.get(f"{base}/attempts/e_{without_events.call_execution_id}/log/")
    assert log_res.status_code == 404

    detail = client.get(f"{base}/attempts/e_{with_events.call_execution_id}/")
    assert detail.json()["has_log"] is True
    run_logs = client.get(f"{base}/runs/hr_{run.id}/logs/")
    assert run_logs.status_code == 200
    refs = {r["attempt_ref"]: r["errors"] for r in run_logs.json()["results"]}
    assert refs == {f"e_{with_events.call_execution_id}": 1}


def test_labelled_run_filters_and_checkpoint_narrowing(lock, user, workspace):
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    environment = lock.environment
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{environment.id}"
    splits = locked_version_splits(lock.id).splits
    train_keys = [k for k, v in splits.items() if v == TaskSplit.TRAIN]
    sc_a, sc_b = train_keys[0], train_keys[1]

    now = timezone.now()
    prev_tr = RlTrainingRun.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        environment=environment,
        target_key=f"env:{environment.id}",
        name="run-dec09",
        trains=RlTrainingRun.Trains.MODEL,
    )
    RlTrainingRun.no_workspace_objects.filter(id=prev_tr.id).update(
        created_at=now - timedelta(hours=2)
    )
    prev_tr.refresh_from_db()

    tr = RlTrainingRun.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        environment=environment,
        target_key=f"env:{environment.id}",
        name="run-dec10",
        trains=RlTrainingRun.Trains.MODEL,
    )

    # Previous run failed rule_g1; current run ckpt-1 failed rule_g1, ckpt-2 passed rule_g1.
    RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        training_run=prev_tr,
        round=1,
        checkpoint="ckpt-0",
        sandbox_token="tok",
        last_seen_at=now - timedelta(hours=2),
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(hours=2),
        reward=0.0,
        grading={"graded": True, "observations": {"sub_goals": {"rule_g1": False}}},
    )
    s_ckpt1 = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        training_run=tr,
        round=1,
        checkpoint="ckpt-1",
        sandbox_token="tok",
        last_seen_at=now - timedelta(minutes=10),
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(minutes=9),
        reward=0.0,
        grading={"graded": True, "observations": {"sub_goals": {"rule_g1": False}}},
    )
    s_ckpt2 = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        training_run=tr,
        round=2,
        checkpoint="ckpt-2",
        sandbox_token="tok",
        last_seen_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
        task=sc_b,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(minutes=4),
        reward=1.0,
        grading={"graded": True, "observations": {"sub_goals": {"rule_g1": True}}},
    )
    s_untagged = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        sandbox_token="tok",
        last_seen_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=1),
        task=sc_b,
        split=TaskSplit.TRAIN,
        finished_at=now,
        reward=1.0,
        grading={"graded": True, "observations": {"sub_goals": {"rule_g1": True}}},
    )

    # untagged excludes labelled sessions.
    untagged_res = client.get(f"{base}/attempts/?run=untagged")
    assert untagged_res.status_code == 200
    assert [r["attempt_ref"] for r in untagged_res.json()["results"]] == [
        f"s_{s_untagged.id}"
    ]

    # tr_<uuid> includes both checkpoints.
    tr_attempts = client.get(f"{base}/attempts/?run=tr_{tr.id}")
    assert tr_attempts.status_code == 200
    refs = {r["attempt_ref"]: r for r in tr_attempts.json()["results"]}
    assert set(refs.keys()) == {f"s_{s_ckpt1.id}", f"s_{s_ckpt2.id}"}
    assert refs[f"s_{s_ckpt2.id}"]["round"] == 2
    assert refs[f"s_{s_ckpt2.id}"]["checkpoint"] == "ckpt-2"

    # ?checkpoint= narrows to ckpt-2 only.
    ckpt_res = client.get(f"{base}/attempts/?run=tr_{tr.id}&checkpoint=ckpt-2")
    assert ckpt_res.status_code == 200
    assert [r["attempt_ref"] for r in ckpt_res.json()["results"]] == [f"s_{s_ckpt2.id}"]

    # pass-rules: tr has 1/2 pass rate and omits change_vs_previous.
    pr_res = client.get(f"{base}/pass-rules/?run=tr_{tr.id}")
    assert pr_res.status_code == 200
    assert pr_res.json()["results"][0]["pass_rate"] == 0.5
    assert "change_vs_previous" not in pr_res.json()["results"][0]

    # attempt_detail returns round, checkpoint, and tr_ run_ref.
    det = client.get(f"{base}/attempts/s_{s_ckpt2.id}/")
    assert det.status_code == 200
    assert det.json()["round"] == 2
    assert det.json()["checkpoint"] == "ckpt-2"
    assert det.json()["run_ref"] == f"tr_{tr.id}"


def test_empty_locked_environment_all_endpoints(lock, user, workspace):
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    environment = lock.environment
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{environment.id}"
    train_keys = {
        k
        for k, v in locked_version_splits(lock.id).splits.items()
        if v == TaskSplit.TRAIN
    }

    sup = client.get(f"{base}/support/")
    assert sup.status_code == 200
    sup_body = sup.json()
    assert set(sup_body.keys()) == {
        "locked",
        "lock",
        "outside_agent",
        "hosted_agent",
        "held_out",
        "world_runtime",
        "unserved",
        "license_spdx",
        "license_label",
        "commercial_use",
        "backed_task_count",
        "upstream_total_tasks",
        "evaluation_only",
        "domain",
        "module",
        "attribution",
    }
    assert set(sup_body["lock"].keys()) == {"label", "train_tasks", "test_tasks"}
    assert set(sup_body["outside_agent"].keys()) == {
        "supported",
        "reason_code",
        "reason",
        "unserved_scenarios",
    }
    assert set(sup_body["hosted_agent"].keys()) == {
        "supported",
        "reason_code",
        "reason",
    }
    assert set(sup_body["held_out"].keys()) == {
        "available",
        "reason_code",
        "reason",
    }

    sc = client.get(f"{base}/scenarios/")
    assert sc.status_code == 200
    sc_body = sc.json()
    assert set(sc_body.keys()) == {"count", "page", "page_size", "results"}
    assert sc_body["count"] == len(train_keys)
    assert sc_body["page"] == 1
    assert sc_body["page_size"] == 50
    for row in sc_body["results"]:
        assert set(row.keys()) == {
            "scenario",
            "title",
            "category",
            "attempts",
            "scored",
            "passed",
            "not_scored",
            "pass_rate",
            "last_20",
            "most_common_failure",
        }
        assert row["attempts"] == 0
        assert row["scored"] == 0
        assert row["passed"] == 0
        assert row["not_scored"] == 0
        assert row["pass_rate"] is None
        assert row["last_20"] == []
        assert row["most_common_failure"] is None

    pr = client.get(f"{base}/pass-rules/")
    assert pr.status_code == 200
    assert pr.json() == {"results": []}

    att = client.get(f"{base}/attempts/")
    assert att.status_code == 200
    assert att.json() == {"count": 0, "page": 1, "page_size": 50, "results": []}

    missing = uuid.uuid4()
    for path, err in (
        (f"attempts/s_{missing}/", "attempt_not_found"),
        (f"attempts/e_{missing}/", "attempt_not_found"),
        (f"attempts/s_{missing}/log/", "attempt_not_found"),
        (f"attempts/e_{missing}/log/", "attempt_not_found"),
        ("runs/bogus/logs/", "run_not_found"),
        (f"runs/hr_{missing}/logs/", "run_not_found"),
        (f"runs/tr_{missing}/logs/", "run_not_found"),
    ):
        res = client.get(f"{base}/{path}")
        assert res.status_code == 404
        assert res.json()["error"] == err

    untagged_logs = client.get(f"{base}/runs/untagged/logs/")
    assert untagged_logs.status_code == 200
    assert untagged_logs.json() == {
        "count": 0,
        "page": 1,
        "page_size": 50,
        "results": [],
    }


def _other_org_client(name: str = "Other Org") -> APIClient:
    from accounts.models.organization import Organization
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    other_org = Organization.objects.create(name=name)
    other_user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        password="pw",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=other_user,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    other_ws = Workspace.objects.create(
        organization=other_org,
        name=f"{name} WS",
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=other_user,
        workspace=other_ws,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    other_client = APIClient()
    other_client.force_authenticate(user=other_user)
    return other_client


def test_other_workspace_and_other_org_404_all_endpoints(lock, user, workspace):
    from tfc.constants.levels import Level

    environment = lock.environment
    base = f"/simulate/api/rl-ui/{environment.id}"
    missing = uuid.uuid4()
    all_paths = (
        "support/",
        "scenarios/",
        "pass-rules/",
        "attempts/",
        f"attempts/s_{missing}/",
        f"attempts/s_{missing}/log/",
        "runs/untagged/logs/",
    )

    # Another workspace in the same organization cannot access this environment.
    ws2 = Workspace.objects.create(
        organization=workspace.organization,
        name="Other Workspace Same Org",
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=ws2,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": OrganizationMembership.no_workspace_objects.get(
                user=user, organization=workspace.organization
            ),
        },
    )
    ws2_client = APIClient()
    ws2_client.force_authenticate(user=user)
    ws2_client.credentials(HTTP_X_WORKSPACE_ID=str(ws2.id))
    for path in all_paths:
        res = ws2_client.get(f"{base}/{path}")
        assert res.status_code == 404
        assert res.json()["error"] == "environment_not_found"

    # Another organization cannot access this environment.
    other_client = _other_org_client("Other Org 2")
    for path in all_paths:
        res = other_client.get(f"{base}/{path}")
        assert res.status_code == 404
        assert res.json()["error"] == "environment_not_found"


def test_log_not_kept_attempt_filters_pagination_and_train_eval_exclusion(
    lock, user, workspace
):
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    environment = lock.environment
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{environment.id}"
    train_keys = [
        k
        for k, v in locked_version_splits(lock.id).splits.items()
        if v == TaskSplit.TRAIN
    ]
    sc_a, sc_b = train_keys[0], train_keys[1]
    now = timezone.now()

    # Outside session without log_key (passed).
    s_pass = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        sandbox_token="tok",
        last_seen_at=now - timedelta(minutes=10),
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(minutes=9),
        reward=1.0,
        grading={"graded": True, "observations": {"sub_goals": {"r1": True}}},
    )
    # Outside session without log_key (failed).
    s_fail = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        sandbox_token="tok",
        last_seen_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
        task=sc_b,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(minutes=4),
        reward=0.0,
        grading={"graded": True, "observations": {"sub_goals": {"r1": False}}},
    )
    # Hosted execution without CallLogEntry.
    _, execs = _create_hosted_run(lock, scenario_keys=[sc_a])
    ex = execs[0]
    _attach_receipt(ex, passed=True, sub_goals=[{"name": "r1", "held": True}])

    # Evaluation session even with split=TRAIN must NEVER leak.
    evaluation = RlEvaluation.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        test_tasks=1,
        trials=1,
    )
    eval_train_leak = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        test_evaluation=evaluation,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
        finished_at=now,
        reward=0.0,
        grading={
            "graded": True,
            "observations": {
                "sub_goals": {"secret_eval_rule": False},
                "sub_goal_reasons": {"secret_eval_rule": "EVAL LEAK"},
            },
        },
        log_key="rl-logs/eval-leak.jsonl",
    )

    # No log kept -> 404 log_not_kept for both outside and hosted attempts.
    for ref in (f"s_{s_pass.id}", f"e_{ex.call_execution_id}"):
        det = client.get(f"{base}/attempts/{ref}/")
        assert det.status_code == 200
        det_body = det.json()
        assert set(det_body.keys()) == {
            "attempt_ref",
            "kind",
            "scenario",
            "title",
            "result",
            "reward",
            "reward_version",
            "weighted_reward",
            "weighted_reward_definition",
            "credits",
            "round",
            "checkpoint",
            "run_ref",
            "rules",
            "replay",
            "not_scored_reason",
            "has_log",
            "harness",
        }
        assert det_body["has_log"] is False

        log_res = client.get(f"{base}/attempts/{ref}/log/")
        assert log_res.status_code == 404
        assert log_res.json()["error"] == "log_not_kept"

    # Evaluation session with split=TRAIN is excluded everywhere.
    assert client.get(f"{base}/attempts/s_{eval_train_leak.id}/").status_code == 404
    assert client.get(f"{base}/attempts/s_{eval_train_leak.id}/log/").status_code == 404
    pr = client.get(f"{base}/pass-rules/").json()["results"]
    assert "secret_eval_rule" not in {r["rule"] for r in pr}

    # attempts/ response shape + scenario/result/pagination filters.
    all_att = client.get(f"{base}/attempts/")
    assert all_att.status_code == 200
    all_body = all_att.json()
    assert all_body["count"] == 3
    for row in all_body["results"]:
        assert set(row.keys()) == {
            "attempt_ref",
            "kind",
            "number",
            "round",
            "checkpoint",
            "scenario",
            "title",
            "result",
            "reward",
            "weighted_reward",
            "weighted_reward_definition",
            "status",
            "not_scored_reason",
            "steps",
            "credits",
            "opened_at",
            "finished_at",
            "harness",
        }
        assert row["attempt_ref"] != f"s_{eval_train_leak.id}"

    by_sc = client.get(f"{base}/attempts/?scenario={sc_b}")
    assert [r["attempt_ref"] for r in by_sc.json()["results"]] == [f"s_{s_fail.id}"]

    by_res = client.get(f"{base}/attempts/?result=failed")
    assert [r["attempt_ref"] for r in by_res.json()["results"]] == [f"s_{s_fail.id}"]

    paged = client.get(f"{base}/attempts/?page=2&page_size=2")
    assert paged.status_code == 200
    assert paged.json()["count"] == 3
    assert paged.json()["page"] == 2
    assert paged.json()["page_size"] == 2
    assert len(paged.json()["results"]) == 1


def test_labelled_run_logs_and_scenarios_checkpoint_filters(
    lock, user, workspace, monkeypatch
):
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    environment = lock.environment
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{environment.id}"
    train_keys = [
        k
        for k, v in locked_version_splits(lock.id).splits.items()
        if v == TaskSplit.TRAIN
    ]
    sc_a, sc_b = train_keys[0], train_keys[1]
    now = timezone.now()

    tr = RlTrainingRun.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        environment=environment,
        target_key=f"env:{environment.id}",
        name="run-logs-test",
        trains=RlTrainingRun.Trains.MODEL,
    )
    s_tr = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        training_run=tr,
        round=1,
        checkpoint="ckpt-2",
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
        finished_at=now,
        reward=1.0,
        grading={"graded": True, "observations": {"sub_goals": {"r1": True}}},
        log_key=f"rl-logs/{workspace.organization_id}/tr_log.jsonl",
        log_error_count=1,
    )
    RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task=sc_b,
        split=TaskSplit.TRAIN,
        finished_at=now,
        reward=0.0,
        grading={"graded": True, "observations": {"sub_goals": {"r1": False}}},
        log_key=f"rl-logs/{workspace.organization_id}/untagged_log.jsonl",
    )

    log_payload = (
        json.dumps({"at": "2026-12-10T00:00:00Z", "level": "error", "text": "err1"})
        + "\n"
        + json.dumps({"at": "2026-12-10T00:00:01Z", "level": "info", "text": "ok"})
        + "\n"
    ).encode()
    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client",
        lambda: _FakeLogStorage(log_payload),
    )

    # scenarios/ filtered by ?run=tr_ and ?checkpoint=
    sc_tr = client.get(f"{base}/scenarios/?run=tr_{tr.id}&checkpoint=ckpt-2")
    assert sc_tr.status_code == 200
    by_key = {r["scenario"]: r for r in sc_tr.json()["results"]}
    assert by_key[sc_a]["attempts"] == 1
    assert by_key[sc_a]["passed"] == 1
    assert by_key[sc_b]["attempts"] == 0

    # runs/tr_<id>/logs/ includes only s_tr and counts errors.
    tr_logs = client.get(f"{base}/runs/tr_{tr.id}/logs/")
    assert tr_logs.status_code == 200
    assert tr_logs.json()["count"] == 1
    row = tr_logs.json()["results"][0]
    assert set(row.keys()) == {
        "attempt_ref",
        "scenario",
        "result",
        "errors",
        "finished_at",
    }
    assert row["attempt_ref"] == f"s_{s_tr.id}"
    assert row["errors"] == 1


def test_ready_suite_all_endpoints_isolation_and_leak_prevention(
    user, workspace, monkeypatch
):
    from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease
    from simulate.services import harness_releases

    archives = {
        "ready/env": b"env archive",
        "ready/suite": b"suite archive",
    }
    monkeypatch.setattr(harness_releases, "_download", archives.__getitem__)

    env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "a" * 64,
        name="ready-ui-env",
        object_key="ready/env",
        manifest={},
    )
    suite_rel = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "b" * 64,
        name="ready-ui-suite",
        environment=env_rel,
        object_key="ready/suite",
        manifest={
            "scenarios": [
                {
                    "key": f"rt-{i:02d}",
                    "name": f"Ready Title {i:02d}",
                    "use_case": "support",
                    "origin": "authored",
                    "path": f"scenarios/rt-{i:02d}",
                }
                for i in range(20)
            ]
        },
    )
    HarnessEnvironmentRelease.no_workspace_objects.filter(id=env_rel.id).update(
        organization=None
    )
    HarnessSuiteRelease.no_workspace_objects.filter(id=suite_rel.id).update(
        organization=None
    )
    suite_rel.refresh_from_db()

    roster = rl_sessions.release_roster(suite_rel)
    train_keys = [k for k, v in roster.items() if v == TaskSplit.TRAIN]
    test_keys = [k for k, v in roster.items() if v == TaskSplit.TEST]
    assert len(train_keys) >= 2 and len(test_keys) >= 1
    sc_a, sc_b = train_keys[0], train_keys[1]
    sc_test = test_keys[0]

    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/ready/{suite_rel.id}"

    # 1. Empty ready suite across all endpoints.
    sup = client.get(f"{base}/support/")
    assert sup.status_code == 200
    sup_body = sup.json()
    assert sup_body["locked"] is True
    assert sup_body["outside_agent"]["supported"] is True
    assert sup_body["hosted_agent"]["supported"] is False
    assert sup_body["hosted_agent"]["reason_code"] == "policy_agent_not_source"
    assert sup_body["held_out"]["available"] is True

    empty_sc = client.get(f"{base}/scenarios/")
    assert empty_sc.status_code == 200
    assert empty_sc.json()["count"] == len(train_keys)
    assert client.get(f"{base}/pass-rules/").json() == {"results": []}
    assert client.get(f"{base}/attempts/").json()["count"] == 0
    assert client.get(f"{base}/runs/untagged/logs/").json()["count"] == 0

    # 2. Populate untagged, labelled (with previous run), no-log, and leak sessions.
    now = timezone.now()
    prev_tr = RlTrainingRun.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        suite_release=suite_rel,
        target_key=f"ready:{suite_rel.id}",
        name="ready-prev",
        trains=RlTrainingRun.Trains.MODEL,
    )
    RlTrainingRun.no_workspace_objects.filter(id=prev_tr.id).update(
        created_at=now - timedelta(hours=2)
    )
    tr = RlTrainingRun.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        suite_release=suite_rel,
        target_key=f"ready:{suite_rel.id}",
        name="ready-curr",
        trains=RlTrainingRun.Trains.MODEL,
    )

    RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        suite_release=suite_rel,
        training_run=prev_tr,
        round=1,
        checkpoint="ckpt-0",
        sandbox_token="tok",
        last_seen_at=now - timedelta(hours=2),
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(hours=2),
        reward=0.0,
        grading={"graded": True, "observations": {"sub_goals": {"r_ready": False}}},
    )
    s_tr = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        suite_release=suite_rel,
        training_run=tr,
        round=2,
        checkpoint="ckpt-1",
        sandbox_token="tok",
        last_seen_at=now - timedelta(minutes=10),
        expires_at=now + timedelta(hours=1),
        task=sc_a,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(minutes=9),
        reward=1.0,
        grading={"graded": True, "observations": {"sub_goals": {"r_ready": True}}},
        first_message="Hi",
        speech_tool="say",
        moves=[
            {"tool": "say", "arguments": {"message": "Hello"}, "ok": True, "output": ""}
        ],
        log_key=f"rl-logs/{workspace.organization_id}/ready_tr.jsonl",
        log_error_count=1,
    )
    s_untagged_nolog = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        suite_release=suite_rel,
        sandbox_token="tok",
        last_seen_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
        task=sc_b,
        split=TaskSplit.TRAIN,
        finished_at=now - timedelta(minutes=4),
        reward=0.0,
        grading={
            "graded": True,
            "observations": {
                "sub_goals": {"r_ready": False},
                "sub_goal_reasons": {"r_ready": "Ready fail"},
            },
        },
    )
    evaluation = RlEvaluation.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        suite_release=suite_rel,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        test_tasks=1,
        trials=1,
    )
    s_leak = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        suite_release=suite_rel,
        test_evaluation=evaluation,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task=sc_test,
        split=TaskSplit.TEST,
        finished_at=now,
        reward=0.0,
        grading={
            "graded": True,
            "observations": {"sub_goals": {"secret_ready_rule": False}},
        },
        log_key="rl-logs/ready_leak.jsonl",
    )

    log_payload = (
        json.dumps({"at": "2026-12-10T00:00:00Z", "level": "error", "text": "boom"})
        + "\n"
    ).encode()
    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client",
        lambda: _FakeLogStorage(log_payload),
    )

    # scenarios/ shows manifest title & category and excludes test split.
    sc_res = client.get(f"{base}/scenarios/")
    assert sc_res.status_code == 200
    sc_rows = {r["scenario"]: r for r in sc_res.json()["results"]}
    assert sc_test not in sc_rows
    assert sc_rows[sc_a]["category"] == "support"
    assert sc_rows[sc_a]["attempts"] == 2

    # pass-rules/ with ?run=tr_ excludes leak and omits change_vs_previous.
    pr_res = client.get(f"{base}/pass-rules/?run=tr_{tr.id}")
    assert pr_res.status_code == 200
    assert pr_res.json()["results"][0]["rule"] == "r_ready"
    assert pr_res.json()["results"][0]["pass_rate"] == 1.0
    assert "change_vs_previous" not in pr_res.json()["results"][0]

    # attempts/ with ?run=tr_&checkpoint= and ?run=untagged.
    tr_att = client.get(f"{base}/attempts/?run=tr_{tr.id}&checkpoint=ckpt-1")
    assert [r["attempt_ref"] for r in tr_att.json()["results"]] == [f"s_{s_tr.id}"]
    untagged_att = client.get(f"{base}/attempts/?run=untagged")
    assert [r["attempt_ref"] for r in untagged_att.json()["results"]] == [
        f"s_{s_untagged_nolog.id}"
    ]

    # attempts/<ref>/ and attempts/<ref>/log/ including log_not_kept & leak 404.
    det = client.get(f"{base}/attempts/s_{s_tr.id}/")
    assert det.status_code == 200
    assert det.json()["has_log"] is True
    assert det.json()["run_ref"] == f"tr_{tr.id}"
    assert client.get(f"{base}/attempts/s_{s_tr.id}/log/").status_code == 200

    nolog_res = client.get(f"{base}/attempts/s_{s_untagged_nolog.id}/log/")
    assert nolog_res.status_code == 404
    assert nolog_res.json()["error"] == "log_not_kept"

    assert client.get(f"{base}/attempts/s_{s_leak.id}/").status_code == 404
    assert client.get(f"{base}/attempts/s_{s_leak.id}/log/").status_code == 404

    # runs/tr_<id>/logs/ and hr_<uuid> 404 on ready suite.
    tr_logs = client.get(f"{base}/runs/tr_{tr.id}/logs/")
    assert tr_logs.status_code == 200
    assert [r["attempt_ref"] for r in tr_logs.json()["results"]] == [f"s_{s_tr.id}"]
    assert client.get(f"{base}/runs/hr_{uuid.uuid4()}/logs/").status_code == 404

    # 3. Cross-organization isolation on the same ready suite.
    other_client = _other_org_client("Ready Other Org")
    assert other_client.get(f"{base}/attempts/").json()["count"] == 0
    assert other_client.get(f"{base}/pass-rules/").json() == {"results": []}
    assert other_client.get(f"{base}/runs/untagged/logs/").json()["count"] == 0
    assert other_client.get(f"{base}/attempts/s_{s_tr.id}/").status_code == 404
    assert other_client.get(f"{base}/attempts/s_{s_tr.id}/log/").status_code == 404
    assert other_client.get(f"{base}/runs/tr_{tr.id}/logs/").status_code == 404


def test_hosted_failure_sentences_withheld_for_ready_derived_lock(
    lock, user, workspace
):
    from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "c" * 64,
        name="ready-derived-env",
        object_key="ready/derived-env",
        manifest={},
    )
    suite_rel = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "d" * 64,
        name="ready-derived-suite",
        environment=env_rel,
        object_key="ready/derived-suite",
        manifest={},
    )
    lock.ready_release = suite_rel
    lock.save(update_fields=["ready_release"])

    splits = locked_version_splits(lock.id).splits
    sc = next(k for k, v in splits.items() if v == TaskSplit.TRAIN)
    run, execs = _create_hosted_run(lock, scenario_keys=[sc])
    ex = execs[0]
    _attach_receipt(
        ex,
        passed=False,
        sub_goals=[{"name": "g1", "held": False, "reason": "Hidden catalogue detail"}],
    )

    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{lock.environment_id}"

    sc_res = client.get(f"{base}/scenarios/")
    assert sc_res.status_code == 200
    row = next(r for r in sc_res.json()["results"] if r["scenario"] == sc)
    assert row["most_common_failure"]["rule"] == "g1"
    assert row["most_common_failure"]["sentence"] is None

    rules_res = client.get(f"{base}/pass-rules/")
    assert rules_res.status_code == 200
    assert rules_res.json()["results"][0]["common_sentence"] is None

    detail_res = client.get(f"{base}/attempts/e_{ex.call_execution_id}/")
    assert detail_res.status_code == 200
    assert detail_res.json()["rules"][0]["sentence"] is None


def test_empty_roster_fails_closed_across_all_endpoints(
    lock, user, workspace, monkeypatch
):
    from simulate.services import rl_ui

    monkeypatch.setattr(rl_ui, "_train_scenario_keys", lambda _target: set())
    now = timezone.now()
    s = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task="ghost_task",
        split=TaskSplit.TRAIN,
        finished_at=now,
        reward=0.0,
        grading={"graded": True, "observations": {"sub_goals": {"g1": False}}},
        log_key=f"rl-logs/{workspace.organization_id}/ghost.jsonl",
    )
    run, execs = _create_hosted_run(lock, scenario_keys=["ghost_task"])
    ex = execs[0]
    _attach_receipt(ex, passed=False, sub_goals=[{"name": "g1", "held": False}])
    CallLogEntry.objects.create(
        call_execution=ex.call_execution,
        source=CallLogEntry.LogSource.CUSTOMER,
        logged_at=now,
        level=40,
        severity_text="ERROR",
        body="ghost log",
        payload={},
    )

    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{lock.environment_id}"

    assert client.get(f"{base}/scenarios/").json()["count"] == 0
    assert client.get(f"{base}/pass-rules/").json() == {"results": []}
    assert client.get(f"{base}/attempts/").json()["count"] == 0
    assert client.get(f"{base}/attempts/s_{s.id}/").status_code == 404
    assert client.get(f"{base}/attempts/e_{ex.call_execution_id}/").status_code == 404
    assert client.get(f"{base}/runs/untagged/logs/").json()["count"] == 0
    assert client.get(f"{base}/runs/hr_{run.id}/logs/").json()["count"] == 0


def test_attempt_log_and_run_logs_map_alk_tool_trace_rows(
    lock, user, workspace, monkeypatch
):
    from datetime import datetime

    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    splits = locked_version_splits(lock.id).splits
    train_key = next(k for k, v in splits.items() if v == TaskSplit.TRAIN)
    now = timezone.now()
    s = RlSession.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        locked_version=lock,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task=train_key,
        split=TaskSplit.TRAIN,
        finished_at=now,
        reward=0.0,
        grading={"graded": True, "passed": False},
        log_key=f"rl-logs/{workspace.organization_id}/alk-trace.jsonl",
        log_error_count=1,
    )
    log_payload = (
        json.dumps(
            {
                "name": "lookup_order",
                "ok": True,
                "at": 1733840000.0,
                "outcome": "committed",
            }
        )
        + "\n"
        + json.dumps(
            {
                "name": "cancel_order",
                "ok": False,
                "error": "order not found",
                "at": 1733840001.5,
                "outcome": "refused",
            }
        )
        + "\n"
    ).encode()
    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client",
        lambda: _FakeLogStorage(log_payload),
    )

    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{lock.environment_id}"

    log_res = client.get(f"{base}/attempts/s_{s.id}/log/")
    assert log_res.status_code == 200
    assert log_res.json() == {
        "lines": [
            {
                "at": datetime.fromtimestamp(1733840000.0, tz=UTC).isoformat(),
                "level": "info",
                "text": "lookup_order (ok)",
            },
            {
                "at": datetime.fromtimestamp(1733840001.5, tz=UTC).isoformat(),
                "level": "error",
                "text": "cancel_order: order not found",
            },
        ],
        "truncated": False,
    }

    run_logs_res = client.get(f"{base}/runs/untagged/logs/")
    assert run_logs_res.status_code == 200
    assert run_logs_res.json()["count"] == 1
    assert run_logs_res.json()["results"][0]["errors"] == 1


def test_rl_ui_sessions_do_not_n_plus_one_on_grading(lock, user, workspace):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    splits = locked_version_splits(lock.id).splits
    train_key = next(k for k, v in splits.items() if v == TaskSplit.TRAIN)
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{lock.environment_id}"

    def _make_session(idx: int) -> None:
        now = timezone.now()
        RlSession.no_workspace_objects.create(
            organization=workspace.organization,
            workspace=workspace,
            locked_version=lock,
            sandbox_token=f"tok-{idx}",
            last_seen_at=now,
            expires_at=now + timedelta(hours=1),
            task=train_key,
            split=TaskSplit.TRAIN,
            finished_at=now,
            reward=1.0,
            grading={"graded": True, "passed": True},
            log_key=f"rl-logs/{workspace.organization_id}/s-{idx}.jsonl",
            log_error_count=0,
        )

    _make_session(1)
    # Warm up per-lock/org caches before measuring query counts.
    assert client.get(f"{base}/runs/").status_code == 200
    with CaptureQueriesContext(connection) as q_runs_1:
        assert client.get(f"{base}/runs/").status_code == 200
    assert client.get(f"{base}/attempts/").status_code == 200
    assert client.get(f"{base}/runs/untagged/logs/").status_code == 200

    for idx in range(2, 6):
        _make_session(idx)

    with CaptureQueriesContext(connection) as q_runs_5:
        assert client.get(f"{base}/runs/").status_code == 200
    with CaptureQueriesContext(connection) as q_att_5:
        assert client.get(f"{base}/attempts/").status_code == 200
    with CaptureQueriesContext(connection) as q_logs_5:
        assert client.get(f"{base}/runs/untagged/logs/").status_code == 200

    assert len(q_runs_5) == len(q_runs_1)
    for queries in (q_runs_5, q_att_5, q_logs_5):
        lazy_grading = [
            q["sql"]
            for q in queries
            if '"simulate_rlsession"."grading"' in q["sql"]
            and 'WHERE "simulate_rlsession"."id" =' in q["sql"]
        ]
        assert lazy_grading == []


def test_outside_replay_reads_moves_stored_as_json_text():
    from simulate.services.rl_ui import _outside_replay

    session = SimpleNamespace(
        first_message="Where is my order?",
        speech_tool="say",
        moves=[
            {
                "tool": "lookup_order",
                "arguments": json.dumps({"order_id": "A1"}),
                "ok": True,
                "output": json.dumps({"status": "shipped"}),
            },
            {
                "tool": "say",
                "arguments": json.dumps({"message": "It has shipped."}),
                "ok": True,
                "output": json.dumps(
                    {"result": None, "customer": "Thanks!", "conversation_ended": False}
                ),
            },
            {
                "tool": "say",
                "arguments": "not json",
                "ok": True,
                "output": "plain reply",
            },
            {
                "tool": "say",
                "arguments": "{}",
                "ok": True,
                "output": json.dumps({"note": "x"}),
            },
        ],
    )
    replay = _outside_replay(session)
    assert replay[0] == {"role": "customer", "text": "Where is my order?"}
    assert replay[1]["role"] == "tool"
    assert replay[1]["arguments"] == {"order_id": "A1"}
    assert replay[1]["output"] == {"status": "shipped"}
    assert replay[2] == {"role": "agent", "text": "It has shipped."}
    assert replay[3] == {"role": "customer", "text": "Thanks!"}
    assert replay[4] == {"role": "customer", "text": "plain reply"}
    assert replay[5] == {"role": "customer", "text": json.dumps({"note": "x"})}
    assert len(replay) == 6


def _pathb_event(
    attempt,
    sequence: int,
    payload: dict,
    *,
    event_type: str = "log",
    stage: str = "executing",
):
    from simulate.models import HostedHarnessEvent

    return HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"ev-{uuid.uuid4().hex[:12]}",
        attempt=attempt,
        sequence=sequence,
        stage=stage,
        event_type=event_type,
        payload=payload,
        digest="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
        emitted_at=timezone.now(),
    )


def _two_trial_pathb_run(lock):
    from simulate.models import HostedHarnessAttempt
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    splits = locked_version_splits(lock.id).splits
    train_keys = [k for k, v in splits.items() if v == TaskSplit.TRAIN]
    assert len(train_keys) >= 2
    run, execs = _create_hosted_run(lock, scenario_keys=train_keys[:2])
    for ex in execs:
        _attach_receipt(ex, passed=True, sub_goals=[{"name": "g1", "held": True}])
    attempt = HostedHarnessAttempt.no_workspace_objects.get(job=run, attempt_number=1)
    return run, execs, attempt


def test_pathb_attempt_log_reports_truncated_when_the_reader_cuts_lines(
    lock, user, workspace, monkeypatch
):
    import functools

    from simulate.services import sandbox_logs

    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{lock.environment.id}"
    _run, execs, attempt = _two_trial_pathb_run(lock)
    ex = execs[0]
    for seq in range(1, 4):
        _pathb_event(
            attempt,
            seq,
            {"message": f"line {seq}", "level": "info", "trial_key": ex.execution_key},
        )
    monkeypatch.setattr(
        sandbox_logs,
        "SandboxLogFilters",
        functools.partial(sandbox_logs.SandboxLogFilters, limit=2),
    )

    res = client.get(f"{base}/attempts/e_{ex.call_execution_id}/log/")

    assert res.status_code == 200
    assert len(res.json()["lines"]) == 2
    assert res.json()["truncated"] is True


def _entry_messages(logs: dict) -> list[str]:
    return [str(e.get("message") or "") for s in logs["steps"] for e in s["entries"]]


def test_pathb_live_job_log_default_window_reports_the_whole_run(lock):
    from simulate.services.sandbox_logs import (
        SandboxLogFilters,
        build_job_sandbox_logs,
    )

    run, execs, attempt = _two_trial_pathb_run(lock)
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.RUNNING
    )
    run.refresh_from_db()
    key = execs[0].execution_key
    _pathb_event(
        attempt, 1, {"message": "early boom", "level": "error", "trial_key": key}
    )
    for seq in range(2, 7):
        _pathb_event(
            attempt, seq, {"message": f"line {seq}", "level": "info", "trial_key": key}
        )

    logs = build_job_sandbox_logs(run, filters=SandboxLogFilters(limit=2))

    assert logs["live"] is True
    assert logs["returned_entries"] == 2
    assert logs["total_entries"] >= 6
    assert logs["truncated"] is True
    assert logs["next_cursor"] == 2
    assert logs["error_count"] >= 1

    tail = build_job_sandbox_logs(run, filters=SandboxLogFilters(limit=2, tail=True))

    assert "line 6" in " ".join(_entry_messages(tail))
    assert tail["returned_entries"] == 2
    assert tail["truncated"] is True


def test_pathb_trial_log_keeps_target_trial_when_a_sibling_floods_newer_events(lock):
    from simulate.services.sandbox_logs import (
        SandboxLogFilters,
        build_trial_sandbox_logs,
    )

    _run, execs, attempt = _two_trial_pathb_run(lock)
    target, sibling = execs
    for seq in range(1, 4):
        _pathb_event(
            attempt,
            seq,
            {
                "message": f"target {seq}",
                "level": "info",
                "trial_key": target.execution_key,
            },
        )
    for seq in range(4, 10):
        _pathb_event(
            attempt,
            seq,
            {
                "message": f"sibling {seq}",
                "level": "info",
                "trial_key": sibling.execution_key,
            },
        )
    call = CallExecution.objects.get(id=target.call_execution_id)

    tail = build_trial_sandbox_logs(call, filters=SandboxLogFilters(limit=2, tail=True))
    tail_text = " ".join(_entry_messages(tail))
    assert tail["available"] is True
    assert "target 3" in tail_text
    assert "sibling" not in tail_text
    assert tail["truncated"] is True

    forward = build_trial_sandbox_logs(
        call, filters=SandboxLogFilters(limit=2, after_sequence=0)
    )
    forward_text = " ".join(_entry_messages(forward))
    assert forward["available"] is True
    assert "target 1" in forward_text
    assert "sibling" not in forward_text
    assert forward["truncated"] is True


def test_pathb_call_error_alone_gives_has_log_and_one_error_line(lock, user, workspace):
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{lock.environment.id}"
    _run, execs, _attempt = _two_trial_pathb_run(lock)
    ex = execs[0]
    CallExecution.objects.filter(id=ex.call_execution_id).update(
        error_message="Agent process exited before the first turn"
    )

    detail = client.get(f"{base}/attempts/e_{ex.call_execution_id}/")
    log_res = client.get(f"{base}/attempts/e_{ex.call_execution_id}/log/")

    assert detail.json()["has_log"] is True
    assert log_res.status_code == 200
    lines = log_res.json()["lines"]
    assert [ln["level"] for ln in lines] == ["error"]
    assert "exited before the first turn" in lines[0]["text"]


def test_pathb_expired_trial_with_a_call_error_has_no_log_link(lock, user, workspace):
    from simulate.models import HostedHarnessAttempt
    from simulate.services import sandbox_logs

    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{lock.environment.id}"
    _run, execs, attempt = _two_trial_pathb_run(lock)
    ex = execs[0]
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        diagnostics_captured_at=timezone.now()
        - timedelta(days=sandbox_logs.DEFAULT_KEPT_DAYS + 1)
    )
    CallExecution.objects.filter(id=ex.call_execution_id).update(
        status=CallExecution.CallStatus.COMPLETED,
        error_message="Agent process exited before the first turn",
    )

    detail = client.get(f"{base}/attempts/e_{ex.call_execution_id}/")
    log_res = client.get(f"{base}/attempts/e_{ex.call_execution_id}/log/")

    assert detail.json()["has_log"] is False
    assert log_res.status_code == 404
    assert log_res.json()["error"] == "log_not_kept"


def test_pathb_run_list_counts_match_the_trial_log_reader(lock, user, workspace):
    from simulate.services import sandbox_logs

    run, execs, attempt = _two_trial_pathb_run(lock)
    first, second = execs
    events = [
        (
            {
                "message": "turn ok",
                "level": "info",
                "execution_key": first.execution_key,
            },
            "log",
        ),
        (
            {"message": "", "level": "error", "execution_key": first.execution_key},
            "log",
        ),
        (
            {
                "message": "only severity",
                "severity": "error",
                "execution_key": first.execution_key,
            },
            "log",
        ),
        (
            {"message": f"world for {first.execution_key} restarted", "level": "error"},
            "log",
        ),
        ({"world": "w0", "execution_key": first.execution_key}, "world_unhealthy"),
        (
            {
                "message": "second ok",
                "level": "info",
                "execution_key": second.execution_key,
            },
            "log",
        ),
    ]
    for seq, (payload, event_type) in enumerate(events, start=1):
        _pathb_event(attempt, seq, payload, event_type=event_type)
    CallExecution.objects.filter(id=second.call_execution_id).update(
        error_message="Second trial crashed"
    )
    reloaded = list(
        HostedHarnessExecution.no_workspace_objects.filter(
            id__in=[e.id for e in execs]
        ).select_related("source_scenario", "call_execution")
    )

    counts = sandbox_logs.count_trial_event_lines(reloaded)

    for ex in reloaded:
        trial = sandbox_logs.build_trial_sandbox_logs(ex.call_execution)
        entries = [e for step in trial["steps"] for e in step["entries"]]
        assert counts[ex.call_execution_id].lines == len(entries)
        assert counts[ex.call_execution_id].errors == sum(
            1 for e in entries if e["level"] == "error"
        )
    assert counts[first.call_execution_id] == sandbox_logs.TrialEventCounts(
        lines=4, errors=2
    )
    assert counts[second.call_execution_id] == sandbox_logs.TrialEventCounts(
        lines=2, errors=1
    )


def test_pathb_run_list_leaves_out_expired_trials(lock, user, workspace):
    from simulate.models import HostedHarnessAttempt
    from simulate.services import sandbox_logs

    _run, execs, attempt = _two_trial_pathb_run(lock)
    ex = execs[0]
    _pathb_event(
        attempt,
        1,
        {"message": "old line", "level": "error", "execution_key": ex.execution_key},
    )
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        diagnostics_captured_at=timezone.now()
        - timedelta(days=sandbox_logs.DEFAULT_KEPT_DAYS + 1)
    )
    CallExecution.objects.filter(id=ex.call_execution_id).update(
        status=CallExecution.CallStatus.COMPLETED
    )
    reloaded = HostedHarnessExecution.no_workspace_objects.select_related(
        "source_scenario", "call_execution"
    ).get(id=ex.id)

    assert sandbox_logs.count_trial_event_lines([reloaded]) == {}
    assert (
        sandbox_logs.build_trial_sandbox_logs(reloaded.call_execution)["available"]
        is False
    )


def test_held_out_start_refuses_a_failed_hosted_run_like_a_cancelled_one(
    lock, user, workspace
):
    client = _user_client(workspace, user)
    base = f"/simulate/api/rl-ui/{lock.environment.id}"
    run, _execs, _attempt = _two_trial_pathb_run(lock)
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.FAILED
    )

    resp = client.post(
        f"{base}/held-out/",
        data=json.dumps(
            {
                "checkpoint": "ckpt-1",
                "trains": "agent",
                "trials": 1,
                "run_ref": f"hr_{run.id}",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": "sk-test",
                },
            }
        ),
        content_type="application/json",
    )

    assert resp.status_code == 409
    assert resp.json()["error"] == "run_cancelled"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1}', {"a": 1}),
        ("[1, 2]", [1, 2]),
        ("null", "null"),
        ("true", "true"),
        ("1e3", "1e3"),
        ("plain text", "plain text"),
        ({"already": "parsed"}, {"already": "parsed"}),
    ],
)
def test_json_value_reads_back_objects_and_lists_only(raw, expected):
    from simulate.services.rl_ui import _json_value

    assert _json_value(raw) == expected


def test_outside_replay_skips_an_empty_customer_line_and_keeps_plain_null():
    from simulate.services.rl_ui import _outside_replay

    session = SimpleNamespace(
        first_message="",
        speech_tool="say",
        moves=[
            {
                "tool": "say",
                "arguments": json.dumps({"message": "Goodbye."}),
                "ok": True,
                "output": json.dumps(
                    {"result": None, "customer": None, "conversation_ended": True}
                ),
            },
            {
                "tool": "say",
                "arguments": json.dumps({"message": "Anything else?"}),
                "ok": True,
                "output": json.dumps({"result": None, "customer": ""}),
            },
            {"tool": "say", "arguments": "{}", "ok": True, "output": "null"},
        ],
    )

    replay = _outside_replay(session)

    assert replay == [
        {"role": "agent", "text": "Goodbye."},
        {"role": "agent", "text": "Anything else?"},
        {"role": "customer", "text": "null"},
    ]
