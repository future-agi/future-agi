"""Regression tests for RL front-door, UI, evaluation, serializer, and key cleanup fixes."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import OrgApiKey
from accounts.models.workspace import Workspace
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
    HarnessSuiteRelease,
    HostedHarnessJob,
    RlEvaluation,
    RlEvaluationTrial,
    RlSession,
    RlTrainingRun,
)
from simulate.models.harness_versioning import HashKind
from simulate.serializers.harness_benchmark import (
    HarnessBenchmarkCatalogEntrySerializer,
)
from simulate.serializers.harness_environment import (
    HarnessEnvironmentFieldsSerializer,
    HarnessVersionsSerializer,
)
from simulate.serializers.harness_image_world import HarnessImageWorldResponseSerializer
from simulate.serializers.harness_release import HarnessReleaseSerializer
from simulate.serializers.harness_starting_records import (
    HarnessStartingRecordSerializer,
)
from simulate.serializers.rl_access import RlAccessResponseSerializer
from simulate.serializers.rl_ui import RlUiAttemptReplayItemSerializer
from simulate.services import (
    hosted_harness,
    rl_corpora,
    rl_evaluations,
    rl_sessions,
    rl_ui_runs,
)
from simulate.services.harness_versioning.locked_versions import lock_version
from simulate.tests.test_harness_locked_versions import (
    _environment,
    _scenarios,
    _suite,
)
from simulate.tests.test_rl_front_door import (
    BASE,
    ENV,
    _call,
    _content,
    _events,
    _key,
    _open,
    provider,
)
from simulate.tests.test_rl_path_b import KEY
from simulate.tests.test_rl_ui_endpoints import (
    WORKSPACE_RUNS,
    _held_out_result,
    _make_session,
    _relock,
    _training_run,
    _ui_url,
)
from simulate.views.rl_front_door import TaskRangeView
from tfc.utils.serializer_fields import JsonValueField

__all__ = ["provider"]

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


def _publish_second_lock_same_release_name(
    user, workspace, storage, existing_lock: HarnessLockedVersion, *, key: str = "env-b"
) -> HarnessLockedVersion:
    """Create a second locked environment sharing the same published release name."""
    environment = _environment(user, workspace, storage, key)
    _suite(environment, _scenarios(20))
    lock_version(
        environment,
        environment_version_id=environment.environment_version_id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )
    second_lock = HarnessLockedVersion.no_workspace_objects.get(environment=environment)
    second_env_digest = "sha256:" + "d" * 64
    second_suite_digest = "sha256:" + "c" * 64
    env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=environment.organization,
        digest=second_env_digest,
        name=ENV,
        object_key="releases/env-b",
        manifest={},
    )
    HarnessSuiteRelease.no_workspace_objects.create(
        organization=environment.organization,
        environment=env_release,
        digest=second_suite_digest,
        name="v1",
        object_key="releases/suite-b",
        manifest={},
    )
    second_lock.environment_version.hash_kind = HashKind.RELEASE
    second_lock.environment_version.hash = second_env_digest
    second_lock.environment_version.save(update_fields=["hash_kind", "hash"])
    second_lock.suite_version.hash_kind = HashKind.RELEASE
    second_lock.suite_version.hash = second_suite_digest
    second_lock.suite_version.save(update_fields=["hash_kind", "hash"])
    # Make sure second_lock is strictly newer than existing_lock.
    HarnessLockedVersion.no_workspace_objects.filter(id=second_lock.id).update(
        locked_at=existing_lock.locked_at + timedelta(minutes=5)
    )
    second_lock.refresh_from_db()
    return second_lock


# --- 1. /create index validation before booting a sandbox ----------------------------


@pytest.mark.parametrize("index", [-1, 9999, "0", 1.5, True, None])
def test_create_rejects_bad_index_on_sealed_lock_before_booting(
    trainer, lock, provider, index
):
    sid = _open(trainer)
    response = _call(
        trainer, "post", "/create", sid, {"split": "train", "index": index}
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_index"
    assert provider.server is None


def test_check_create_validates_index_on_lazy_corpus_without_materializing():
    big_roster = rl_corpora.CorpusRoster(
        snapshot="6c5e1f3ffdaf" + "0" * 52,
        groups=[
            {
                "key": "en.asr",
                "split": "train",
                "labels": {"lang": "en"},
                "count": 15_000,
            },
            {"key": "en.asr", "split": "test", "labels": {"lang": "en"}, "count": 50},
        ],
        blind=["6c5e1f3ffdaf.test.en.asr.0"],
    )
    playable = rl_sessions.Playable(
        lock=None,
        roster=big_roster,
        environment_release=SimpleNamespace(
            name="big_asr", digest="sha256:" + "a" * 64
        ),
        suite_release=SimpleNamespace(
            name="v1",
            digest="sha256:" + "b" * 64,
            environment=SimpleNamespace(name="big_asr", digest="sha256:" + "a" * 64),
        ),
    )

    with patch.object(
        big_roster, "train", side_effect=AssertionError("must not materialize corpus")
    ):
        for bad_index in (-1, 15_000, "0", True, None):
            with pytest.raises(rl_sessions.HostedHarnessError) as exc_info:
                rl_sessions.check_create(
                    {"split": "train", "index": bad_index}, playable
                )
            assert exc_info.value.status_code == 400
            assert exc_info.value.code == "invalid_index"

        vetted = rl_sessions.check_create({"split": "train", "index": 0}, playable)
        assert vetted == {"split": "train", "index": 0}


# --- 2. /task_range accepts both end and stop ----------------------------------------


def test_task_range_accepts_end_and_stop_and_rejects_conflicting_bounds(
    trainer, lock, provider
):
    expected_train = rl_sessions.Playable.of(lock).train_tasks()
    assert len(expected_train) >= 4

    r_end = trainer.post(
        f"{BASE}/{ENV}/task_range",
        data=json.dumps({"split": "train", "start": 1, "end": 3}),
        content_type="application/json",
    )
    assert r_end.status_code == 200
    assert r_end.json() == {"tasks": list(expected_train[1:3]), "env_name": ENV}

    r_stop = trainer.post(
        f"{BASE}/{ENV}/task_range",
        data=json.dumps({"split": "train", "start": 1, "stop": 3}),
        content_type="application/json",
    )
    assert r_stop.status_code == 200
    assert r_stop.json() == {"tasks": list(expected_train[1:3]), "env_name": ENV}

    r_same = trainer.post(
        f"{BASE}/{ENV}/task_range",
        data=json.dumps({"split": "train", "start": 1, "stop": 3, "end": 3}),
        content_type="application/json",
    )
    assert r_same.status_code == 200
    assert r_same.json() == {"tasks": list(expected_train[1:3]), "env_name": ENV}

    r_conflict = trainer.post(
        f"{BASE}/{ENV}/task_range",
        data=json.dumps({"split": "train", "start": 0, "stop": 2, "end": 4}),
        content_type="application/json",
    )
    assert r_conflict.status_code == 400
    assert r_conflict.json()["error"] == "invalid_range"

    for bad_end in (-1, "2", True):
        r_bad = trainer.post(
            f"{BASE}/{ENV}/task_range",
            data=json.dumps({"split": "train", "start": 0, "end": bad_end}),
            content_type="application/json",
        )
        assert r_bad.status_code == 400
        assert r_bad.json()["error"] == "invalid_range"
    assert provider.server is None


def test_task_range_end_enforces_cap_on_large_corpus():
    big_roster = rl_corpora.CorpusRoster(
        snapshot="6c5e1f3ffdaf" + "0" * 52,
        groups=[
            {
                "key": "en.asr",
                "split": "train",
                "labels": {"lang": "en"},
                "count": 15_000,
            },
            {"key": "en.asr", "split": "test", "labels": {"lang": "en"}, "count": 50},
        ],
        blind=["6c5e1f3ffdaf.test.en.asr.0"],
    )
    playable = rl_sessions.Playable(
        lock=None,
        roster=big_roster,
        environment_release=SimpleNamespace(
            name="big_asr", digest="sha256:" + "a" * 64
        ),
        suite_release=SimpleNamespace(
            name="v1",
            digest="sha256:" + "b" * 64,
            environment=SimpleNamespace(name="big_asr", digest="sha256:" + "a" * 64),
        ),
    )
    factory = APIRequestFactory()
    user = SimpleNamespace(is_authenticated=True, is_anonymous=False)

    def _post(body):
        req = factory.post("/big_asr@v1/task_range", data=body, format="json")
        force_authenticate(req, user=user)
        req.org_api_key = SimpleNamespace(
            id="key-1", type="rl_trainer", simulation_environment_id=None
        )
        with patch("simulate.views.rl_front_door._playable", return_value=playable):
            return TaskRangeView.as_view()(req, env_name="big_asr@v1")

    ok = _post({"split": "train", "start": 0, "end": 3})
    assert ok.status_code == 200
    assert json.loads(ok.content)["tasks"] == [
        "6c5e1f3ffdaf.train.en.asr.0",
        "6c5e1f3ffdaf.train.en.asr.1",
        "6c5e1f3ffdaf.train.en.asr.2",
    ]
    too_big = _post({"split": "train", "start": 0, "end": 10_001})
    assert too_big.status_code == 400
    assert too_big.data["error"] == "split_too_large"


# --- 3. Compare without lock does not mix training numbers across locks ---------------


def test_compare_without_lock_scopes_training_numbers_to_active_lock(
    signed_in_client, user, workspace, lock
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    run_a = _training_run(env, key, "run-a")
    run_b = _training_run(env, key, "run-b")

    # Lock 1: run_a passes 3/3 (1.0), run_b fails 0/3 (0.0).
    for _ in range(3):
        _make_session(
            lock, api_key=key, training_run=run_a, checkpoint="c1", reward=1.0
        )
        _make_session(
            lock, api_key=key, training_run=run_b, checkpoint="c1", reward=0.0
        )

    newer = _relock(lock, user)

    # Lock 2 (active): run_a fails 0/3 (0.0), run_b passes 3/3 (1.0) on c1 and 0/3 on c2.
    for _ in range(3):
        _make_session(
            newer, api_key=key, training_run=run_a, checkpoint="c1", reward=0.0
        )
        _make_session(
            newer, api_key=key, training_run=run_b, checkpoint="c1", reward=1.0
        )
        _make_session(
            newer, api_key=key, training_run=run_b, checkpoint="c2", reward=0.0
        )

    without_lock = signed_in_client.get(
        _ui_url(env.id, f"compare/?runs=tr_{run_a.id},tr_{run_b.id}")
    )
    assert without_lock.status_code == 200, without_lock.content
    with_active_lock = signed_in_client.get(
        _ui_url(
            env.id,
            f"compare/?runs=tr_{run_a.id},tr_{run_b.id}&lock={newer.id}",
        )
    )
    assert with_active_lock.status_code == 200, with_active_lock.content
    assert without_lock.json() == with_active_lock.json()

    rates = {
        row["name"]: row["training_pass_rate"] for row in without_lock.json()["runs"]
    }
    assert rates == {"run-a": 0.0, "run-b": 0.5}

    # Checkpoint comparison without lock also scopes to the active lock only.
    ckpt_cmp = signed_in_client.get(
        _ui_url(env.id, f"compare/?checkpoints=c1,c2&run=tr_{run_b.id}")
    )
    assert ckpt_cmp.status_code == 200, ckpt_cmp.content
    ckpt_rates = {
        row["run_ref"]: row["training_pass_rate"] for row in ckpt_cmp.json()["runs"]
    }
    assert ckpt_rates == {"c1": 1.0, "c2": 0.0}


# --- 4. finish_training_run refuses cancelled runs with 409 ---------------------------


def test_finish_training_run_refuses_cancelled_run_with_409(trainer, lock, provider):
    opened = trainer.post(
        f"{BASE}/create_session",
        data="",
        content_type="text/plain",
        HTTP_X_DEPLOYMENT=ENV,
        HTTP_X_FI_TRAINING_RUN="cancelled-finish-run",
    )
    assert opened.status_code == 200
    assert _events(_content(opened))

    RlTrainingRun.no_workspace_objects.filter(name="cancelled-finish-run").update(
        state=RlTrainingRun.State.CANCELLED
    )

    resp = trainer.post(
        f"{BASE}/training_runs/finish",
        data=json.dumps({"training_run": "cancelled-finish-run"}),
        content_type="application/json",
    )
    assert resp.status_code == 409
    assert resp.json()["error"] == "training_run_cancelled"

    run = RlTrainingRun.no_workspace_objects.get(name="cancelled-finish-run")
    assert run.state == RlTrainingRun.State.CANCELLED


# --- 5. Held-out resolves by URL environment id & _own_playable refuses ambiguity -----


def test_start_held_out_resolves_by_environment_id_when_two_environments_share_release_name(
    signed_in_client, user, workspace, lock, storage, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    monkeypatch.setattr(
        "simulate.services.rl_test_trials.begin", lambda *args, **kwargs: None
    )

    second_lock = _publish_second_lock_same_release_name(user, workspace, storage, lock)
    env_a = lock.environment
    key_a = _key(env_a.organization, workspace, user, kind="rl_trainer")
    tr_a = _training_run(env_a, key_a, "run-on-env-a")
    _make_session(lock, api_key=key_a, training_run=tr_a, checkpoint="ckpt-a")

    resp = signed_in_client.post(
        _ui_url(env_a.id, "held-out/"),
        {
            "trains": "model",
            "run_ref": f"tr_{tr_a.id}",
            "checkpoint": "ckpt-a",
            "policy": {
                "base_url": "https://checkpoint.example.com/v1",
                "api_key": KEY,
                "model": "qwen-ckpt-a",
            },
            "trials": 1,
        },
        format="json",
    )
    assert resp.status_code == 201, resp.content
    ev = RlEvaluation.no_workspace_objects.get(id=resp.json()["evaluation_id"])
    assert ev.locked_version_id == lock.id
    assert ev.locked_version_id != second_lock.id
    assert ev.target_key == f"lock:{lock.id}"


def test_own_playable_refuses_ambiguous_published_release_name_across_two_environments(
    trainer, user, workspace, lock, storage
):
    second_lock = _publish_second_lock_same_release_name(user, workspace, storage, lock)
    assert second_lock.environment_id != lock.environment_id

    ambiguous = trainer.post(
        f"{BASE}/create_session",
        data="",
        content_type="text/plain",
        HTTP_X_DEPLOYMENT=ENV,
    )
    assert ambiguous.status_code == 409
    assert ambiguous.json()["error"] == "environment_ambiguous"

    pinned = trainer.post(
        f"{BASE}/create_session",
        data="",
        content_type="text/plain",
        HTTP_X_DEPLOYMENT=ENV,
        HTTP_X_LOCK_ID=str(lock.id),
    )
    assert pinned.status_code == 200
    sid = _events(_content(pinned))[0][1]
    assert RlSession.no_workspace_objects.get(id=sid).locked_version_id == lock.id


# --- 6. Bulk delete vs start_evaluation concurrency & lock ordering -------------------


def test_start_evaluation_locks_training_run_and_refuses_when_deleted_before_lock(
    user, workspace, lock, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    monkeypatch.setattr(
        "simulate.services.rl_test_trials.begin", lambda *args, **kwargs: None
    )

    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    run = _training_run(env, key, "race-run")
    _make_session(lock, api_key=key, training_run=run, checkpoint="ckpt-race")

    body = {
        "env_name": ENV,
        "checkpoint_id": "ckpt-race",
        "mode": rl_evaluations.POLICY_ONLY,
        "policy": {
            "base_url": "https://checkpoint.example.com/v1",
            "api_key": KEY,
            "model": "qwen-race",
        },
        "trials": 1,
    }

    # 1. Verify start_evaluation locks the training run row BEFORE the org advisory lock.
    with CaptureQueriesContext(connection) as queries:
        ev, created = rl_evaluations.start_evaluation(
            body,
            organization=env.organization,
            workspace=workspace,
            api_key=key,
            started_by=user,
            training_run=run,
            env_name=ENV,
        )
    assert created is True
    sqls = [q["sql"] for q in queries]
    lock_idx = next(
        (
            i
            for i, s in enumerate(sqls)
            if "simulate_rl_training_run" in s and "FOR UPDATE" in s.upper()
        ),
        None,
    )
    advisory_idx = next(
        (i for i, s in enumerate(sqls) if "pg_advisory_xact_lock" in s),
        None,
    )
    assert lock_idx is not None, "start_evaluation must FOR UPDATE lock RlTrainingRun"
    assert advisory_idx is not None
    assert lock_idx < advisory_idx, "RlTrainingRun lock must precede advisory lock"
    ev.delete()

    # 2. If the run is soft-deleted before start_evaluation enters its atomic block,
    #    start_evaluation must refuse with 404 and create no evaluation.
    RlTrainingRun.no_workspace_objects.filter(id=run.id).update(
        deleted=True, deleted_at=timezone.now()
    )
    with pytest.raises(rl_evaluations.HostedHarnessError) as exc_info:
        rl_evaluations.start_evaluation(
            body,
            organization=env.organization,
            workspace=workspace,
            api_key=key,
            started_by=user,
            training_run=run,
            env_name=ENV,
        )
    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "training_run_not_found"
    assert not RlEvaluation.no_workspace_objects.filter(training_run_id=run.id).exists()


def test_bulk_delete_locks_runs_and_skips_run_with_concurrently_started_evaluation(
    signed_in_client, user, workspace, lock, monkeypatch
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    run = _training_run(env, key, "concurrent-eval-run")
    RlTrainingRun.no_workspace_objects.filter(id=run.id).update(
        state=RlTrainingRun.State.FINISHED
    )
    _make_session(lock, api_key=key, training_run=run, checkpoint="ckpt-1")

    orig_workspace_rows = rl_ui_runs._workspace_rows
    injected = False

    def _rows_then_concurrent_eval(request, query):
        nonlocal injected
        result = orig_workspace_rows(request, query)
        if not injected:
            injected = True
            # Simulate start_evaluation committing right after _workspace_rows read.
            RlEvaluation.no_workspace_objects.create(
                organization=env.organization,
                workspace=workspace,
                mode=RlEvaluation.Mode.POLICY_ONLY,
                state=RlEvaluation.State.RUNNING,
                checkpoint_id="ckpt-1",
                env_name=ENV,
                locked_version=lock,
                target_key=f"lock:{lock.id}",
                api_key=key,
                policy_base_url="https://checkpoint.example.com/v1",
                trials=1,
                test_tasks=2,
                total=2,
                training_run=run,
                request_digest="concurrent-eval",
            )
        return result

    monkeypatch.setattr(rl_ui_runs, "_workspace_rows", _rows_then_concurrent_eval)

    with CaptureQueriesContext(connection) as queries:
        resp = signed_in_client.post(
            f"{WORKSPACE_RUNS}delete/",
            {"run_refs": [f"tr_{run.id}"]},
            format="json",
        )
    assert resp.status_code == 200, resp.content
    assert resp.json() == {"deleted": 0, "skipped": 1}
    assert RlTrainingRun.all_objects.get(id=run.id).deleted is False
    assert any(
        "simulate_rl_training_run" in q["sql"] and "FOR UPDATE" in q["sql"].upper()
        for q in queries
    )


# --- 7. N+1 & over-fetching fixes (12a & 12c) -----------------------------------------


def test_attempts_tab_defers_moves_and_counts_steps_in_db(
    signed_in_client, user, workspace, lock
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    task = rl_sessions.Playable.of(lock).train_tasks()[0]

    s0 = _make_session(lock, api_key=key, task=task)
    s2 = _make_session(lock, api_key=key, task=task)
    s5 = _make_session(lock, api_key=key, task=task)
    RlSession.no_workspace_objects.filter(id=s0.id).update(moves=[])
    RlSession.no_workspace_objects.filter(id=s2.id).update(
        moves=[{"tool": "a", "output": "x" * 2048} for _ in range(2)]
    )
    RlSession.no_workspace_objects.filter(id=s5.id).update(
        moves=[{"tool": "b", "output": "y" * 2048} for _ in range(5)]
    )

    with CaptureQueriesContext(connection) as queries:
        resp = signed_in_client.get(_ui_url(env.id, "attempts/?page_size=50"))

    assert resp.status_code == 200, resp.content
    steps_by_ref = {row["attempt_ref"]: row["steps"] for row in resp.json()["results"]}
    assert steps_by_ref == {
        f"s_{s0.id}": 0,
        f"s_{s2.id}": 2,
        f"s_{s5.id}": 5,
    }

    session_table = RlSession._meta.db_table
    session_sqls = [q["sql"] for q in queries if session_table in q["sql"]]
    assert session_sqls
    assert any("jsonb_array_length" in sql.lower() for sql in session_sqls)
    # Must not select raw moves column or issue lazy deferred loads for moves.
    for sql in session_sqls:
        select_clause = sql.split(" FROM ", 1)[0]
        cleaned = select_clause.replace(f'jsonb_typeof("{session_table}"."moves")', "")
        cleaned = cleaned.replace(f'jsonb_array_length("{session_table}"."moves")', "")
        assert '"moves"' not in cleaned, sql


def test_held_out_list_and_runs_use_constant_queries_for_finished_evaluations(
    signed_in_client, user, workspace, lock
):
    env = lock.environment
    key = _key(env.organization, workspace, user, kind="rl_trainer")
    task = rl_sessions.Playable.of(lock).train_tasks()[0]

    def _seed_finished_run_and_eval(idx: int) -> RlEvaluation:
        tr = _training_run(env, key, f"eval-run-{idx}")
        _make_session(lock, api_key=key, task=task, training_run=tr, reward=1.0)
        ev = _held_out_result(lock, key, tr, [1.0, 0.0], "futureagi.reward.v3")
        for trial_idx, reward in enumerate((1.0, 0.0)):
            RlEvaluationTrial.no_workspace_objects.create(
                evaluation=ev,
                task=f"held-out-task-{trial_idx}",
                trial_index=0,
                state=RlEvaluationTrial.State.GRADED,
                reward=reward,
            )
        RlEvaluation.no_workspace_objects.filter(id=ev.id).update(
            checkpoint_id=f"ckpt-{idx}",
            started_at=timezone.now() - timedelta(minutes=20 - idx),
            ended_at=timezone.now() - timedelta(minutes=19 - idx),
        )
        ev.refresh_from_db()
        return ev

    seeded = [_seed_finished_run_and_eval(i) for i in range(2)]

    # Warm once so per-process caches do not skew the first captured request.
    assert (
        signed_in_client.get(_ui_url(env.id, "held-out/?page_size=50")).status_code
        == 200
    )
    with CaptureQueriesContext(connection) as q_held_2:
        r_held_2 = signed_in_client.get(_ui_url(env.id, "held-out/?page_size=50"))
    assert r_held_2.status_code == 200
    assert r_held_2.json()["count"] == 2

    assert (
        signed_in_client.get(_ui_url(env.id, "runs/?page_size=50")).status_code == 200
    )
    with CaptureQueriesContext(connection) as q_runs_2:
        r_runs_2 = signed_in_client.get(_ui_url(env.id, "runs/?page_size=50"))
    assert r_runs_2.status_code == 200

    # Add 8 more finished evaluations and runs (total 10).
    seeded.extend(_seed_finished_run_and_eval(i) for i in range(2, 10))

    assert (
        signed_in_client.get(_ui_url(env.id, "held-out/?page_size=50")).status_code
        == 200
    )
    with CaptureQueriesContext(connection) as q_held_10:
        r_held_10 = signed_in_client.get(_ui_url(env.id, "held-out/?page_size=50"))
    assert r_held_10.status_code == 200
    assert r_held_10.json()["count"] == 10
    assert len(q_held_10) == len(q_held_2), (
        f"held-out list queries grew with page size: 2 rows={len(q_held_2)}, 10 rows={len(q_held_10)}"
    )

    # Verify batch view matches single evaluation_view output on key fields.
    by_id = {row["evaluation_id"]: row for row in r_held_10.json()["results"]}
    for ev in seeded:
        single = rl_evaluations.evaluation_view(ev)
        row = by_id[str(ev.id)]
        assert row["graded"] == single["graded"]
        assert row["pass_rate"] == single["pass_rate"]
        assert row["ci95"] == single["pass_rate_wilson_95"]
        assert row["mean_reward"] == single["mean_reward"]

    assert (
        signed_in_client.get(_ui_url(env.id, "runs/?page_size=50")).status_code == 200
    )
    with CaptureQueriesContext(connection) as q_runs_10:
        r_runs_10 = signed_in_client.get(_ui_url(env.id, "runs/?page_size=50"))
    assert r_runs_10.status_code == 200
    assert len(q_runs_10) == len(q_runs_2), (
        f"runs list queries grew with finished evals: 2 rows={len(q_runs_2)}, 10 rows={len(q_runs_10)}"
    )


# --- 8. Serializer JsonValueField across all 7 serializers ----------------------------


def test_all_seven_serializers_use_json_value_field_for_open_json_values():
    rl_access_surface = RlAccessResponseSerializer().fields["surface"]
    assert isinstance(rl_access_surface.child, JsonValueField)

    replay_fields = RlUiAttemptReplayItemSerializer().fields
    assert isinstance(replay_fields["arguments"].child, JsonValueField)
    assert isinstance(replay_fields["output"], JsonValueField)
    replay_ser = RlUiAttemptReplayItemSerializer(
        data={
            "role": "tool",
            "tool": "lookup",
            "arguments": {
                "count": 3,
                "active": True,
                "tags": ["a"],
                "nested": {"k": 1},
            },
            "ok": True,
            "output": "plain scalar string",
        }
    )
    assert replay_ser.is_valid(), replay_ser.errors

    env_fields = HarnessEnvironmentFieldsSerializer().fields
    assert isinstance(env_fields["benchmark_release"].child, JsonValueField)
    assert isinstance(env_fields["upstream_update"].child, JsonValueField)

    versions_fields = HarnessVersionsSerializer().fields
    assert isinstance(versions_fields["benchmark_release"].child, JsonValueField)
    assert isinstance(versions_fields["upstream_update"].child, JsonValueField)

    release_fields = HarnessReleaseSerializer().fields
    assert isinstance(release_fields["benchmark_release"].child, JsonValueField)

    image_world_fields = HarnessImageWorldResponseSerializer().fields
    for name in (
        "tables",
        "tools",
        "personal_data",
        "relationships",
        "stages",
        "not_read",
    ):
        assert isinstance(image_world_fields[name].child.child, JsonValueField), name

    benchmark_fields = HarnessBenchmarkCatalogEntrySerializer().fields
    assert isinstance(benchmark_fields["default_runtime_config"].child, JsonValueField)
    assert isinstance(benchmark_fields["upstream_runtime_config"].child, JsonValueField)

    starting_record_fields = HarnessStartingRecordSerializer().fields
    assert isinstance(starting_record_fields["fields"].child, JsonValueField)
    rec_ser = HarnessStartingRecordSerializer(
        data={
            "kind": "row",
            "path": ["order", "id"],
            "label": "order.id",
            "table": "orders",
            "key_field": "id",
            "key": "ord-1",
            "status": "seeded",
            "summary": "ord-1",
            "fields": {"id": "ord-1", "total_cents": 2500, "paid": True, "note": None},
            "note": None,
            "choices": [],
        }
    )
    assert rec_ser.is_valid(), rec_ser.errors


# --- 9. Deleting an environment revokes & hides its bound rl_trainer keys -------------


def test_delete_environment_revokes_bound_rl_trainer_keys_and_hides_from_list(
    signed_in_client,
    user,
    workspace,
    storage,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    env1 = _environment(user, workspace, storage, "env-del-1")
    env2 = _environment(user, workspace, storage, "env-del-2")
    env3_already_deleted = _environment(user, workspace, storage, "env-del-3")
    HostedHarnessJob.no_workspace_objects.filter(id=env3_already_deleted.id).update(
        deleted=True, deleted_at=timezone.now()
    )

    bound_1 = OrgApiKey.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="trainer-env-1",
        type="rl_trainer",
        minted_by=user,
        simulation_environment_id=env1.id,
    )
    bound_2 = OrgApiKey.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="trainer-env-2",
        type="rl_trainer",
        minted_by=user,
        simulation_environment_id=env2.id,
    )
    ws_key = OrgApiKey.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="trainer-workspace",
        type="rl_trainer",
        minted_by=user,
        simulation_environment_id=None,
    )
    legacy_deleted_env_key = OrgApiKey.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name="trainer-legacy-deleted-env",
        type="rl_trainer",
        minted_by=user,
        simulation_environment_id=env3_already_deleted.id,
    )

    revoked_pairs: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        "accounts.key_cache.publish_key_revocation",
        lambda api_key, secret_key=None: revoked_pairs.append((api_key, secret_key)),
    )
    if hasattr(hosted_harness, "publish_key_revocation"):
        monkeypatch.setattr(
            hosted_harness,
            "publish_key_revocation",
            lambda api_key, secret_key=None: revoked_pairs.append(
                (api_key, secret_key)
            ),
        )

    with django_capture_on_commit_callbacks(execute=True):
        hosted_harness.delete_environment(env1)

    bound_1.refresh_from_db()
    bound_2.refresh_from_db()
    ws_key.refresh_from_db()
    assert bound_1.deleted is True
    assert bound_1.enabled is False
    assert bound_1.retired_reason == "environment_deleted"
    assert any(pair[0] == bound_1.api_key for pair in revoked_pairs)

    assert bound_2.deleted is False and bound_2.enabled is True
    assert ws_key.deleted is False and ws_key.enabled is True

    listed = signed_in_client.get("/accounts/key/get_secret_keys/?page_size=50")
    assert listed.status_code == 200, listed.content
    listed_ids = {str(row["id"]) for row in listed.json()["result"]["table"]}
    assert str(bound_1.id) not in listed_ids
    assert str(legacy_deleted_env_key.id) not in listed_ids
    assert str(bound_2.id) in listed_ids
    assert str(ws_key.id) in listed_ids


def test_get_secret_keys_hides_org_scoped_rl_trainer_key_for_deleted_env_in_other_workspace(
    signed_in_client, user, workspace, storage
):
    other_ws = Workspace.objects.create(
        organization=workspace.organization,
        name="Secondary WS",
        is_default=False,
        is_active=True,
        created_by=user,
    )
    env_in_other_ws = _environment(user, other_ws, storage, "env-other-ws")
    HostedHarnessJob._base_manager.filter(id=env_in_other_ws.id).update(
        deleted=True, deleted_at=timezone.now()
    )

    org_scoped_key = OrgApiKey(
        organization=workspace.organization,
        workspace=None,
        name="trainer-org-scoped-deleted-other-ws",
        type="rl_trainer",
        minted_by=user,
        simulation_environment_id=env_in_other_ws.id,
    )
    org_scoped_key.disable_auto_workspace_assignment = True
    org_scoped_key.save(force_insert=True)
    assert org_scoped_key.workspace_id is None

    listed = signed_in_client.get("/accounts/key/get_secret_keys/?page_size=50")
    assert listed.status_code == 200, listed.content
    listed_ids = {str(row["id"]) for row in listed.json()["result"]["table"]}
    assert str(org_scoped_key.id) not in listed_ids
