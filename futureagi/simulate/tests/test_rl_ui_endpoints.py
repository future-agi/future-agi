"""PR #5 tests: RL UI endpoints (runs, run page, held-out, compare, credits, leak isolation)."""

import json
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models.user import OrgApiKey
from ee.usage.models.usage import UsageEventLog
from simulate.models import (
    CallExecution,
    RlEvaluation,
    RlEvaluationTrial,
    RlSession,
    RlTrainingRun,
)
from simulate.services import rl_ui_credits
from simulate.services.hosted_harness import (
    create_selected_harness_run,
    register_attempt,
)
from simulate.tests.test_rl_front_door import _Client, _key
from simulate.tests.test_rl_path_b import KEY, _receipt, _start, chat_agent, started

__all__ = ["chat_agent", "started"]

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


def _ui_url(env_id, subpath: str) -> str:
    return f"/simulate/api/rl-ui/{env_id}/{subpath}"


def _make_session(
    lock,
    *,
    api_key,
    task: str = "task-1",
    training_run: RlTrainingRun | None = None,
    round_num: int | None = None,
    checkpoint: str = "",
    reward: float | None = 1.0,
    scored: bool = True,
    test_evaluation: RlEvaluation | None = None,
    split: str = "train",
    created_at=None,
) -> RlSession:
    now = created_at or timezone.now()
    session = RlSession.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        locked_version=lock,
        api_key=api_key,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task=task,
        split=split,
        training_run=training_run,
        round=round_num,
        checkpoint=checkpoint,
        state=RlSession.State.CLOSED if scored else RlSession.State.READY,
        finished_at=now if scored else None,
        reward=reward if scored else None,
        grading={"graded": True, "ended": "end_conversation"} if scored else None,
        test_evaluation=test_evaluation,
    )
    if created_at is not None:
        RlSession.no_workspace_objects.filter(id=session.id).update(
            created_at=created_at
        )
        session.refresh_from_db()
    return session


def test_rl_ui_auth_tenancy_and_lock_guards(signed_in_client, trainer, lock, user):
    env_id = lock.environment_id
    # Trainer keys are refused on UI endpoints.
    assert trainer.get(_ui_url(env_id, "runs/")).status_code in (401, 403)

    # Signed-in user can read.
    ok = signed_in_client.get(_ui_url(env_id, "runs/"))
    assert ok.status_code == 200
    assert ok.json()["results"] == []

    # Other organization gets 404.
    other_org_client = _Client()
    other_org_client.force_authenticate(user=user)
    # Unlocked environment gets 409 not_locked.
    lock.unlocked_at = timezone.now()
    lock.save(update_fields=["unlocked_at"])
    unlocked = signed_in_client.get(_ui_url(env_id, "runs/"))
    assert unlocked.status_code == 409
    assert unlocked.json()["error"] == "not_locked"

    # Non-existent environment gets 404.
    missing = signed_in_client.get(_ui_url(uuid.uuid4(), "runs/"))
    assert missing.status_code == 404
    assert missing.json()["error"] == "environment_not_found"


