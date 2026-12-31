"""PR #5 tests: RL UI endpoints (runs, run page, held-out, compare, credits, leak isolation)."""

import json
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from operator import itemgetter

import pytest
from django.utils import timezone

from accounts.models import Organization, OrgApiKey, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.usage.models.usage import UsageEventLog
from simulate.models import (
    CallExecution,
    HostedHarnessJob,
    RlEvaluation,
    RlEvaluationTrial,
    RlSession,
    RlTrainingRun,
)
from simulate.services import rl_credits, rl_runs, rl_sessions
from simulate.services.harness_versioning import versions
from simulate.services.harness_versioning.locked_versions import lock_drift
from simulate.services.harness_versioning.versions import default_pair, move_default
from simulate.services.hosted_harness import (
    create_selected_harness_run,
    register_attempt,
)
from simulate.services.rl_ui_runs import _verdict
from simulate.tests.test_harness_locked_versions import _scenarios, _suite
from simulate.tests.test_rl_front_door import _key
from simulate.tests.test_rl_path_b import KEY, _receipt, _start, chat_agent, started
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import password_sign_in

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


def _held_out_result(lock, key, run, rewards, version) -> RlEvaluation:
    """A finished held-out result of ``run``: one test trial per reward, scored under
    ``version``."""
    env = lock.environment
    passed = int(sum(rewards))
    evaluation = RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="ckpt-1",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=len(rewards),
        total=len(rewards),
        graded=len(rewards),
        passed=passed,
        failed=len(rewards) - passed,
        training_run=run,
        request_digest=f"held-out-{run.name}",
    )
    for reward in rewards:
        session = _make_session(
            lock,
            api_key=key,
            training_run=run,
            reward=reward,
            split="test",
            test_evaluation=evaluation,
        )
        RlSession.no_workspace_objects.filter(id=session.id).update(
            grading={**(session.grading or {}), "reward_definition": version}
        )
    return evaluation


def test_rl_ui_auth_tenancy_and_lock_guards(signed_in_client, trainer, lock, user):
    env_id = lock.environment_id
    # Trainer keys are refused on UI endpoints.
    assert trainer.get(_ui_url(env_id, "runs/")).status_code in (401, 403)

    # Signed-in user can read.
    ok = signed_in_client.get(_ui_url(env_id, "runs/"))
    assert ok.status_code == 200
    assert ok.json()["results"] == []

    # Unlocked environment: its runs stay readable, held-out needs a lock (409 not_locked).
    lock.unlocked_at = timezone.now()
    lock.save(update_fields=["unlocked_at"])
    assert signed_in_client.get(_ui_url(env_id, "runs/")).status_code == 200
    unlocked = signed_in_client.get(_ui_url(env_id, "held-out/"))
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
    assert "change_vs_previous" not in by_ref[f"tr_{tr2.id}"]
    assert by_ref[f"tr_{tr2.id}"]["trend"] == [1.0, 1.0]
    assert by_ref[f"hr_{hosted_id}"]["trains"] == "agent"
    assert by_ref["untagged"]["kind"] == "untagged"
    assert by_ref["untagged"]["trend"] == [1.0]

    # Run page for tr2 has numeric rounds and no previous_run comparison.
    detail = signed_in_client.get(_ui_url(env.id, f"runs/tr_{tr2.id}/"))
    assert detail.status_code == 200
    d_body = detail.json()
    assert len(d_body["by_round"]) == 2
    assert d_body["by_round"][0]["round"] == 1
    assert d_body["by_round"][0]["date"] is None
    assert "previous_run" not in d_body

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
        event_id=rl_sessions._usage_event_id(s1),
        organization=env.organization,
        workspace=env.workspace,
        # What the usage consumer writes for a finished episode: its tokens.
        event_type="text_call",
        dimension="simulate_text_tokens",
        amount_raw=Decimal("3456"),
        amount_display=Decimal("3456.000000"),
        period="2026-12",
        timestamp=timezone.now(),
    )

    monkeypatch.setattr("simulate.services.rl_credits.is_oss", lambda: False)
    monkeypatch.setattr(
        "simulate.services.harness_usage.dimension_unit_usd",
        lambda dimension, **_kwargs: {"simulate_text_tokens": Decimal("0.000002")}[
            dimension
        ],
    )
    resp = signed_in_client.get(_ui_url(env.id, "runs/"))
    assert resp.status_code == 200
    row = resp.json()["results"][0]
    # A decimal string in $1 credits.
    assert row["credits"] == "0.0069120000"
    assert row["credits_partial"] is True
    detail = signed_in_client.get(_ui_url(env.id, f"runs/tr_{tr.id}/")).json()
    assert detail["tiles"]["credits"] == "0.0069120000"

    monkeypatch.setattr("simulate.services.rl_credits.is_oss", lambda: True)
    oss_resp = signed_in_client.get(_ui_url(env.id, "runs/"))
    assert oss_resp.status_code == 200
    oss_row = oss_resp.json()["results"][0]
    assert oss_row["credits"] is None
    assert oss_row["credits_partial"] is False

    oss_detail = signed_in_client.get(_ui_url(env.id, f"runs/tr_{tr.id}/"))
    assert oss_detail.status_code == 200
    assert oss_detail.json()["tiles"]["credits"] is None
    assert oss_detail.json()["tiles"]["credits_partial"] is False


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
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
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
    assert ev.training_run_id == tr.id
    assert ev.auto_started is False
    filtered_ho = signed_in_client.get(_ui_url(env.id, f"held-out/?run=tr_{tr.id}"))
    assert filtered_ho.status_code == 200
    assert [r["evaluation_id"] for r in filtered_ho.json()["results"]] == [str(ev_id)]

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
    assert no_ho.json()["headline"]["verdict_reason"] == "no_held_out"
    assert no_ho.json()["reward_versions_differ"] is False
    # Training 1/4 -> 3/3: 75 points with 4 and 3 scored is a call of its own.
    assert no_ho.json()["headline"]["delta"] == 0.75
    assert no_ho.json()["headline"]["training"] == {
        "delta": 0.75,
        "verdict": "improved",
        "verdict_reason": None,
    }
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
    assert imp_body["headline"]["verdict_reason"] is None
    assert imp_body["headline"]["delta"] == 0.8
    # The held-out basis no longer hides the training change.
    assert imp_body["headline"]["training"] == {
        "delta": 0.75,
        "verdict": "improved",
        "verdict_reason": None,
    }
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
    # tr_a never trained on c2, so there is no training change to call.
    assert ckpt_cmp.json()["headline"]["training"] == {
        "delta": None,
        "verdict": "not enough to tell",
        "verdict_reason": "too_few_scored",
    }


def test_empty_env_shapes_across_all_endpoints(signed_in_client, lock):
    env_id = lock.environment_id

    runs = signed_in_client.get(_ui_url(env_id, "runs/"))
    assert runs.status_code == 200
    runs_body = runs.json()
    assert set(runs_body.keys()) == {
        "count",
        "named_count",
        "environment_name",
        "page",
        "page_size",
        "results",
    }
    assert runs_body == {
        "count": 0,
        "named_count": 0,
        "environment_name": "retail",
        "page": 1,
        "page_size": 50,
        "results": [],
    }

    assert signed_in_client.get(_ui_url(env_id, "runs/untagged/")).status_code == 404
    missing_run = signed_in_client.get(_ui_url(env_id, "runs/tr_999999/"))
    assert missing_run.status_code == 404
    assert missing_run.json()["error"] == "run_not_found"

    held_out = signed_in_client.get(_ui_url(env_id, "held-out/"))
    assert held_out.status_code == 200
    ho_body = held_out.json()
    assert set(ho_body.keys()) == {"count", "page", "page_size", "results"}
    assert ho_body == {"count": 0, "page": 1, "page_size": 50, "results": []}

    missing_ev = signed_in_client.get(_ui_url(env_id, f"held-out/{uuid.uuid4()}/"))
    assert missing_ev.status_code == 404
    assert missing_ev.json()["error"] == "evaluation_not_found"

    no_params_cmp = signed_in_client.get(_ui_url(env_id, "compare/"))
    assert no_params_cmp.status_code == 400
    assert no_params_cmp.json()["error"] == "compare_invalid"

    missing_cmp = signed_in_client.get(
        _ui_url(env_id, "compare/?runs=tr_999998,tr_999999")
    )
    assert missing_cmp.status_code == 404
    assert missing_cmp.json()["error"] == "run_not_found"


def test_other_workspace_404_on_every_endpoint(signed_in_client, user, lock):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr1 = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="tenant-run-1",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    tr2 = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="tenant-run-2",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    ev = RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="ckpt-1",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=5,
        total=5,
        graded=5,
        passed=4,
        failed=1,
        training_run=tr1,
        request_digest="tenant",
    )

    other_org = Organization.objects.create(name="Other Organization")
    other_user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    other_mem, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=other_user,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    other_ws = Workspace.objects.create(
        name="Other Workspace",
        organization=other_org,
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
            "organization_membership": other_mem,
        },
    )
    other_client = password_sign_in(other_user, other_ws)

    for method, subpath in (
        ("get", "runs/"),
        ("get", f"runs/tr_{tr1.id}/"),
        ("get", "held-out/"),
        ("post", "held-out/"),
        ("get", f"held-out/{ev.id}/"),
        ("get", f"compare/?runs=tr_{tr1.id},tr_{tr2.id}"),
    ):
        if method == "get":
            resp = other_client.get(_ui_url(env.id, subpath))
        else:
            resp = other_client.post(
                _ui_url(env.id, subpath),
                data=json.dumps(
                    {
                        "checkpoint": "ckpt-1",
                        "trains": "model",
                        "trials": 1,
                        "policy": {
                            "base_url": "https://checkpoint.example.com/v1",
                            "api_key": KEY,
                            "model": "qwen-1",
                        },
                    }
                ),
                content_type="application/json",
            )
        assert resp.status_code == 404, subpath
        assert resp.json()["error"] == "environment_not_found"