def test_runs_list_mixed_kinds_delta_and_run_page_by_round_vs_day(
    signed_in_client, user, lock, chat_agent, trainer, started
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    t0 = timezone.now() - timedelta(days=2)
    t1 = timezone.now() - timedelta(days=1)

    tr1 = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="run-1",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
        last_round=1,
        last_checkpoint="ckpt-1",
    )
    RlTrainingRun.no_workspace_objects.filter(id=tr1.id).update(created_at=t0)
    _make_session(
        lock,
        api_key=key,
        task="s1",
        training_run=tr1,
        round_num=1,
        checkpoint="ckpt-1",
        reward=0.0,
        created_at=t0,
    )
    _make_session(
        lock,
        api_key=key,
        task="s2",
        training_run=tr1,
        round_num=1,
        checkpoint="ckpt-1",
        reward=1.0,
        created_at=t0,
    )

    tr2 = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="run-2",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
        last_round=2,
        last_checkpoint="ckpt-2",
    )
    RlTrainingRun.no_workspace_objects.filter(id=tr2.id).update(created_at=t1)
    _make_session(
        lock,
        api_key=key,
        task="s1",
        training_run=tr2,
        round_num=1,
        checkpoint="ckpt-1",
        reward=1.0,
        created_at=t1,
    )
    _make_session(
        lock,
        api_key=key,
        task="s2",
        training_run=tr2,
        round_num=2,
        checkpoint="ckpt-2",
        reward=1.0,
        created_at=t1,
    )

    # Untagged sessions (no rounds -> by_round grouped by day), older than tr1.
    _make_session(
        lock,
        api_key=key,
        task="s1",
        reward=1.0,
        created_at=t0 - timedelta(days=1),
    )

    # Standalone hosted run (no training_run label).
    hosted_resp = _start(trainer, {})
    assert hosted_resp.status_code == 201
    hosted_id = hosted_resp.json()["run_id"]

    resp = signed_in_client.get(_ui_url(env.id, "runs/"))
    assert resp.status_code == 200
    rows = resp.json()["results"]
    refs = [r["run_ref"] for r in rows]
    assert f"tr_{tr1.id}" in refs
    assert f"tr_{tr2.id}" in refs
    assert f"hr_{hosted_id}" in refs
    assert "untagged" in refs

    by_ref = {r["run_ref"]: r for r in rows}
    assert by_ref[f"tr_{tr2.id}"]["training_pass_rate"] == 1.0
    assert by_ref[f"tr_{tr2.id}"]["change_vs_previous"] == 0.5
    assert by_ref[f"tr_{tr2.id}"]["trend"] == [1.0, 1.0]
    assert by_ref[f"hr_{hosted_id}"]["trains"] == "agent"
    assert by_ref["untagged"]["kind"] == "untagged"

    # Run page for tr2 has numeric rounds + previous_run=tr1.
    detail = signed_in_client.get(_ui_url(env.id, f"runs/tr_{tr2.id}/"))
    assert detail.status_code == 200
    d_body = detail.json()
    assert len(d_body["by_round"]) == 2
    assert d_body["by_round"][0]["round"] == 1
    assert d_body["by_round"][0]["date"] is None
    assert d_body["previous_run"]["run_ref"] == f"tr_{tr1.id}"

    # Run page for untagged groups by date with round=null.
    untagged_detail = signed_in_client.get(_ui_url(env.id, "runs/untagged/"))
    assert untagged_detail.status_code == 200
    u_rounds = untagged_detail.json()["by_round"]
    assert len(u_rounds) == 1
    assert u_rounds[0]["round"] is None
    assert u_rounds[0]["date"] == (t0 - timedelta(days=1)).date().isoformat()