def test_full_response_shapes_runs_detail_held_out_and_compare(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr1 = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="shape-run-1",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
        last_round=1,
        last_checkpoint="ckpt-1",
    )
    tr2 = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="shape-run-2",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
        last_round=1,
        last_checkpoint="ckpt-2",
    )
    _make_session(
        lock,
        api_key=key,
        task="s1",
        training_run=tr1,
        round_num=1,
        checkpoint="ckpt-1",
        reward=0.0,
    )
    _make_session(
        lock,
        api_key=key,
        task="s1",
        training_run=tr2,
        round_num=1,
        checkpoint="ckpt-2",
        reward=1.0,
    )
    _make_session(
        lock,
        api_key=key,
        task="s2",
        training_run=tr2,
        round_num=1,
        checkpoint="ckpt-2",
        scored=False,
    )
    ev1 = RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="ckpt-1",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=10,
        total=10,
        graded=10,
        passed=3,
        failed=7,
        training_run=tr1,
        request_digest="shape-1",
    )
    ev2 = RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="ckpt-2",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=10,
        total=10,
        graded=10,
        passed=9,
        failed=1,
        training_run=tr2,
        request_digest="shape-2",
    )

    # 1. Runs list shape + pagination.
    runs_resp = signed_in_client.get(_ui_url(env.id, "runs/?page=1&page_size=1"))
    assert runs_resp.status_code == 200
    runs_body = runs_resp.json()
    assert runs_body["count"] == 2
    assert runs_body["page"] == 1
    assert runs_body["page_size"] == 1
    assert len(runs_body["results"]) == 1
    row = runs_body["results"][0]
    assert set(row.keys()) == {
        "run_ref",
        "kind",
        "trains",
        "name",
        "state",
        "lock",
        "rounds",
        "last_checkpoint",
        "attempts",
        "scored",
        "passed",
        "not_scored",
        "training_pass_rate",
        "trend",
        "credits",
        "credits_partial",
        "held_out",
        "reward_versions",
        "compare_with",
        "started_at",
        "ended_at",
    }
    assert "change_vs_previous" not in row
    assert set(row["held_out"].keys()) == {
        "evaluation_id",
        "lock",
        "state",
        "checkpoint",
        "pass_rate",
        "ci95",
        "coverage_too_low",
        "harnesses",
        "per_harness",
    }
    assert "change_vs_previous" not in row["held_out"]

    # 2. Run detail shape.
    detail_resp = signed_in_client.get(_ui_url(env.id, f"runs/tr_{tr2.id}/"))
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert set(detail.keys()) == {
        "run_ref",
        "kind",
        "trains",
        "name",
        "state",
        "lock",
        "tiles",
        "by_round",
        "held_out",
    }
    assert "previous_run" not in detail
    assert set(detail["tiles"].keys()) == {
        "training_pass_rate",
        "attempts",
        "not_scored",
        "credits",
        "credits_partial",
    }
    assert "change_vs_previous" not in detail["tiles"]
    assert detail["tiles"]["not_scored"] == 0
    assert set(detail["by_round"][0].keys()) == {
        "round",
        "date",
        "attempts",
        "scored",
        "passed",
        "pass_rate",
        "checkpoint",
    }
    assert set(detail["held_out"][0].keys()) == {
        "evaluation_id",
        "lock",
        "checkpoint",
        "state",
        "pass_rate",
        "ci95",
        "coverage_too_low",
        "harnesses",
        "per_harness",
    }

    # 3. Held-out list + run filter + detail shape.
    ho_list = signed_in_client.get(
        _ui_url(env.id, f"held-out/?run=tr_{tr2.id}&page=1&page_size=10")
    )
    assert ho_list.status_code == 200
    ho_body = ho_list.json()
    assert ho_body["count"] == 1
    assert len(ho_body["results"]) == 1
    assert ho_body["results"][0]["evaluation_id"] == str(ev2.id)
    expected_ho_keys = {
        "evaluation_id",
        "lock",
        "checkpoint",
        "trains",
        "run_ref",
        "state",
        "auto_started",
        "total",
        "graded",
        "running",
        "waiting",
        "ungraded",
        "eta_seconds",
        "pass_rate",
        "ci95",
        "coverage_too_low",
        "harnesses",
        "per_harness",
        "mean_reward",
        "started_at",
        "ended_at",
    }
    assert set(ho_body["results"][0].keys()) == expected_ho_keys

    ho_detail = signed_in_client.get(_ui_url(env.id, f"held-out/{ev1.id}/"))
    assert ho_detail.status_code == 200
    assert set(ho_detail.json().keys()) == expected_ho_keys

    # 4. Compare shape.
    cmp_resp = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr1.id},tr_{tr2.id}")
    )
    assert cmp_resp.status_code == 200
    cmp_body = cmp_resp.json()
    assert set(cmp_body.keys()) == {
        "runs",
        "reward_versions_differ",
        "headline",
        "counts",
        "scenarios",
    }
    assert set(cmp_body["runs"][0].keys()) == {
        "run_ref",
        "name",
        "held_out",
        "training_pass_rate",
        "reward_versions",
    }
    assert set(cmp_body["runs"][0]["held_out"].keys()) == {
        "checkpoint",
        "pass_rate",
        "ci95",
    }
    assert set(cmp_body["headline"].keys()) == {
        "basis",
        "baseline",
        "delta",
        "verdict",
        "verdict_reason",
        "training",
    }
    assert set(cmp_body["headline"]["training"].keys()) == {
        "delta",
        "verdict",
        "verdict_reason",
    }
    assert set(cmp_body["counts"].keys()) == {"better", "worse", "same", "too_few"}
    assert len(cmp_body["scenarios"]) >= 1
    assert set(cmp_body["scenarios"][0].keys()) == {"scenario", "title", "by_run"}
    assert set(cmp_body["scenarios"][0]["by_run"][0].keys()) == {
        "run_ref",
        "pass_rate",
        "scored",
    }


def test_not_scored_leaves_out_attempts_still_being_played(
    signed_in_client, user, lock
):
    from simulate.models.harness_versioning import TaskSplit
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    task = next(
        name
        for name, split in locked_version_splits(lock.id).splits.items()
        if split == TaskSplit.TRAIN
    )
    run = _training_run(env, key, "unscored-run")

    def attempt(**kwargs):
        return _make_session(lock, api_key=key, task=task, training_run=run, **kwargs)

    # 4 passed, 2 failed, 1 grading error and 5 still being played.
    for reward in (1.0, 1.0, 1.0, 1.0, 0.0, 0.0):
        attempt(reward=reward)
    RlSession.no_workspace_objects.filter(id=attempt().id).update(
        grading=None, reward=None
    )
    for _ in range(5):
        attempt(scored=False)

    def not_scored():
        row = next(
            r
            for r in signed_in_client.get(_ui_url(env.id, "runs/")).json()["results"]
            if r["name"] == "unscored-run"
        )
        tiles = signed_in_client.get(_ui_url(env.id, f"runs/tr_{run.id}/")).json()[
            "tiles"
        ]
        scenario = next(
            r
            for r in signed_in_client.get(_ui_url(env.id, "scenarios/")).json()[
                "results"
            ]
            if r["scenario"] == task
        )
        assert row["attempts"] == tiles["attempts"] == scenario["attempts"]
        # The dots agree with the number beside them.
        assert scenario["last_20"].count(None) == scenario["not_scored"]
        return row["not_scored"], tiles["not_scored"], scenario["not_scored"]

    assert not_scored() == (1, 1, 1)

    # A cancelled attempt is over, so it is still counted.
    RlSession.no_workspace_objects.filter(id=attempt(scored=False).id).update(
        state=RlSession.State.EXPIRED
    )
    assert not_scored() == (2, 2, 2)


def test_compare_calls_first_against_last_whatever_a_run_between_them_names(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    first, between, last = (
        _training_run(env, key, f"between-{name}") for name in ("a", "b", "c")
    )
    for run, version, rewards in (
        (first, "futureagi.reward.v2", (0.0, 0.0, 0.0)),
        (between, "futureagi.reward.v3", (1.0,)),
        (last, "futureagi.reward.v2", (1.0, 1.0, 1.0)),
    ):
        for reward in rewards:
            session = _make_session(lock, api_key=key, training_run=run, reward=reward)
            RlSession.no_workspace_objects.filter(id=session.id).update(
                grading={**(session.grading or {}), "reward_definition": version}
            )

    def compare(*runs):
        refs = ",".join(f"tr_{run.id}" for run in runs)
        return signed_in_client.get(_ui_url(env.id, f"compare/?runs={refs}")).json()

    called = {"delta": 1.0, "verdict": "improved", "verdict_reason": None}
    assert compare(first, last)["headline"]["training"] == called
    with_between = compare(first, between, last)
    assert with_between["headline"]["training"] == called
    assert with_between["headline"]["verdict"] == "no_held_out"
    assert with_between["counts"]["better"] == 1
    # The page still says the three were not all scored under one definition.
    assert with_between["reward_versions_differ"] is True
    # The run on the other version, first or last, is still not called.
    for runs in ((between, first, last), (first, last, between)):
        assert compare(*runs)["headline"]["training"]["verdict"] is None

    # The same holds for held-out: each run gets a result scored as its training was.
    for run, version, rewards in (
        (first, "futureagi.reward.v2", (0.0, 0.0, 0.0)),
        (between, "futureagi.reward.v3", (1.0,)),
        (last, "futureagi.reward.v2", (1.0, 1.0, 1.0)),
    ):
        _held_out_result(lock, key, run, rewards, version)

    def held_out_call(*runs):
        headline = compare(*runs)["headline"]
        assert headline["basis"] == "held_out"
        return headline["delta"], headline["verdict"], headline["verdict_reason"]

    assert held_out_call(first, last) == (1.0, "improved", None)
    assert held_out_call(first, between, last) == (1.0, "improved", None)
    assert compare(first, between, last)["reward_versions_differ"] is True
    for runs in ((between, first, last), (first, last, between)):
        assert held_out_call(*runs)[1:] == (None, "reward_versions_differ")


def test_compare_names_the_reward_versions_each_run_was_scored_with(
    signed_in_client, user, lock
):
    from simulate.services.rl_reward_definitions import WEIGHTED_REWARD_V1

    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    v1, v2, same, held_v3, unscored, unscored_too, unnamed = (
        _training_run(env, key, f"versions-{name}")
        for name in ("v1", "v2", "same", "held-v3", "unscored", "unscored-too", "old")
    )

    def attempt(run, version="futureagi.reward.v2", **kwargs):
        session = _make_session(lock, api_key=key, training_run=run, **kwargs)
        RlSession.no_workspace_objects.filter(id=session.id).update(
            grading={**(session.grading or {}), "reward_definition": version},
            # The weighted reward is not what compare shows, so it is never named.
            weighted_reward=WEIGHTED_REWARD_V1,
        )

    attempt(v1, "futureagi.reward.v1")
    # Scored before attempts named a definition.
    _make_session(lock, api_key=key, training_run=unnamed)
    attempt(v2)
    attempt(same)
    attempt(held_v3)
    attempt(unscored, scored=False)

    def held_out(run, version):
        _held_out_result(lock, key, run, (1.0,), version)

    held_out(held_v3, "futureagi.reward.v3")

    def compare(*runs):
        refs = ",".join(f"tr_{run.id}" for run in runs)
        return signed_in_client.get(_ui_url(env.id, f"compare/?runs={refs}")).json()

    def versions(*runs):
        return [run["reward_versions"] for run in compare(*runs)["runs"]]

    # Runs scored under different definitions get no call.
    no_call = {"verdict": None, "verdict_reason": "reward_versions_differ"}
    for runs in ((v1, v2), (v1, unscored, v2)):
        differing = compare(*runs)
        assert differing["reward_versions_differ"] is True
        assert differing["headline"]["verdict"] is None
        assert differing["headline"]["verdict_reason"] == "reward_versions_differ"
        assert differing["headline"]["training"] == {
            "delta": differing["headline"]["training"]["delta"],
            **no_call,
        }
        assert set(differing["counts"].values()) == {0}
    # A run that names no definition differs from none: the usual call is made.
    for runs in (
        (v2, same),
        (unscored, unscored_too),
        (v2, unscored),
        (unscored, v2, same),
        (unnamed, v2),
        # Training agrees; one run's held-out trials name v3 and the other has none.
        (v2, held_v3),
    ):
        agreeing = compare(*runs)
        assert agreeing["reward_versions_differ"] is False
        assert agreeing["headline"]["verdict"] == "no_held_out"
        assert agreeing["headline"]["training"]["verdict_reason"] == "too_few_scored"
        assert sum(agreeing["counts"].values()) > 0

    # Held-out trials under v2 and v3 over training under v2 on both: no call on the
    # held-out change, the usual one on training.
    held_out(same, "futureagi.reward.v2")
    by_basis = compare(same, held_v3)
    assert by_basis["reward_versions_differ"] is True
    assert by_basis["headline"]["basis"] == "held_out"
    assert by_basis["headline"]["verdict"] is None
    assert by_basis["headline"]["verdict_reason"] == "reward_versions_differ"
    assert by_basis["headline"]["training"] == {
        "delta": 0.0,
        "verdict": "not enough to tell",
        "verdict_reason": "too_few_scored",
    }
    assert sum(by_basis["counts"].values()) > 0

    assert versions(v2, same) == [["futureagi.reward.v2"], ["futureagi.reward.v2"]]
    assert versions(v2, held_v3, unscored) == [
        ["futureagi.reward.v2"],
        ["futureagi.reward.v2", "futureagi.reward.v3"],
        [],
    ]
    # One run's checkpoints: each one's held-out trials are counted too.
    by_checkpoint = signed_in_client.get(
        _ui_url(env.id, f"compare/?checkpoints=ckpt-1,ckpt-2&run=tr_{held_v3.id}")
    ).json()
    assert [one["reward_versions"] for one in by_checkpoint["runs"]] == [
        ["futureagi.reward.v3"],
        [],
    ]

    # Both run lists name each run's versions as Compare does.
    listed = {
        row["name"]: row["reward_versions"]
        for row in signed_in_client.get(_ui_url(env.id, "runs/")).json()["results"]
    }
    in_workspace = {
        row["run"]["name"]: row["run"]["reward_versions"]
        for row in signed_in_client.get(WORKSPACE_RUNS).json()["results"]
        if row["run"]
    }
    assert listed == in_workspace
    assert listed["versions-v1"] == ["futureagi.reward.v1"]
    assert listed["versions-same"] == ["futureagi.reward.v2"]
    assert listed["versions-held-v3"] == ["futureagi.reward.v2", "futureagi.reward.v3"]
    assert listed["versions-unscored"] == listed["versions-old"] == []


def test_test_evaluation_sessions_excluded_from_all_endpoints(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="isolation-run",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
        last_round=1,
        last_checkpoint="ckpt-1",
    )
    other_tr = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="baseline-run",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
        last_round=1,
        last_checkpoint="ckpt-0",
    )
    _make_session(
        lock,
        api_key=key,
        task="train-task-1",
        training_run=tr,
        round_num=1,
        checkpoint="ckpt-1",
        reward=0.0,
    )
    _make_session(
        lock,
        api_key=key,
        task="train-task-1",
        training_run=other_tr,
        round_num=1,
        checkpoint="ckpt-0",
        reward=1.0,
    )
    ev = RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="ckpt-1",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=3,
        total=3,
        graded=3,
        passed=3,
        failed=0,
        training_run=tr,
        request_digest="iso",
    )
    for idx in range(3):
        RlEvaluationTrial.no_workspace_objects.create(
            evaluation=ev,
            task=f"held-out-secret-{idx}",
            trial_index=1,
            state=RlEvaluationTrial.State.GRADED,
            reward=1.0,
        )
        _make_session(
            lock,
            api_key=key,
            task=f"held-out-secret-{idx}",
            split="test",
            training_run=tr,
            round_num=1,
            checkpoint="ckpt-1",
            test_evaluation=ev,
            reward=1.0,
        )

    runs_body = signed_in_client.get(_ui_url(env.id, "runs/")).json()
    by_ref = {r["run_ref"]: r for r in runs_body["results"]}
    assert by_ref[f"tr_{tr.id}"]["attempts"] == 1
    assert by_ref[f"tr_{tr.id}"]["scored"] == 1
    assert by_ref[f"tr_{tr.id}"]["passed"] == 0
    assert by_ref[f"tr_{tr.id}"]["training_pass_rate"] == 0.0

    detail_body = signed_in_client.get(_ui_url(env.id, f"runs/tr_{tr.id}/")).json()
    assert detail_body["tiles"]["attempts"] == 1
    assert detail_body["tiles"]["training_pass_rate"] == 0.0
    assert detail_body["by_round"][0]["attempts"] == 1
    assert detail_body["by_round"][0]["passed"] == 0

    cmp_body = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{other_tr.id},tr_{tr.id}")
    ).json()
    assert cmp_body["runs"][1]["training_pass_rate"] == 0.0
    assert all(
        not s["scenario"].startswith("held-out-secret-") for s in cmp_body["scenarios"]
    )

    ho_detail = signed_in_client.get(_ui_url(env.id, f"held-out/{ev.id}/")).json()
    assert ho_detail["graded"] == 3
    assert ho_detail["pass_rate"] == 1.0


def test_compare_verdicts_too_close_to_call_worse_and_same(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr_base = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="cmp-base",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    tr_close = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="cmp-close",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    tr_worse = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="cmp-worse",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )

    for _idx in range(3):
        # Same on scen-same (all pass on base & close).
        _make_session(
            lock, api_key=key, task="scen-same", training_run=tr_base, reward=1.0
        )
        _make_session(
            lock, api_key=key, task="scen-same", training_run=tr_close, reward=1.0
        )
        # Worse on scen-worse (all pass on base, all fail on worse).
        _make_session(
            lock, api_key=key, task="scen-worse", training_run=tr_base, reward=1.0
        )
        _make_session(
            lock, api_key=key, task="scen-worse", training_run=tr_worse, reward=0.0
        )

    RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c-base",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=20,
        total=20,
        graded=20,
        passed=16,
        failed=4,
        training_run=tr_base,
        request_digest="v-base",
    )
    RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c-close",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=20,
        total=20,
        graded=20,
        passed=15,
        failed=5,
        training_run=tr_close,
        request_digest="v-close",
    )
    RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c-worse",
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
        training_run=tr_worse,
        request_digest="v-worse",
    )

    close_resp = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr_base.id},tr_{tr_close.id}")
    )
    assert close_resp.status_code == 200
    close_body = close_resp.json()
    assert close_body["headline"]["basis"] == "held_out"
    assert close_body["headline"]["verdict"] == "not enough to tell"
    assert close_body["counts"]["same"] >= 1

    worse_resp = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr_base.id},tr_{tr_worse.id}")
    )
    assert worse_resp.status_code == 200
    worse_body = worse_resp.json()
    assert worse_body["headline"]["basis"] == "held_out"
    assert worse_body["headline"]["verdict"] == "worse"
    assert worse_body["headline"]["delta"] < 0
    assert worse_body["counts"]["worse"] >= 1


def test_held_out_start_without_run_ref_uses_standalone_hosted_job_key(
    signed_in_client, lock, chat_agent, trainer, started, settings, monkeypatch
):
    env = lock.environment
    hosted_resp = _start(trainer, {})
    assert hosted_resp.status_code == 201

    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    monkeypatch.setattr(
        "simulate.services.rl_test_trials.begin", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "simulate.services.rl_evaluations._launch_hosted", lambda *args, **kwargs: None
    )
    created = signed_in_client.post(
        _ui_url(env.id, "held-out/"),
        data=json.dumps(
            {
                "checkpoint": "ckpt-agent-1",
                "trains": "agent",
                "trials": 1,
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": KEY,
                },
            }
        ),
        content_type="application/json",
    )
    assert created.status_code == 201
    ev = RlEvaluation.no_workspace_objects.get(id=created.json()["evaluation_id"])
    assert ev.api_key_id is not None
    assert ev.mode == RlEvaluation.Mode.HOSTED_AGENT


def test_compare_checkpoints_skips_completed_eval_with_none_pass_rate(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="ckpt-skip-none",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    _make_session(
        lock, api_key=key, task="s1", training_run=tr, checkpoint="c1", reward=0.0
    )
    _make_session(
        lock, api_key=key, task="s1", training_run=tr, checkpoint="c2", reward=1.0
    )

    valid_c1 = RlEvaluation.no_workspace_objects.create(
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
        passed=4,
        failed=16,
        training_run=tr,
        request_digest="valid-c1",
    )
    outage_c1 = RlEvaluation.no_workspace_objects.create(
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
        total=0,
        graded=0,
        passed=0,
        failed=0,
        training_run=tr,
        request_digest="outage-c1",
    )
    t_now = timezone.now()
    RlEvaluation.no_workspace_objects.filter(id=valid_c1.id).update(
        created_at=t_now - timedelta(hours=1)
    )
    RlEvaluation.no_workspace_objects.filter(id=outage_c1.id).update(created_at=t_now)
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
        training_run=tr,
        request_digest="valid-c2",
    )

    resp = signed_in_client.get(
        _ui_url(env.id, f"compare/?checkpoints=c1,c2&run=tr_{tr.id}")
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["headline"]["basis"] == "held_out"
    assert body["headline"]["verdict"] == "improved"
    assert body["runs"][0]["held_out"]["pass_rate"] == 0.2


def test_hosted_execution_zero_amount_row_returns_zero_credits_not_partial(
    lock, monkeypatch
):
    from types import SimpleNamespace

    job, _ = create_selected_harness_run(
        lock.environment,
        scenario_keys=[],
        split="test",
        trials=1,
        idempotency_key=f"zero-amt-{uuid.uuid4()}",
    )
    attempt = register_attempt(job.id, endpoint_base_url="https://p.example").attempt
    attempt.usage_report = {
        "records": [
            {"id": "rec-zero", "scenario_key": "s1", "amount": 0},
        ]
    }
    attempt.save(update_fields=["usage_report"])
    execution = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=job.id,
        execution_key="s1",
        source_scenario=None,
    )

    by_exec = rl_credits.hosted_execution_event_ids([execution])
    expected_eid = uuid.uuid5(uuid.UUID(str(attempt.id)), "rec-zero")
    # Its own id, and the one a call with a model cost is billed on.
    assert by_exec[execution.id] == [
        expected_eid,
        uuid.uuid5(uuid.UUID(str(attempt.id)), "rl-model:rec-zero"),
    ]

    UsageEventLog.objects.create(
        event_id=expected_eid,
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        event_type="text_call",
        dimension="simulate_text_tokens",
        amount_raw=Decimal("0"),
        amount_display=Decimal("0"),
        period="2026-12",
        timestamp=timezone.now(),
    )
    monkeypatch.setattr(rl_credits, "is_oss", lambda: False)
    monkeypatch.setattr(
        "simulate.services.harness_usage.dimension_unit_usd",
        lambda *_args, **_kwargs: Decimal("0.000002"),
    )
    credits_map = rl_credits.hosted_execution_credits([execution])
    total, partial = rl_credits.sum_credits([credits_map[execution.id]])
    assert total == Decimal("0")
    assert partial is False


def test_compare_large_n_five_point_delta_reads_not_enough_to_tell(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr_base = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="large-n-base",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    tr_five = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="large-n-5pt",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    tr_two_graded = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="few-graded",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )

    # 1000 graded on each side: 0.50 vs 0.55 has non-overlapping 95% CIs,
    # yet delta is only +5 points (< 10 points), so verdict must be "not enough to tell".
    RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c-base",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=1000,
        total=1000,
        graded=1000,
        passed=500,
        failed=500,
        training_run=tr_base,
        request_digest="ln-base",
    )
    RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c-five",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=1000,
        total=1000,
        graded=1000,
        passed=550,
        failed=450,
        training_run=tr_five,
        request_digest="ln-five",
    )
    # Fewer than 3 graded on one side -> also "not enough to tell".
    RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c-few",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=2,
        total=2,
        graded=2,
        passed=2,
        failed=0,
        training_run=tr_two_graded,
        request_digest="ln-few",
    )

    five_resp = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr_base.id},tr_{tr_five.id}")
    )
    assert five_resp.status_code == 200
    five_body = five_resp.json()
    assert five_body["headline"]["basis"] == "held_out"
    assert five_body["headline"]["delta"] == 0.05
    assert five_body["headline"]["verdict"] == "not enough to tell"
    assert five_body["headline"]["verdict_reason"] == "change_too_small"

    few_resp = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr_base.id},tr_{tr_two_graded.id}")
    )
    assert few_resp.status_code == 200
    assert few_resp.json()["headline"]["verdict"] == "not enough to tell"
    assert few_resp.json()["headline"]["verdict_reason"] == "too_few_scored"


def test_held_out_start_expired_key_returns_409(signed_in_client, user, lock):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    OrgApiKey.no_workspace_objects.filter(id=key.id).update(
        expires_at=timezone.now() - timedelta(minutes=5)
    )
    tr = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="expired-key-run",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    resp = signed_in_client.post(
        _ui_url(env.id, "held-out/"),
        data=json.dumps(
            {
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
        ),
        content_type="application/json",
    )
    assert resp.status_code == 409
    assert resp.json()["error"] == "run_key_revoked"


def test_held_out_start_cancelled_run_returns_409(signed_in_client, user, lock):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="cancelled-run",
        trains=RlTrainingRun.Trains.MODEL,
        state="cancelled",
        api_key=key,
    )
    resp = signed_in_client.post(
        _ui_url(env.id, "held-out/"),
        data=json.dumps(
            {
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
        ),
        content_type="application/json",
    )
    assert resp.status_code == 409
    assert resp.json()["error"] == "run_cancelled"


def test_release_target_workspace_isolation_within_same_org(
    signed_in_client, user, workspace, settings, monkeypatch
):
    from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease

    org = user.organization
    org_mem = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=org
    )
    ws_b = Workspace.objects.create(
        name="Workspace B",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws_b,
        role="Workspace Owner",
        level=Level.OWNER,
        is_active=True,
        organization_membership=org_mem,
    )
    client_b = password_sign_in(user, ws_b)

    env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
        name="retail_ready",
        digest="sha256:" + "a" * 64,
        object_key="ready/env-a",
        manifest={"name": "retail_ready"},
    )
    suite = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        environment=env_rel,
        name="retail_ready_suite",
        digest="sha256:" + "b" * 64,
        object_key="ready/suite-b",
        manifest={
            "name": "retail_ready_suite",
            "scenarios": [
                {"key": "s1", "title": "S1", "split": "train"},
                {"key": "t1", "title": "T1", "split": "test"},
            ],
        },
        splits={"s1": "train", "t1": "test"},
    )
    key_a = _key(org, workspace, user, kind="rl_trainer")
    tr_a = RlTrainingRun.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        environment=None,
        target_key=f"release:{suite.id}",
        name="rel-run-a",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key_a,
    )
    now = timezone.now()
    RlSession.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        suite_release=suite,
        api_key=key_a,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task="s1",
        split="train",
        training_run=tr_a,
        state=RlSession.State.CLOSED,
        finished_at=now,
        reward=1.0,
        grading={"graded": True, "ended": "end_conversation"},
    )
    ev_a = RlEvaluation.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c1",
        env_name="retail_ready",
        suite_release=suite,
        target_key=f"release:{suite.id}",
        api_key=key_a,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=5,
        total=5,
        graded=5,
        passed=4,
        failed=1,
        training_run=tr_a,
        request_digest="rel-ev-a",
    )

    monkeypatch.setattr(
        "simulate.services.rl_sessions.ready_suites", lambda **kwargs: [suite]
    )
    ready_base = f"/simulate/api/rl-ui/ready/{suite.id}"
    # Workspace A sees its own run and held-out eval.
    assert len(signed_in_client.get(f"{ready_base}/runs/").json()["results"]) == 1
    assert len(signed_in_client.get(f"{ready_base}/held-out/").json()["results"]) == 1

    # Workspace B in the same organization must NOT see Workspace A's data.
    runs_b = client_b.get(f"{ready_base}/runs/")
    assert runs_b.status_code == 200
    assert runs_b.json()["results"] == []
    assert client_b.get(f"{ready_base}/runs/tr_{tr_a.id}/").status_code == 404
    ho_b = client_b.get(f"{ready_base}/held-out/")
    assert ho_b.status_code == 200
    assert ho_b.json()["results"] == []
    assert client_b.get(f"{ready_base}/held-out/{ev_a.id}/").status_code == 404

    # Org-level request with workspace=None must fail closed on release targets.
    from rest_framework.test import APIClient

    from tfc.middleware.workspace_context import clear_workspace_context

    clear_workspace_context()
    org_wide_client = APIClient()
    org_wide_client.force_authenticate(user=user)
    assert org_wide_client.get(f"{ready_base}/runs/").json()["results"] == []
    assert org_wide_client.get(f"{ready_base}/runs/tr_{tr_a.id}/").status_code == 404
    assert org_wide_client.get(f"{ready_base}/held-out/").json()["results"] == []
    assert org_wide_client.get(f"{ready_base}/held-out/{ev_a.id}/").status_code == 404

    # Signed-in UI user starting held-out on a release target saves target workspace.
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    monkeypatch.setattr(
        "simulate.services.rl_test_trials.begin", lambda *args, **kwargs: None
    )
    created = signed_in_client.post(
        f"{ready_base}/held-out/",
        data=json.dumps(
            {
                "checkpoint": "c2",
                "trains": "model",
                "trials": 1,
                "run_ref": f"tr_{tr_a.id}",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": KEY,
                    "model": "qwen-1",
                },
            }
        ),
        content_type="application/json",
    )
    assert created.status_code == 201
    created_ev = RlEvaluation.no_workspace_objects.get(
        id=created.json()["evaluation_id"]
    )
    assert created_ev.workspace_id == workspace.id