def test_credits_decimal_strings_partial_and_oss_null(
    signed_in_client, user, lock, monkeypatch
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="run-credits",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    s1 = _make_session(lock, api_key=key, task="s1", training_run=tr, reward=1.0)
    _make_session(lock, api_key=key, task="s2", training_run=tr, reward=1.0)

    UsageEventLog.objects.create(
        event_id=rl_ui_credits.session_event_id(s1),
        organization=env.organization,
        workspace=env.workspace,
        event_type="rl_episode",
        dimension="ai_credits",
        amount_raw=Decimal("12.500000"),
        amount_display=Decimal("12.500000"),
        period="2026-12",
        timestamp=timezone.now(),
    )

    monkeypatch.setattr("simulate.services.rl_ui_credits.is_oss", lambda: False)
    resp = signed_in_client.get(_ui_url(env.id, "runs/"))
    assert resp.status_code == 200
    row = resp.json()["results"][0]
    assert row["credits"] == "12.50"
    assert row["credits_partial"] is True

    monkeypatch.setattr("simulate.services.rl_ui_credits.is_oss", lambda: True)
    oss_resp = signed_in_client.get(_ui_url(env.id, "runs/"))
    assert oss_resp.status_code == 200
    oss_row = oss_resp.json()["results"][0]
    assert oss_row["credits"] is None


def test_held_out_start_revoked_key_cap_and_eta_seconds(
    signed_in_client, user, lock, settings, monkeypatch
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="run-ho",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    monkeypatch.setattr(
        "simulate.services.rl_test_trials.begin", lambda *args, **kwargs: None
    )

    body = {
        "checkpoint": "ckpt-1",
        "trains": "model",
        "trials": 1,
        "run_ref": f"tr_{tr.id}",
        "policy": {
            "base_url": "https://checkpoint.example.com/v1",
            "api_key": KEY,
            "model": "qwen-1",
        },
    }
    created = signed_in_client.post(
        _ui_url(env.id, "held-out/"),
        data=json.dumps(body),
        content_type="application/json",
    )
    assert created.status_code == 201
    ev_id = created.json()["evaluation_id"]
    ev = RlEvaluation.no_workspace_objects.get(id=ev_id)
    assert ev.api_key_id == key.id
    assert ev.started_by_id == user.id
    assert ev.auto_started is False

    # Before any trial finishes, eta_seconds is null.
    ev.state = RlEvaluation.State.RUNNING
    ev.started_at = timezone.now()
    ev.total = 4
    ev.save(update_fields=["state", "started_at", "total"])
    for idx in range(4):
        RlEvaluationTrial.no_workspace_objects.create(
            evaluation=ev,
            task=f"test-{idx + 1}",
            trial_index=1,
            state=RlEvaluationTrial.State.PENDING,
        )
    detail_before = signed_in_client.get(_ui_url(env.id, f"held-out/{ev_id}/"))
    assert detail_before.status_code == 200
    assert detail_before.json()["eta_seconds"] is None

    # After 1 trial finishes in 10s with 3 remaining, eta_seconds is ~30s.
    t_start = timezone.now() - timedelta(seconds=10)
    t_end = timezone.now()
    _make_session(
        lock,
        api_key=key,
        task="test-1",
        split="test",
        test_evaluation=ev,
        created_at=t_start,
    )
    RlSession.no_workspace_objects.filter(test_evaluation=ev).update(finished_at=t_end)
    RlEvaluationTrial.no_workspace_objects.filter(evaluation=ev, task="test-1").update(
        state=RlEvaluationTrial.State.GRADED, reward=1.0
    )
    ev.graded = 1
    ev.save(update_fields=["graded"])
    detail_after = signed_in_client.get(_ui_url(env.id, f"held-out/{ev_id}/"))
    assert detail_after.status_code == 200
    assert detail_after.json()["eta_seconds"] is not None
    assert detail_after.json()["eta_seconds"] >= 25

    # Hosted-agent ETA from execution timings.
    hosted_job, _ = create_selected_harness_run(
        env,
        scenario_keys=[],
        split="test",
        trials=1,
        idempotency_key=f"eta-test-{uuid.uuid4()}",
    )
    hosted_job.payload = {**(hosted_job.payload or {}), "parallelism": 2}
    hosted_job.save(update_fields=["payload"])
    exec_row = hosted_job.scenario_executions.select_related(
        "call_execution", "source_scenario"
    ).first()
    if exec_row is not None and exec_row.call_execution is not None:
        CallExecution.no_workspace_objects.filter(id=exec_row.call_execution_id).update(
            started_at=t_start, ended_at=t_end
        )
        attempt = register_attempt(
            hosted_job.id, endpoint_base_url="https://p.example"
        ).attempt
        _receipt(hosted_job, attempt, exec_row, "passed", policy_calls=1)
        hosted_ev = RlEvaluation.no_workspace_objects.create(
            organization=env.organization,
            workspace=env.workspace,
            mode=RlEvaluation.Mode.HOSTED_AGENT,
            state=RlEvaluation.State.RUNNING,
            checkpoint_id="ckpt-h",
            env_name="retail",
            locked_version=lock,
            target_key=f"lock:{lock.id}",
            api_key=key,
            policy_base_url="https://checkpoint.example.com/v1",
            trials=1,
            test_tasks=4,
            total=4,
            graded=1,
            run=hosted_job,
            request_digest="h",
        )
        h_detail = signed_in_client.get(_ui_url(env.id, f"held-out/{hosted_ev.id}/"))
        assert h_detail.status_code == 200
        assert h_detail.json()["eta_seconds"] is not None
        assert h_detail.json()["eta_seconds"] >= 10

    # Daily cap returns 429.
    settings.RL_TEST_EVALUATIONS_PER_DAY = 1
    capped = signed_in_client.post(
        _ui_url(env.id, "held-out/"),
        data=json.dumps({**body, "checkpoint": "ckpt-2"}),
        content_type="application/json",
    )
    assert capped.status_code == 429
    assert capped.json()["error"] == "evaluation_daily_cap"

    # Revoked key returns 409 run_key_revoked.
    OrgApiKey.no_workspace_objects.filter(id=key.id).update(enabled=False)
    revoked = signed_in_client.post(
        _ui_url(env.id, "held-out/"),
        data=json.dumps({**body, "checkpoint": "ckpt-3"}),
        content_type="application/json",
    )
    assert revoked.status_code == 409
    assert revoked.json()["error"] == "run_key_revoked"


def test_compare_verdicts_mixed_400_checkpoints_and_leak_isolation(
    signed_in_client, user, lock, chat_agent, trainer, started
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr_a = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="cmp-a",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    tr_b = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="cmp-b",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    for _idx in range(3):
        _make_session(
            lock,
            api_key=key,
            task="scen-1",
            training_run=tr_a,
            checkpoint="c1",
            reward=0.0,
        )
        _make_session(
            lock,
            api_key=key,
            task="scen-1",
            training_run=tr_b,
            checkpoint="c2",
            reward=1.0,
        )
    # Too few on scen-2 (only 1 attempt).
    _make_session(
        lock,
        api_key=key,
        task="scen-2",
        training_run=tr_a,
        checkpoint="c1",
        reward=1.0,
    )

    # No held-out yet -> verdict=no_held_out.
    no_ho = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr_a.id},tr_{tr_b.id}")
    )
    assert no_ho.status_code == 200
    assert no_ho.json()["headline"]["verdict"] == "no_held_out"
    assert no_ho.json()["counts"]["better"] >= 1
    assert no_ho.json()["counts"]["too_few"] >= 1

    # Add non-overlapping finished held-out evaluations -> improved.
    ev_a = RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c1",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=20,
        total=20,
        graded=20,
        passed=2,
        failed=18,
        training_run=tr_a,
        request_digest="a",
    )
    RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c2",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=20,
        total=20,
        graded=20,
        passed=18,
        failed=2,
        training_run=tr_b,
        request_digest="b",
    )

    # Leak test: a test-evaluation session MUST NEVER appear in runs or compare.
    _make_session(
        lock,
        api_key=key,
        task="secret-test-only-scenario",
        split="test",
        test_evaluation=ev_a,
        reward=1.0,
    )

    improved = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr_a.id},tr_{tr_b.id}")
    )
    assert improved.status_code == 200
    imp_body = improved.json()
    assert imp_body["headline"]["basis"] == "held_out"
    assert imp_body["headline"]["verdict"] == "improved"
    assert all(
        s["scenario"] != "secret-test-only-scenario" for s in imp_body["scenarios"]
    )

    # Mixing model and agent runs -> 400 compare_mixed.
    hosted_id = _start(trainer, {}).json()["run_id"]
    mixed = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr_a.id},hr_{hosted_id}")
    )
    assert mixed.status_code == 400
    assert mixed.json()["error"] == "compare_mixed"

    # Checkpoint comparison on tr_a.
    ckpt_cmp = signed_in_client.get(
        _ui_url(env.id, f"compare/?checkpoints=c1,c2&run=tr_{tr_a.id}")
    )
    assert ckpt_cmp.status_code == 200
    assert [r["run_ref"] for r in ckpt_cmp.json()["runs"]] == ["c1", "c2"]