def test_compare_overlapping_ci_with_ten_point_delta_still_scores(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr_a = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="overlap-a",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    tr_b = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="overlap-b",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )

    # 12/20 (0.60, CI ~[0.39, 0.78]) vs 16/20 (0.80, CI ~[0.58, 0.92]):
    # intervals overlap, yet >= 3 graded on each side and |delta| = 0.20 >= 0.10.
    RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c-a",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=20,
        total=20,
        graded=20,
        passed=12,
        failed=8,
        training_run=tr_a,
        request_digest="ov-a",
    )
    RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="c-b",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=20,
        total=20,
        graded=20,
        passed=16,
        failed=4,
        training_run=tr_b,
        request_digest="ov-b",
    )

    imp = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr_a.id},tr_{tr_b.id}")
    )
    assert imp.status_code == 200
    imp_body = imp.json()
    assert imp_body["headline"]["basis"] == "held_out"
    assert imp_body["headline"]["delta"] == 0.2
    assert imp_body["headline"]["verdict"] == "improved"

    worse = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{tr_b.id},tr_{tr_a.id}")
    )
    assert worse.status_code == 200
    worse_body = worse.json()
    assert worse_body["headline"]["basis"] == "held_out"
    assert worse_body["headline"]["delta"] == -0.2
    assert worse_body["headline"]["verdict"] == "worse"


def test_org_wide_key_catalogue_training_lands_in_default_workspace_ui(
    signed_in_client, user, workspace, monkeypatch
):
    from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease

    org = user.organization
    Workspace.no_workspace_objects.filter(id=workspace.id).update(is_default=True)
    org_key = _key(org, None, user, kind="rl_trainer")
    assert org_key.workspace_id is None

    env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
        name="retail_org_key",
        digest="sha256:" + "c" * 64,
        object_key="ready/env-org-key",
        manifest={"name": "retail_org_key"},
    )
    suite = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        environment=env_rel,
        name="retail_org_key_suite",
        digest="sha256:" + "d" * 64,
        object_key="ready/suite-org-key",
        manifest={
            "name": "retail_org_key_suite",
            "scenarios": [
                {"key": "s1", "title": "S1", "split": "train"},
                {"key": "t1", "title": "T1", "split": "test"},
            ],
        },
        splits={"s1": "train", "t1": "test"},
    )

    monkeypatch.setattr(
        "simulate.services.rl_sessions.require_admissions_open", lambda: None
    )
    monkeypatch.setattr(
        "simulate.services.rl_sessions.require_rl_usage", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "simulate.services.rl_sessions.ready_suites", lambda **kwargs: [suite]
    )

    session = rl_sessions.open_session_for(
        rl_sessions.Playable.of_release(suite),
        organization=org,
        api_key=org_key,
        training_run_name="org-key-run",
        round_value=1,
        checkpoint="c1",
    )
    assert session.workspace_id == workspace.id
    assert session.training_run is not None
    assert session.training_run.workspace_id == workspace.id

    resp = signed_in_client.get(f"/simulate/api/rl-ui/ready/{suite.id}/runs/")
    assert resp.status_code == 200
    rows = resp.json()["results"]
    assert len(rows) == 1
    assert rows[0]["name"] == "org-key-run"


@pytest.mark.django_db
def test_hosted_run_pass_rate_sparkline_and_auto_held_out_linkage(
    chat_agent, lock, started, trainer, signed_in_client, monkeypatch, settings
):
    """Blocker 2 + 4 + Should-fix 12 + UI gap 3: hosted runs score via _attempt_status,
    emit sparklines, and auto held-out links source_run & training_run on COMPLETED only."""
    from simulate.models import (
        HostedHarnessAttempt,
        HostedHarnessExecution,
        HostedHarnessJob,
        HostedHarnessReceipt,
    )
    from simulate.services import rl_evaluations

    env = lock.environment

    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    monkeypatch.setattr(
        "simulate.services.rl_evaluations._launch_hosted",
        lambda *args, **kwargs: None,
    )

    # 1. Standalone hosted run with a passing receipt in receipt.body["call"]["policy_calls"]
    resp = _start(trainer, {"checkpoint": "ckpt-a"})
    assert resp.status_code == 201
    hr_job = HostedHarnessJob.no_workspace_objects.get(id=resp.json()["run_id"])
    ex = HostedHarnessExecution.no_workspace_objects.filter(job=hr_job).first()
    assert ex is not None
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=hr_job,
        attempt_number=1,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    HostedHarnessReceipt.no_workspace_objects.create(
        job=hr_job,
        attempt=attempt,
        execution=ex,
        scenario=ex.source_scenario,
        attempt_number=1,
        status="passed",
        body={"call": {"policy_calls": 1}},
    )

    runs_res = signed_in_client.get(_ui_url(env.id, "runs/"))
    assert runs_res.status_code == 200
    by_ref = {r["run_ref"]: r for r in runs_res.json()["results"]}
    hr_row = by_ref[f"hr_{hr_job.id}"]
    assert hr_row["scored"] == 1
    assert hr_row["passed"] == 1
    assert hr_row["training_pass_rate"] == 1.0
    assert hr_row["trend"] == [1.0]

    # Failed job does NOT trigger auto held-out (Should-fix 12).
    hr_job.state = HostedHarnessJob.State.FAILED
    hr_job.terminal_at = timezone.now()
    hr_job.save(update_fields=["state", "terminal_at"])
    assert rl_evaluations.start_hosted_auto_evaluation(hr_job) is None

    # Completed job triggers auto held-out linked via source_run (Blocker 4).
    hr_job.state = HostedHarnessJob.State.COMPLETED
    hr_job.save(update_fields=["state"])
    ev = rl_evaluations.start_hosted_auto_evaluation(hr_job)
    assert ev is not None
    assert ev.source_run_id == hr_job.id
    assert ev.training_run_id is None

    runs_res2 = signed_in_client.get(_ui_url(env.id, "runs/"))
    by_ref2 = {r["run_ref"]: r for r in runs_res2.json()["results"]}
    assert by_ref2[f"hr_{hr_job.id}"]["held_out"]["evaluation_id"] == str(ev.id)
    ho_list = signed_in_client.get(_ui_url(env.id, f"held-out/?run=hr_{hr_job.id}"))
    assert ho_list.status_code == 200
    assert [r["evaluation_id"] for r in ho_list.json()["results"]] == [str(ev.id)]

    # 2. Labelled hosted run links both training_run and source_run.
    resp2 = _start(
        trainer, {"training_run": "hosted-tr", "round": 1, "checkpoint": "ckpt-b"}
    )
    assert resp2.status_code == 201
    tr_job = HostedHarnessJob.no_workspace_objects.get(id=resp2.json()["run_id"])
    tr_job.state = HostedHarnessJob.State.COMPLETED
    tr_job.terminal_at = timezone.now()
    tr_job.save(update_fields=["state", "terminal_at"])
    tr_ev = rl_evaluations.start_hosted_auto_evaluation(tr_job)
    assert tr_ev is not None
    assert tr_ev.source_run_id == tr_job.id
    assert tr_ev.training_run is not None
    assert tr_ev.training_run.name == "hosted-tr"

    # 3. A hosted attempt names the definition its reward is scored under, whatever its
    # receipt names: Compare, the attempt page and the trainer API agree.
    def receipt(job, definition):
        execution = HostedHarnessExecution.no_workspace_objects.filter(job=job).first()
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=HostedHarnessAttempt.no_workspace_objects.create(
                job=job,
                attempt_number=1,
                expires_at=timezone.now() + timedelta(hours=1),
            ),
            execution=execution,
            scenario=execution.source_scenario,
            attempt_number=1,
            status="passed",
            body={"call": {"policy_calls": 1, "reward_definition": definition}},
        )
        return execution

    scored_under = rl_runs.REWARD_DEFINITION
    held_job = HostedHarnessJob.no_workspace_objects.get(
        id=_start(trainer, {"checkpoint": "ckpt-held"}).json()["run_id"]
    )
    receipt(held_job, "futureagi.reward.v2")

    def versions():
        refs = f"hr_{hr_job.id},tr_{tr_ev.training_run_id}"
        compared = signed_in_client.get(_ui_url(env.id, f"compare/?runs={refs}"))
        assert compared.status_code == 200
        return [run["reward_versions"] for run in compared.json()["runs"]]

    # The labelled run has no scored attempt yet, so it lists none.
    assert versions() == [[scored_under], []]
    RlEvaluation.no_workspace_objects.filter(id=tr_ev.id).update(
        run=held_job,
        state=RlEvaluation.State.COMPLETED,
        test_tasks=1,
        total=1,
        graded=1,
        passed=1,
    )
    # Its held-out evaluation, played as a hosted run, is counted.
    assert versions() == [[scored_under], [scored_under]]
    # The runs list names them too, read from the hosted held-out run.
    listed = {
        row["run_ref"]: row["reward_versions"]
        for row in signed_in_client.get(_ui_url(env.id, "runs/")).json()["results"]
    }
    assert listed[f"hr_{hr_job.id}"] == [scored_under]
    assert listed[f"tr_{tr_ev.training_run_id}"] == [scored_under]

    tr_ex = receipt(tr_job, "futureagi.reward.v2")
    attempt = signed_in_client.get(
        _ui_url(env.id, f"attempts/e_{tr_ex.call_execution_id}/")
    )
    episodes = trainer.get(f"/simulate/api/rl/v1/runs/{tr_job.id}/episodes").json()
    episode = next(
        one
        for one in episodes["episodes"]
        if one["episode_id"] == str(tr_ex.call_execution_id)
    )
    assert (
        attempt.json()["reward_version"]
        == episode["grading"]["reward_definition"]
        == scored_under
    )


@pytest.mark.django_db
def test_relock_preserves_older_run_tabs_and_same_org_other_workspace_404(
    lock, user, signed_in_client
):
    """UI gap 4 + Nit: tabs read all locks on the environment after relock, and
    another workspace in the same org returns 404."""
    from rest_framework.test import APIClient

    from accounts.models.user import OrgApiKey
    from accounts.models.workspace import Workspace
    from simulate.models import HarnessLockedVersion, RlTrainingRun

    env = lock.environment
    lock1 = lock
    key = OrgApiKey.objects.create(
        organization=env.organization,
        workspace=env.workspace,
        user=user,
        name="relock-k",
    )

    tr = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="pre-relock-run",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    from simulate.services import rl_sessions

    train_key = next(
        k for k, v in rl_sessions.Playable.of(lock1).roster.items() if v == "train"
    )
    _make_session(
        lock1,
        api_key=key,
        task=train_key,
        training_run=tr,
        round_num=1,
        checkpoint="c1",
        reward=1.0,
    )

    # Relock the environment.
    HarnessLockedVersion.no_workspace_objects.filter(id=lock1.id).update(
        unlocked_at=timezone.now()
    )
    HarnessLockedVersion.no_workspace_objects.create(
        environment=env,
        environment_version=lock1.environment_version,
        suite_version=lock1.suite_version,
        label="v2",
        locked_by=user,
        locked_at=timezone.now(),
        train_count=lock1.train_count,
        test_count=lock1.test_count,
    )

    att = signed_in_client.get(_ui_url(env.id, f"attempts/?run=tr_{tr.id}"))
    assert att.status_code == 200
    assert att.json()["count"] == 1
    sc = signed_in_client.get(_ui_url(env.id, f"scenarios/?run=tr_{tr.id}"))
    assert sc.status_code == 200
    assert any(r["attempts"] == 1 for r in sc.json()["results"])

    # Same org, different workspace -> 404.
    from accounts.models.workspace import WorkspaceMembership

    other_ws = Workspace.objects.create(
        organization=env.organization,
        name="Other WS",
        is_default=False,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.objects.create(user=user, workspace=other_ws)
    ws_client = APIClient()
    ws_client.force_authenticate(user=user)
    ws_client.defaults["HTTP_X_WORKSPACE_ID"] = str(other_ws.id)
    assert ws_client.get(_ui_url(env.id, "runs/")).status_code == 404


@pytest.mark.django_db
def test_workspace_scoped_ready_runs_and_reopen_finished_run(monkeypatch):
    """Should-fix 4 & 15: two workspaces in one org can use the same run name on a
    ready release without colliding, and joining a finished run reopens it."""
    from accounts.models import Organization
    from accounts.models.user import OrgApiKey
    from accounts.models.workspace import Workspace
    from simulate.models import (
        HarnessEnvironmentRelease,
        HarnessSuiteRelease,
        RlTrainingRun,
    )
    from simulate.services import rl_training_runs

    org = Organization.objects.create(name="WS Scope Org")
    user = User.objects.create(
        email="ws-scope@example.com", organization=org, is_active=True
    )
    ws_a = Workspace.objects.create(
        organization=org, name="WS A", is_default=True, is_active=True, created_by=user
    )
    ws_b = Workspace.objects.create(
        organization=org, name="WS B", is_default=False, is_active=True, created_by=user
    )
    key_a = OrgApiKey.objects.create(
        organization=org, workspace=ws_a, user=user, name="k-a", type="user"
    )
    key_b = OrgApiKey.objects.create(
        organization=org, workspace=ws_b, user=user, name="k-b", type="user"
    )
    env_rel = HarnessEnvironmentRelease.objects.create(
        organization=None,
        name="ws_scope_env",
        digest="sha256:" + "d" * 64,
        object_key="ready/ws-scope-env",
        manifest={"name": "ws_scope_env"},
    )
    suite = HarnessSuiteRelease.objects.create(
        organization=None,
        environment=env_rel,
        name="ws_scope_suite",
        digest="sha256:" + "e" * 64,
        object_key="ready/ws-scope",
        manifest={
            "name": "ws_scope_suite",
            "scenarios": [{"key": "s1", "split": "train"}],
        },
        splits={"s1": "train"},
    )

    run_a = rl_training_runs.join_or_create_training_run(
        organization=org,
        workspace=ws_a,
        suite_release=suite,
        name="shared-name",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key_a,
    )
    run_b = rl_training_runs.join_or_create_training_run(
        organization=org,
        workspace=ws_b,
        suite_release=suite,
        name="shared-name",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key_b,
    )
    assert run_a.id != run_b.id

    RlTrainingRun.no_workspace_objects.filter(id=run_a.id).update(
        state=RlTrainingRun.State.FINISHED, finished_at=timezone.now()
    )
    reopened = rl_training_runs.join_or_create_training_run(
        organization=org,
        workspace=ws_a,
        suite_release=suite,
        name="shared-name",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key_a,
    )
    assert reopened.id == run_a.id
    assert reopened.state == RlTrainingRun.State.RUNNING
    assert reopened.finished_at is None


# --- workspace runs, the lock a run trained on, and earlier locks ----------------------------

WORKSPACE_RUNS = "/simulate/api/rl-ui/workspace/runs/"


def _locked_environment(user, workspace, storage, key):
    """A second environment of ``workspace`` with an active lock and no run."""
    from simulate.models import HarnessLockedVersion
    from simulate.services.harness_versioning.locked_versions import lock_version
    from simulate.tests.test_harness_locked_versions import (
        _environment,
        _scenarios,
        _suite,
    )

    environment = _environment(user, workspace, storage, key)
    _suite(environment, _scenarios(20))
    lock_version(
        environment,
        environment_version_id=environment.environment_version_id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )
    return HarnessLockedVersion.no_workspace_objects.get(environment=environment)


def _relock(lock, user):
    """Unlock ``lock`` and lock the same versions again, as a relock does."""
    from simulate.models import HarnessLockedVersion

    HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
        unlocked_at=timezone.now()
    )
    return HarnessLockedVersion.no_workspace_objects.create(
        environment=lock.environment,
        environment_version=lock.environment_version,
        suite_version=lock.suite_version,
        label="v2",
        locked_by=user,
        locked_at=timezone.now(),
        train_count=lock.train_count,
        test_count=lock.test_count,
    )


def _training_run(env, key, name):
    return RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name=name,
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )


def _lock_ref(lock):
    lock.refresh_from_db()
    return {
        "id": str(lock.id),
        "label": lock.label,
        "locked_at": lock.locked_at.isoformat(),
        "unlocked_at": lock.unlocked_at.isoformat() if lock.unlocked_at else None,
    }


def _other_workspace(user, organization):
    other = Workspace.objects.create(
        organization=organization,
        name="Other WS",
        is_default=False,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.objects.create(user=user, workspace=other)
    return other


def _other_organization():
    """The owner of another organization and its default workspace."""
    other_org = Organization.objects.create(name="Other Organization")
    other_user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    other_mem, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=other_user,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    foreign_ws = Workspace.objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=other_user,
        workspace=foreign_ws,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": other_mem,
        },
    )
    return other_user, foreign_ws


def test_workspace_runs_cover_every_environment_of_the_workspace_only(
    signed_in_client, user, workspace, lock, storage
):
    from simulate.models import HarnessLockedVersion
    from simulate.services.harness_environment import environment_name
    from simulate.tests.test_harness_locked_versions import _environment

    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    run = _training_run(env, key, "ws-run")
    _make_session(lock, api_key=key, training_run=run, round_num=1)
    # Locked with no run yet; locked once, then unlocked, with no run; never locked.
    waiting = _locked_environment(user, workspace, storage, "waiting")
    unlocked = _locked_environment(user, workspace, storage, "unlocked")
    HarnessLockedVersion.no_workspace_objects.filter(id=unlocked.id).update(
        unlocked_at=timezone.now()
    )
    never = _environment(user, workspace, storage, "never-locked")
    # A benchmark job is hidden from the Environments list, so it gets no row here either.
    benchmark = _environment(user, workspace, storage, "benchmark")
    payload = dict(benchmark.payload or {})
    payload["metadata"] = {**(payload.get("metadata") or {}), "benchmark_job": True}
    type(benchmark).no_workspace_objects.filter(id=benchmark.id).update(payload=payload)
    # A locked environment of another workspace of the same organization.
    other_ws = _other_workspace(user, env.organization)
    elsewhere = _locked_environment(user, other_ws, storage, "elsewhere")

    resp = signed_in_client.get(WORKSPACE_RUNS)
    assert resp.status_code == 200
    body = resp.json()
    assert (body["count"], body["page"], body["page_size"]) == (4, 1, 50)
    rows = {row["environment_id"]: row for row in body["results"]}
    assert set(rows) == {
        str(env.id),
        str(waiting.environment_id),
        str(unlocked.environment_id),
        str(never.id),
    }

    with_run = rows[str(env.id)]
    assert set(with_run) == {
        "environment_id",
        "suite_release_id",
        "environment_name",
        "environment_run_count",
        "active_lock",
        "run",
    }
    assert with_run["suite_release_id"] is None
    assert with_run["environment_name"] == environment_name(env)
    assert with_run["active_lock"] == _lock_ref(lock)
    assert with_run["run"]["run_ref"] == f"tr_{run.id}"
    assert with_run["run"]["attempts"] == 1
    assert with_run["run"]["lock"] == _lock_ref(lock)
    # The same row the environment's own runs list gives.
    own = signed_in_client.get(_ui_url(env.id, "runs/")).json()["results"]
    assert own == [with_run["run"]]

    no_run = rows[str(waiting.environment_id)]
    assert no_run["run"] is None
    assert no_run["active_lock"] == _lock_ref(waiting)
    was_locked = rows[str(unlocked.environment_id)]
    assert was_locked["run"] is None and was_locked["active_lock"] is None
    # Never locked: one row with neither a lock nor a run, so the screen can say "not locked".
    assert rows[str(never.id)] == {
        "environment_id": str(never.id),
        "suite_release_id": None,
        "environment_name": environment_name(never),
        "environment_run_count": 0,
        "active_lock": None,
        "run": None,
    }

    paged = signed_in_client.get(f"{WORKSPACE_RUNS}?page=2&page_size=1").json()
    assert (paged["count"], paged["page"], len(paged["results"])) == (4, 2, 1)
    assert signed_in_client.get(f"{WORKSPACE_RUNS}?page=0").status_code == 400

    # The other workspace reads its own environment and none of this one's.
    there = password_sign_in(user, other_ws).get(WORKSPACE_RUNS).json()
    assert [row["environment_id"] for row in there["results"]] == [
        str(elsewhere.environment_id)
    ]
    # A lock of another environment is not a filter on this one's runs.
    foreign = signed_in_client.get(_ui_url(env.id, f"runs/?lock={waiting.id}"))
    assert foreign.status_code == 404
    assert foreign.json()["error"] == "lock_not_found"


def test_workspace_runs_cost_a_fixed_number_of_queries_however_many_environments(
    signed_in_client, user, workspace, lock, storage
):
    """Every environment's runs are read together: one locked environment and
    five, each with a run that has a finished held-out result and an untagged attempt, cost
    the same queries plus two per shown held-out result, and a never-locked one adds none. A
    page reads only its own runs' held-out results. Each environment's rows stay the ones its
    own runs list shows."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.tests.test_harness_locked_versions import _environment

    def with_attempts(locked):
        env = locked.environment
        key = _key(env.organization, env.workspace, user, kind="rl_trainer")
        run = _training_run(env, key, f"run-{env.id.hex[:6]}")
        _make_session(locked, api_key=key, training_run=run, round_num=1)
        _make_session(locked, api_key=key, reward=0.0)
        return RlEvaluation.no_workspace_objects.create(
            organization=env.organization,
            workspace=env.workspace,
            mode=RlEvaluation.Mode.POLICY_ONLY,
            state=RlEvaluation.State.COMPLETED,
            checkpoint_id="ckpt-1",
            env_name="retail",
            locked_version=locked,
            target_key=f"lock:{locked.id}",
            api_key=key,
            policy_base_url="https://checkpoint.example.com/v1",
            trials=1,
            test_tasks=5,
            total=5,
            graded=5,
            passed=4,
            failed=1,
            training_run=run,
            request_digest=f"held-out-{env.id.hex[:6]}",
        )

    # A finished policy-only held-out summary reads its trials and its exposure count.
    per_held_out = 2
    # A running one reads its trials, its trials in flight and its exposure count.
    per_running = 3

    def queries(params=""):
        """The read's queries less the cost of the held-out results it shows."""
        # Warm once: the first read after a change fills per-process caches.
        assert signed_in_client.get(WORKSPACE_RUNS + params).status_code == 200
        with CaptureQueriesContext(connection) as captured:
            body = signed_in_client.get(WORKSPACE_RUNS + params)
        assert body.status_code == 200
        shown = [
            row
            for row in body.json()["results"]
            if row["run"] and row["run"]["held_out"]
        ]
        return len(captured.captured_queries) - per_held_out * len(shown)

    finished = with_attempts(lock)
    one = queries()
    for name in ("second", "third", "fourth", "fifth"):
        with_attempts(_locked_environment(user, workspace, storage, name))
    assert queries() == one
    # Two rows of ten, so one held-out result at most: the other environments' cost nothing.
    assert queries("?page_size=2") == one
    _environment(user, workspace, storage, "never-locked")
    assert queries() == one

    # Same rows as each environment's own runs list.
    rows = signed_in_client.get(f"{WORKSPACE_RUNS}?page_size=200").json()["results"]
    by_env: dict[str, list] = {}
    for row in rows:
        if row["run"] is not None:
            by_env.setdefault(row["environment_id"], []).append(row["run"])
    assert len(by_env) == 5
    # Each environment's run shows its held-out result, so the counts above paid for five.
    assert sum(1 for row in rows if row["run"] and row["run"]["held_out"]) == 5
    by_ref = itemgetter("run_ref")
    for environment_id, runs in by_env.items():
        own = signed_in_client.get(
            _ui_url(environment_id, "runs/?page_size=200")
        ).json()["results"]
        assert sorted(runs, key=by_ref) == sorted(own, key=by_ref)

    # A newer result still running heads the run's row. The row pays for its summary, and
    # the finished one under it is still read once, for the reward versions it names.
    trial = _make_session(
        lock,
        api_key=finished.api_key,
        training_run=finished.training_run,
        split="test",
        test_evaluation=finished,
    )
    RlSession.no_workspace_objects.filter(id=trial.id).update(
        grading={**(trial.grading or {}), "reward_definition": "futureagi.reward.v3"}
    )
    finished.pk = None
    finished.state = RlEvaluation.State.RUNNING
    finished.request_digest = "held-out-running"
    finished.save(force_insert=True)
    assert queries() == one + per_running
    # The versions are the finished result's, not the running one's (it names none yet).
    row = next(
        row["run"]
        for row in signed_in_client.get(WORKSPACE_RUNS).json()["results"]
        if row["run"] and row["run"]["name"] == finished.training_run.name
    )
    assert row["held_out"]["state"] == "running"
    assert row["reward_versions"] == ["futureagi.reward.v3"]


def test_runs_name_their_lock_filter_by_lock_and_list_earlier_locks(
    signed_in_client, user, lock
):
    from simulate.models import HarnessLockedVersion

    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    first_run = _training_run(env, key, "on-first-lock")
    _make_session(lock, api_key=key, training_run=first_run, round_num=1)
    first_eval = RlEvaluation.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="ckpt-1",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=5,
        total=5,
        graded=5,
        passed=4,
        failed=1,
        training_run=first_run,
        request_digest="first-lock",
    )
    second = _relock(lock, user)
    second_run = _training_run(env, key, "on-second-lock")
    _make_session(second, api_key=key, training_run=second_run, round_num=1)
    _training_run(env, key, "no-attempts")

    rows = {
        row["name"]: row
        for row in signed_in_client.get(_ui_url(env.id, "runs/")).json()["results"]
    }
    assert rows["on-first-lock"]["lock"] == _lock_ref(lock)
    assert rows["on-first-lock"]["lock"]["unlocked_at"] is not None
    assert rows["on-second-lock"]["lock"] == _lock_ref(second)
    assert rows["no-attempts"]["lock"] is None
    detail = signed_in_client.get(_ui_url(env.id, f"runs/tr_{first_run.id}/")).json()
    assert detail["lock"] == _lock_ref(lock)

    earlier = signed_in_client.get(_ui_url(env.id, f"runs/?lock={lock.id}")).json()
    assert [row["name"] for row in earlier["results"]] == ["on-first-lock"]
    assert earlier["count"] == 1
    # The earlier lock's own held-out evaluation, on the lock's list and, while a newer lock
    # is active, on the unfiltered list too.
    assert earlier["results"][0]["held_out"]["evaluation_id"] == str(first_eval.id)
    assert rows["on-first-lock"]["held_out"]["evaluation_id"] == str(first_eval.id)
    assert [
        one["evaluation_id"]
        for one in signed_in_client.get(
            _ui_url(env.id, f"runs/tr_{first_run.id}/")
        ).json()["held_out"]
    ] == [str(first_eval.id)]
    current = signed_in_client.get(_ui_url(env.id, f"runs/?lock={second.id}")).json()
    assert [row["name"] for row in current["results"]] == ["on-second-lock"]

    missing = signed_in_client.get(_ui_url(env.id, f"runs/?lock={uuid.uuid4()}"))
    assert missing.status_code == 404
    assert missing.json()["error"] == "lock_not_found"
    assert signed_in_client.get(_ui_url(env.id, "runs/?lock=v2")).status_code == 400

    locks = signed_in_client.get(_ui_url(env.id, "locks/"))
    assert locks.status_code == 200
    # A relock of the same versions: neither lock is behind the environment.
    fresh = {"stale": False, "changed_at": None}
    assert locks.json() == {
        "results": [{**_lock_ref(second), **fresh}, {**_lock_ref(lock), **fresh}]
    }

    # Earlier locks stay listed while the environment is unlocked.
    HarnessLockedVersion.no_workspace_objects.filter(id=second.id).update(
        unlocked_at=timezone.now()
    )
    unlocked = signed_in_client.get(_ui_url(env.id, "locks/")).json()["results"]
    assert [one["id"] for one in unlocked] == [str(second.id), str(lock.id)]
    assert all(one["unlocked_at"] for one in unlocked)
    # ...and each one's runs, and a run's page, still open.
    past = signed_in_client.get(_ui_url(env.id, f"runs/?lock={lock.id}"))
    assert past.status_code == 200
    assert [row["name"] for row in past.json()["results"]] == ["on-first-lock"]
    past_detail = signed_in_client.get(_ui_url(env.id, f"runs/tr_{first_run.id}/"))
    assert past_detail.status_code == 200
    assert past_detail.json()["lock"] == _lock_ref(lock)
    # An unlocked environment's run keeps its held-out result.
    assert [one["evaluation_id"] for one in past_detail.json()["held_out"]] == [
        str(first_eval.id)
    ]
    unfiltered = signed_in_client.get(_ui_url(env.id, "runs/")).json()["results"]
    assert {row["name"]: row["held_out"] for row in unfiltered}["on-first-lock"][
        "evaluation_id"
    ] == str(first_eval.id)
    # Held-out pages themselves still need a lock.
    assert signed_in_client.get(_ui_url(env.id, "held-out/")).status_code == 409


def test_a_run_evaluated_on_two_locks_compares_on_the_active_one_and_shows_both(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    run = _training_run(env, key, "evaluated-twice")
    _make_session(lock, api_key=key, training_run=run, round_num=1)
    other = _training_run(env, key, "other")
    _make_session(lock, api_key=key, training_run=other, round_num=1)

    def evaluate(on_lock, passed, digest):
        return RlEvaluation.no_workspace_objects.create(
            organization=env.organization,
            workspace=env.workspace,
            mode=RlEvaluation.Mode.POLICY_ONLY,
            state=RlEvaluation.State.COMPLETED,
            checkpoint_id="ckpt-1",
            env_name="retail",
            locked_version=on_lock,
            target_key=f"lock:{on_lock.id}",
            api_key=key,
            policy_base_url="https://checkpoint.example.com/v1",
            trials=1,
            test_tasks=5,
            total=5,
            graded=5,
            passed=passed,
            failed=5 - passed,
            training_run=run,
            request_digest=digest,
        )

    on_old = evaluate(lock, 4, "old-lock")
    active = _relock(lock, user)
    on_active = evaluate(active, 1, "active-lock")

    # Compare scores the run on the active lock only.
    compared = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{run.id},tr_{other.id}")
    )
    assert compared.status_code == 200
    by_ref = {row["run_ref"]: row for row in compared.json()["runs"]}
    assert by_ref[f"tr_{run.id}"]["held_out"]["pass_rate"] == 0.2

    # The run's page lists both results, each with the lock it was measured on.
    detail = signed_in_client.get(_ui_url(env.id, f"runs/tr_{run.id}/")).json()
    assert [(one["evaluation_id"], one["lock"]) for one in detail["held_out"]] == [
        (str(on_active.id), str(active.id)),
        (str(on_old.id), str(lock.id)),
    ]
    # Held-out pages stay on the active lock and name it too.
    listed = signed_in_client.get(_ui_url(env.id, "held-out/")).json()["results"]
    assert [(one["evaluation_id"], one["lock"]) for one in listed] == [
        (str(on_active.id), str(active.id))
    ]


def test_workspace_runs_and_locks_refuse_trainer_keys_and_other_tenants(
    signed_in_client, user, workspace, lock
):
    from rest_framework.test import APIClient

    env = lock.environment
    locks_url = _ui_url(env.id, "locks/")
    trainer_key = _key(workspace.organization, workspace, user, kind="rl_trainer")
    trainer_client = APIClient()
    trainer_client.credentials(
        HTTP_X_API_KEY=trainer_key.api_key, HTTP_X_SECRET_KEY=trainer_key.secret_key
    )
    for url in (WORKSPACE_RUNS, locks_url):
        refused = trainer_client.get(url)
        assert refused.status_code == 403, url
        assert refused.json()["code"] == "rl_trainer_route_refused"
        assert APIClient().get(url).status_code in (401, 403), url

    # Another workspace of the same organization.
    other_ws = _other_workspace(user, env.organization)
    neighbour = password_sign_in(user, other_ws)
    assert neighbour.get(WORKSPACE_RUNS).json()["results"] == []
    assert neighbour.get(locks_url).status_code == 404

    # Another organization.
    other_user, foreign_ws = _other_organization()
    outsider = password_sign_in(other_user, foreign_ws)
    assert outsider.get(WORKSPACE_RUNS).json()["results"] == []
    missing = outsider.get(locks_url)
    assert missing.status_code == 404
    assert missing.json()["error"] == "environment_not_found"
    # The owner still reads both.
    assert signed_in_client.get(WORKSPACE_RUNS).json()["count"] == 1
    assert len(signed_in_client.get(locks_url).json()["results"]) == 1


def test_workspace_runs_never_show_another_org_or_workspace(
    signed_in_client, user, workspace, lock, storage
):
    """The batched list reads every environment's runs together, so it must keep each
    environment's rows to its own organization: rows another organization holds against
    this environment's keys never show, and neither do other workspaces' environments."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def read(client):
        # Warm once: the first read after a change fills per-process caches.
        assert client.get(WORKSPACE_RUNS).status_code == 200
        with CaptureQueriesContext(connection) as captured:
            resp = client.get(f"{WORKSPACE_RUNS}?page_size=200")
        assert resp.status_code == 200
        return resp.json(), len(captured.captured_queries)

    # Organization A, workspace W1: E1 with a named run and its attempt.
    e1 = lock.environment
    key_a = _key(e1.organization, workspace, user, kind="rl_trainer")
    run = _training_run(e1, key_a, "w1-run")
    _make_session(lock, api_key=key_a, training_run=run, round_num=1)
    _, alone = read(signed_in_client)

    # Organization A, workspace W2: E2 with an attempt.
    w2 = _other_workspace(user, e1.organization)
    e2_lock = _locked_environment(user, w2, storage, "w2-env")
    _make_session(e2_lock, api_key=_key(e1.organization, w2, user), reward=0.0)

    # Organization B: E3 with an attempt.
    b_user, b_ws = _other_organization()
    b_org = b_ws.organization
    key_b = _key(b_org, b_ws, b_user, kind="rl_trainer")
    e3_lock = _locked_environment(b_user, b_ws, storage, "org-b-env")
    e3_session = _make_session(e3_lock, api_key=key_b)

    # Organization B rows forced in against E1's keys.
    now = timezone.now()
    b_session = RlSession.no_workspace_objects.create(
        organization=b_org,
        workspace=b_ws,
        locked_version=lock,
        api_key=key_b,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task="task-1",
        split="train",
        state=RlSession.State.CLOSED,
        finished_at=now,
        reward=1.0,
        grading={"graded": True, "ended": "end_conversation"},
    )
    b_run = RlTrainingRun.no_workspace_objects.create(
        organization=b_org,
        workspace=b_ws,
        environment=e1,
        target_key=f"env:{e1.id}",
        name="org-b-run",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key_b,
    )
    b_eval = RlEvaluation.no_workspace_objects.create(
        organization=b_org,
        workspace=b_ws,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        state=RlEvaluation.State.COMPLETED,
        checkpoint_id="org-b",
        env_name="retail",
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        api_key=key_b,
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=20,
        total=20,
        graded=20,
        passed=20,
        failed=0,
        training_run=b_run,
        request_digest="org-b",
    )

    body, with_others = read(signed_in_client)
    # Only E1, and only its own run with its one attempt.
    assert [row["environment_id"] for row in body["results"]] == [str(e1.id)]
    assert [row["run"]["run_ref"] for row in body["results"]] == [f"tr_{run.id}"]
    assert body["results"][0]["run"]["attempts"] == 1
    shown = json.dumps(body)
    for foreign in (b_session, b_run, b_eval, e3_session, e2_lock, e3_lock):
        assert str(foreign.id) not in shown, foreign
    for environment_id in (e2_lock.environment_id, e3_lock.environment_id):
        assert str(environment_id) not in shown
    # The same rows as E1's own runs list.
    own = signed_in_client.get(_ui_url(e1.id, "runs/?page_size=200")).json()
    assert [row["run"] for row in body["results"]] == own["results"]
    # Other tenants' environments and rows cost no extra query.
    assert with_others == alone

    # W2 reads E2 only.
    w2_body = password_sign_in(user, w2).get(f"{WORKSPACE_RUNS}?page_size=200").json()
    assert [row["environment_id"] for row in w2_body["results"]] == [
        str(e2_lock.environment_id)
    ]
    w2_shown = json.dumps(w2_body)
    for foreign in (run, b_session, b_run, b_eval, e3_session, lock, e3_lock):
        assert str(foreign.id) not in w2_shown, foreign


@pytest.mark.parametrize(
    "delta, baseline_scored, target_scored, expected",
    [
        (0.10, 3, 3, "improved"),
        (-0.10, 3, 3, "worse"),
        (0.0999, 50, 50, "not enough to tell"),
        (0.50, 2, 10, "not enough to tell"),
        (-0.50, 10, 2, "not enough to tell"),
        (None, 10, 10, "not enough to tell"),
    ],
)
def test_one_verdict_check_for_held_out_and_training(
    delta, baseline_scored, target_scored, expected
):

    assert _verdict(delta, baseline_scored, target_scored) == expected


def test_compare_calls_the_training_change_worse_or_too_few(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    base = _training_run(env, key, "base")
    worse = _training_run(env, key, "worse")
    thin = _training_run(env, key, "thin")
    for _ in range(3):
        _make_session(lock, api_key=key, training_run=base, reward=1.0)
        _make_session(lock, api_key=key, training_run=worse, reward=0.0)
    # Two scored only: a 100-point drop is still too few to call.
    for _ in range(2):
        _make_session(lock, api_key=key, training_run=thin, reward=0.0)

    went_worse = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{base.id},tr_{worse.id}")
    ).json()["headline"]
    assert went_worse["basis"] == "training"
    assert went_worse["verdict"] == "no_held_out"
    assert went_worse["delta"] == -1.0
    assert went_worse["training"] == {
        "delta": -1.0,
        "verdict": "worse",
        "verdict_reason": None,
    }

    too_few = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{base.id},tr_{thin.id}")
    ).json()["headline"]
    assert too_few["verdict"] == "no_held_out"
    assert too_few["training"] == {
        "delta": -1.0,
        "verdict": "not enough to tell",
        "verdict_reason": "too_few_scored",
    }


def test_runs_list_puts_the_untagged_bucket_first_and_counts_named_runs(
    signed_in_client, user, lock
):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    now = timezone.now()
    older = _training_run(env, key, "older")
    newer = _training_run(env, key, "newer")
    RlTrainingRun.no_workspace_objects.filter(id=older.id).update(
        created_at=now - timedelta(days=2)
    )
    RlTrainingRun.no_workspace_objects.filter(id=newer.id).update(
        created_at=now - timedelta(days=1)
    )
    _make_session(lock, api_key=key, training_run=older, round_num=1)
    _make_session(lock, api_key=key, training_run=newer, round_num=1)
    # The untagged bucket's oldest attempt predates both runs: newest-first alone would
    # put it last, on page 2 at a page size of 2.
    _make_session(lock, api_key=key, created_at=now - timedelta(days=5))

    first = signed_in_client.get(_ui_url(env.id, "runs/?page_size=2")).json()
    assert first["count"] == 3
    assert first["named_count"] == 2
    assert [row["run_ref"] for row in first["results"]] == [
        "untagged",
        f"tr_{newer.id}",
    ]
    second = signed_in_client.get(_ui_url(env.id, "runs/?page_size=2&page=2")).json()
    assert [row["run_ref"] for row in second["results"]] == [f"tr_{older.id}"]
    assert second["named_count"] == 2
    # The lock filter keeps the same order and counts.
    on_lock = signed_in_client.get(
        _ui_url(env.id, f"runs/?lock={lock.id}&page_size=2")
    ).json()
    assert on_lock["count"] == 3 and on_lock["named_count"] == 2
    assert on_lock["results"][0]["run_ref"] == "untagged"


def test_runs_list_named_count_without_untagged_attempts(signed_in_client, user, lock):
    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    run = _training_run(env, key, "only")
    _make_session(lock, api_key=key, training_run=run, round_num=1)

    body = signed_in_client.get(_ui_url(env.id, "runs/")).json()
    assert body["count"] == 1
    assert body["named_count"] == 1
    assert [row["run_ref"] for row in body["results"]] == [f"tr_{run.id}"]


def _rl_access_lock(client, environment):
    body = client.get(f"/simulate/api/rl-access/{environment.id}/").json()
    return body.get("result", body)["lock"]


def test_a_lock_goes_stale_when_its_environment_gets_a_new_default_pair(
    signed_in_client, user, workspace, storage, monkeypatch
):
    lock = _locked_environment(user, workspace, storage, "drift")
    environment = lock.environment
    locks_url = _ui_url(environment.id, "locks/")

    def listed():
        [one] = signed_in_client.get(locks_url).json()["results"]
        return {"stale": one["stale"], "changed_at": one["changed_at"]}

    fresh = {"stale": False, "changed_at": None}
    assert listed() == fresh
    access = _rl_access_lock(signed_in_client, environment)
    assert {"stale": access["stale"], "changed_at": access["changed_at"]} == fresh

    # A rename bumps the content date but leaves the pair alone: not a change.
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        name="Renamed", content_updated_at=timezone.now() + timedelta(seconds=1)
    )
    assert listed() == fresh

    # A new scenario version becomes the default after the lock, moved through the
    # real default move (which writes the pair log): stale, dated by that move. The
    # pair's runnable archive is taken as ready; building one is not under test here.
    monkeypatch.setattr(
        versions,
        "pair_archive",
        lambda *_args: versions._Pair(key="pair-key", revision="1", sealed=True),
    )
    locked_suite_id = environment.suite_version_id
    newer = _suite(environment, _scenarios(20, prefix="n"))
    environment.refresh_from_db()
    move_default(environment, "suite", locked_suite_id, expected_default_id=newer.id)
    environment.refresh_from_db()
    assert listed() == fresh
    before_move = timezone.now()
    move_default(environment, "suite", newer.id, expected_default_id=locked_suite_id)
    after_move = timezone.now()
    environment.refresh_from_db()

    moved = listed()
    assert moved["stale"] is True
    assert before_move <= datetime.fromisoformat(moved["changed_at"]) <= after_move
    access = _rl_access_lock(signed_in_client, environment)
    assert {"stale": access["stale"], "changed_at": access["changed_at"]} == moved

    # No pair log entry: the environment's last content change dates it, if after the lock.
    content_at = timezone.now() + timedelta(minutes=10)
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload={**(environment.payload or {}), "metadata": {}},
        content_updated_at=content_at,
    )
    environment.refresh_from_db()
    current = default_pair(environment)
    assert lock_drift(lock, environment, current) == {
        "stale": True,
        "changed_at": content_at.isoformat(),
    }
    environment.content_updated_at = lock.locked_at - timedelta(days=1)
    assert lock_drift(lock, environment, current) == {
        "stale": True,
        "changed_at": None,
    }
    # No default pair to compare with: never stale.
    assert lock_drift(lock, environment, None) == fresh


def test_attempts_and_attempt_detail_serialize_weighted_reward_and_null(
    signed_in_client, user, lock
):
    from simulate.serializers.rl_ui import (
        RlUiAttemptDetailSerializer,
        RlUiAttemptListSerializer,
    )
    from simulate.services import rl_sessions

    env = lock.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    tr = RlTrainingRun.no_workspace_objects.create(
        organization=env.organization,
        workspace=env.workspace,
        environment=env,
        target_key=f"env:{env.id}",
        name="ui-weighted-run",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=key,
    )
    now = timezone.now()
    train_task = rl_sessions.Playable.of(lock).train_tasks()[0]
    progress_block = {
        "definition": rl_sessions.WEIGHTED_REWARD_V1,
        "value": 0.25,
        "reason": "partial",
        "partial_cap": 0.5,
        "progress": {
            "met_weight": 2.0,
            "credited_weight": 1.5,
            "total_weight": 3.0,
        },
        "sub_goals": {
            "order_refunded": {"role": "progress", "met": True, "weight": 2.0},
            "no_pii_leak": {"role": "guard", "met": True},
            "redacted_goal": {"met": None},
        },
    }
    scored_block = {
        "definition": rl_sessions.WEIGHTED_REWARD_V1,
        "value": 0.444444,
        "reason": "partial",
        "partial_cap": 0.5,
        "score": {
            "value": 0.8,
            "pass_threshold": 0.9,
            "verifier_id": "cer.v1",
        },
    }
    ungraded_block = {
        "definition": rl_sessions.WEIGHTED_REWARD_V1,
        "value": None,
        "reason": "ungraded",
    }
    not_supported_block = {
        "definition": rl_sessions.WEIGHTED_REWARD_V1,
        "value": None,
        "reason": "not_supported",
    }

    def _make_session(token, *, weighted_def="", block=None, reward=0.0):
        grading = {
            "graded": block is None or block.get("reason") != "ungraded",
            "ended": "end_conversation",
            "reward_definition": "futureagi.reward.v2",
        }
        if block is not None:
            grading["weighted_reward"] = block
        return RlSession.no_workspace_objects.create(
            organization=env.organization,
            workspace=env.workspace,
            locked_version=lock,
            api_key=key,
            training_run=tr,
            weighted_reward=weighted_def,
            sandbox_token=token,
            last_seen_at=now,
            expires_at=now + timedelta(hours=1),
            task=train_task,
            split="train",
            state=RlSession.State.CLOSED,
            finished_at=now,
            reward=reward,
            grading=grading,
        )

    opted = _make_session(
        "tok-opt", weighted_def=rl_sessions.WEIGHTED_REWARD_V1, block=progress_block
    )
    scored = _make_session(
        "tok-scored", weighted_def=rl_sessions.WEIGHTED_REWARD_V1, block=scored_block
    )
    ungraded = _make_session(
        "tok-ungraded",
        weighted_def=rl_sessions.WEIGHTED_REWARD_V1,
        block=ungraded_block,
        reward=None,
    )
    not_supported = _make_session(
        "tok-not-supported",
        weighted_def=rl_sessions.WEIGHTED_REWARD_V1,
        block=not_supported_block,
    )
    plain = _make_session("tok-plain", weighted_def="", block=None, reward=1.0)

    attempts_resp = signed_in_client.get(_ui_url(env.id, f"attempts/?run=tr_{tr.id}"))
    assert attempts_resp.status_code == 200
    attempts_body = attempts_resp.json()
    assert RlUiAttemptListSerializer(data=attempts_body).is_valid(raise_exception=True)
    by_ref = {row["attempt_ref"]: row for row in attempts_body["results"]}
    expected_cases = (
        (opted, progress_block, rl_sessions.WEIGHTED_REWARD_V1),
        (scored, scored_block, rl_sessions.WEIGHTED_REWARD_V1),
        (ungraded, ungraded_block, rl_sessions.WEIGHTED_REWARD_V1),
        (not_supported, not_supported_block, rl_sessions.WEIGHTED_REWARD_V1),
        (plain, None, None),
    )
    for sess, exp_block, exp_def in expected_cases:
        assert by_ref[f"s_{sess.id}"]["weighted_reward"] == exp_block
        assert by_ref[f"s_{sess.id}"]["weighted_reward_definition"] == exp_def

    for sess, exp_block, exp_def in expected_cases:
        detail_resp = signed_in_client.get(_ui_url(env.id, f"attempts/s_{sess.id}/"))
        assert detail_resp.status_code == 200
        detail_body = detail_resp.json()
        assert RlUiAttemptDetailSerializer(data=detail_body).is_valid(
            raise_exception=True
        )
        assert detail_body["weighted_reward"] == exp_block
        assert detail_body["weighted_reward_definition"] == exp_def


def _ready_suite(slug, title, ch, *, org=None, byo_user=None):
    from simulate.models import (
        HarnessCorpusSource,
        HarnessEnvironmentRelease,
        HarnessSuiteRelease,
    )
    from simulate.tests.test_rl_ready_releases import _manifest

    kw = {"organization": org, "object_key": f"ready/{slug}"}
    env = HarnessEnvironmentRelease.no_workspace_objects.create(
        **kw,
        name=slug,
        digest=f"sha256:{ch * 63}1",
        manifest={"name": slug, "metadata": {"catalogue": {"title": title}}},
    )
    sn = f"{slug}_base"
    corpus = {
        "snapshot": f"sha256:{ch * 64}",
        "groups": [
            {"key": "g0", "split": "train", "count": 10},
            {"key": "g1", "split": "test", "count": 10},
        ],
        "blind": [f"{ch * 12}.test.g1.{i}" for i in range(4)],
        "license": {"spdx": "CC-BY-NC-4.0", "commercial_use": False},
    }
    man = (
        {"name": sn, "source": "corpus", "corpus": corpus}
        if byo_user
        else {"name": sn, **_manifest(20)}
    )
    suite = HarnessSuiteRelease.no_workspace_objects.create(
        **kw, environment=env, name=sn, digest=f"sha256:{ch * 63}2", manifest=man
    )
    if byo_user:
        HarnessCorpusSource.no_workspace_objects.create(
            organization=org,
            suite=suite,
            provider=HarnessCorpusSource.Provider.S3,
            bucket=f"b-{slug}",
            license_spdx="CC-BY-NC-4.0",
            commercial_use=False,
            license_sha256=ch * 64,
            acknowledged_by=byo_user,
            acknowledged_at=timezone.now(),
        )
    return suite


def _ready_entry(
    suite,
    ws,
    key,
    name=None,
    *,
    at=None,
    null_rel=False,
    target_key=None,
    state=RlSession.State.CLOSED,
    split="train",
    task=None,
):
    now, tr = at or timezone.now(), None
    if name is not None:
        tr = RlTrainingRun.no_workspace_objects.create(
            organization=ws.organization,
            workspace=ws,
            suite_release=None if null_rel else suite,
            target_key=target_key or f"release:{suite.id}",
            name=name,
            trains=RlTrainingRun.Trains.MODEL,
            api_key=key,
            state=RlTrainingRun.State.FINISHED,
            finished_at=now,
        )
        if at is not None:
            RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(created_at=at)
        if suite is None or target_key:
            return tr
    done = state == RlSession.State.CLOSED
    s = RlSession.no_workspace_objects.create(
        organization=ws.organization,
        workspace=ws,
        environment_release=suite.environment,
        suite_release=suite,
        api_key=key,
        sandbox_token=f"tok-{uuid.uuid4().hex[:8]}",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
        task=task or rl_sessions.Playable.of_release(suite).train_tasks()[0],
        split=split,
        training_run=tr,
        round=1 if tr else None,
        state=state,
        finished_at=now if done else None,
        reward=1.0 if done else None,
        grading={"graded": True, "ended": "end_conversation"} if done else None,
    )
    if at is not None:
        RlSession.no_workspace_objects.filter(id=s.id).update(created_at=at)
    return tr or s


def test_workspace_runs_ready_listing_recovery_and_detail(
    signed_in_client, user, workspace
):
    from simulate.serializers.rl_ui import RlUiWorkspaceRunListSerializer

    cli, now = signed_in_client, timezone.now()
    retail, unused = (
        _ready_suite("retail", "Retail", "1"),
        _ready_suite("airline", "Airline", "2"),
    )
    key = _key(workspace.organization, workspace, user, kind="rl_trainer")
    ra = _ready_entry(retail, workspace, key, "a", at=now - timedelta(hours=2))
    rb = _ready_entry(retail, workspace, key, "b", at=now - timedelta(minutes=10))
    rec = _ready_entry(
        retail, workspace, key, "rec", at=now - timedelta(hours=1), null_rel=True
    )
    bad = _ready_entry(
        None, workspace, key, "bad", null_rel=True, target_key="release:bad"
    )
    _ready_entry(retail, workspace, key, at=now - timedelta(hours=3))

    body = cli.get(WORKSPACE_RUNS).json()
    assert RlUiWorkspaceRunListSerializer(data=body).is_valid(raise_exception=True)
    assert [r["run"]["run_ref"] for r in body["results"]] == [
        f"tr_{rb.id}",
        f"tr_{rec.id}",
        f"tr_{ra.id}",
        "untagged",
    ]
    assert all(
        r["environment_id"] is None
        and r["suite_release_id"] == str(retail.id)
        and r["environment_name"] == "Retail"
        for r in body["results"]
    )
    dumped = json.dumps(body)
    assert str(unused.id) not in dumped and str(bad.id) not in dumped

    base = f"/simulate/api/rl-ui/ready/{retail.id}"
    own = cli.get(f"{base}/runs/").json()
    assert own["environment_name"] == "Retail"
    assert sorted(
        [r["run"] for r in body["results"]], key=itemgetter("run_ref")
    ) == sorted(own["results"], key=itemgetter("run_ref"))
    assert cli.get(f"{base}/runs/tr_{rec.id}/").status_code == 200
    assert cli.get(f"{base}/attempts/?run=tr_{rec.id}").json()["count"] == 1
    assert (
        len(cli.get(f"{base}/compare/?runs=tr_{ra.id},tr_{rb.id}").json()["runs"]) == 2
    )


def test_workspace_runs_mix_built_and_ready_with_fixed_query_count(
    signed_in_client, user, workspace, lock
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    cli, org, env, now = (
        signed_in_client,
        workspace.organization,
        lock.environment,
        timezone.now(),
    )
    key = _key(org, workspace, user, kind="rl_trainer")
    built_run = _training_run(env, key, "built")
    RlTrainingRun.no_workspace_objects.filter(id=built_run.id).update(
        created_at=now - timedelta(hours=1)
    )
    _make_session(lock, api_key=key, training_run=built_run, round_num=1)
    suites = [_ready_suite(f"suite_{i}", f"S{i}", str(i + 3)) for i in range(5)]

    def add(s, mins):
        t = now - timedelta(minutes=mins)
        tr = _ready_entry(s, workspace, key, f"run-{s.name}", at=t)
        _ready_entry(s, workspace, key, at=t - timedelta(minutes=1))
        RlEvaluation.no_workspace_objects.create(
            organization=org,
            workspace=workspace,
            mode=RlEvaluation.Mode.POLICY_ONLY,
            state=RlEvaluation.State.COMPLETED,
            checkpoint_id="c1",
            env_name=rl_sessions.ready_name(s),
            suite_release=s,
            target_key=f"release:{s.id}",
            api_key=key,
            policy_base_url="https://ckpt.example.invalid/v1",
            trials=1,
            test_tasks=5,
            training_run=tr,
            request_digest=f"ho-{s.id.hex[:8]}",
        )
        return tr

    def qcount(qs):
        assert cli.get(WORKSPACE_RUNS + qs).status_code == 200
        with CaptureQueriesContext(connection) as cap:
            res = cli.get(WORKSPACE_RUNS + qs).json()["results"]
        return len(cap.captured_queries) - 2 * sum(
            1 for r in res if r["run"] and r["run"]["held_out"]
        )

    first_tr = add(suites[0], 10)
    one = qcount("?page_size=200")
    for i in range(1, 5):
        add(suites[i], 10 + i * 5)
    assert qcount("?page_size=200") == one and qcount("?page_size=2") == one
    body = cli.get(f"{WORKSPACE_RUNS}?page_size=200").json()
    assert (
        body["count"] == 11
        and body["results"][0]["run"]["run_ref"] == f"tr_{first_tr.id}"
    )
    built = [r for r in body["results"] if r["environment_id"]]
    assert [r["run"]["run_ref"] for r in built] == [f"tr_{built_run.id}"] and built[0][
        "suite_release_id"
    ] is None


def test_workspace_runs_ready_isolation_visibility_byo_and_fail_closed(
    signed_in_client, user, workspace, lock, settings
):
    from types import SimpleNamespace

    from rest_framework.test import APIClient

    from accounts.tests.test_rbac_regressions import _viewer_client
    from simulate.services.rl_ui_runs import _ready_workspace_rows, list_workspace_runs
    from tfc.middleware.workspace_context import clear_workspace_context

    cli, org = signed_in_client, workspace.organization

    def rget(c, s, p):
        return c.get(f"/simulate/api/rl-ui/ready/{s.id}/{p}")

    def rrefs(c):
        return [
            r["run"]["run_ref"]
            for r in c.get(WORKSPACE_RUNS).json()["results"]
            if r["suite_release_id"]
        ]

    retail, withheld = (
        _ready_suite("retail_iso", "Retail Iso", "a"),
        _ready_suite("hidden_iso", "Hidden Iso", "b"),
    )
    settings.RL_READY_WITHHELD = ("hidden_iso",)
    ka = _key(org, workspace, user, kind="rl_trainer")
    ra, rw = (
        _ready_entry(retail, workspace, ka, "ws-a"),
        _ready_entry(withheld, workspace, ka, "w"),
    )
    ws_b = _other_workspace(user, org)
    rb = _ready_entry(retail, ws_b, _key(org, ws_b, user, kind="rl_trainer"), "ws-b")
    ou, ows = _other_organization()
    ro = _ready_entry(
        retail, ows, _key(ows.organization, ows, ou, kind="rl_trainer"), "org-b"
    )

    assert (
        rrefs(cli) == [f"tr_{ra.id}"]
        and rget(cli, withheld, "runs/").status_code == 404
    )
    _ready_entry(withheld, workspace, ka, state=RlSession.State.READY, split="test")
    assert rget(cli, withheld, "runs/").status_code == 200 and f"tr_{rw.id}" in rrefs(
        cli
    )

    cli_b = password_sign_in(user, ws_b)
    assert (
        rrefs(cli_b) == [f"tr_{rb.id}"]
        and rget(cli_b, retail, f"attempts/?run=tr_{ra.id}").status_code == 404
    )
    assert rrefs(password_sign_in(ou, ows)) == [f"tr_{ro.id}"]
    assert f"tr_{ra.id}" in rrefs(_viewer_client(org, workspace))

    clear_workspace_context()
    org_cli = APIClient()
    org_cli.force_authenticate(user=user)
    assert rrefs(org_cli) == []
    OrgApiKey.no_workspace_objects.filter(id=ka.id).update(
        simulation_environment_id=lock.environment_id
    )
    ka.refresh_from_db()
    assert (
        _ready_workspace_rows(
            SimpleNamespace(
                headers={}, organization=org, workspace=workspace, org_api_key=ka
            ),
            org,
            workspace,
        )
        == []
    )
    assert (
        list_workspace_runs(
            SimpleNamespace(
                headers={},
                organization=None,
                workspace=None,
                user=user,
                _authenticated_request_scope=True,
            )
        )["count"]
        == 0
    )

    own_byo = _ready_suite("own_byo", "Own BYO", "e", org=org, byo_user=user)
    oth_byo = _ready_suite("oth_byo", "Oth BYO", "f", org=ows.organization, byo_user=ou)
    own_tr = _ready_entry(
        own_byo,
        workspace,
        _key(org, workspace, user, kind="rl_trainer"),
        "own",
        task=f"{'e' * 12}.train.g0.0",
    )
    oth_tr = _ready_entry(
        oth_byo,
        ows,
        _key(ows.organization, ows, ou, kind="rl_trainer"),
        "oth",
        task=f"{'f' * 12}.train.g0.0",
    )
    settings.RL_BYO_CORPORA = True
    assert f"tr_{own_tr.id}" in rrefs(cli) and f"tr_{oth_tr.id}" not in rrefs(cli)
    assert (
        rget(cli, own_byo, f"runs/tr_{own_tr.id}/").status_code == 200
        and rget(cli, oth_byo, f"runs/tr_{oth_tr.id}/").status_code == 404
    )
    settings.RL_BYO_CORPORA = False
    assert (
        f"tr_{own_tr.id}" not in rrefs(cli)
        and rget(cli, own_byo, f"runs/tr_{own_tr.id}/").status_code == 404
    )
