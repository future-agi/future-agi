"""PR #1 tests: attempt labels, RlTrainingRun grouping, and training_runs/finish."""

import json

import pytest
from django.utils import timezone

from simulate.models import (
    HostedHarnessJob,
    RlEvaluation,
    RlSession,
    RlTrainingRun,
)
from simulate.tests.test_rl_front_door import (
    BASE,
    ENV,
    _Client,
    _content,
    _events,
    _key,
    provider,
)
from simulate.tests.test_rl_path_b import (
    KEY,
    RELEASED,
    _start,
    chat_agent,
    released_chat_agent,
    started,
)

__all__ = ["chat_agent", "provider", "released_chat_agent", "started"]

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


def _open_with_headers(client, **headers):
    return client.post(
        f"{BASE}/create_session",
        data="",
        content_type="text/plain",
        HTTP_X_DEPLOYMENT=ENV,
        **headers,
    )


def test_create_session_stores_labels_and_creates_training_run(trainer, lock, provider):
    resp = _open_with_headers(
        trainer,
        HTTP_X_FI_TRAINING_RUN="qwen-grpo-dec10",
        HTTP_X_FI_ROUND="3",
        HTTP_X_FI_CHECKPOINT="ckpt-3",
    )
    assert resp.status_code == 200
    events = _events(_content(resp))
    sid = events[0][1]

    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.training_run is not None
    assert session.training_run.name == "qwen-grpo-dec10"
    assert session.training_run.trains == RlTrainingRun.Trains.MODEL
    assert session.training_run.environment_id == lock.environment_id
    assert session.training_run.workspace_id == lock.environment.workspace_id
    assert session.training_run.last_round == 3
    assert session.training_run.last_checkpoint == "ckpt-3"
    assert session.round == 3
    assert session.checkpoint == "ckpt-3"


def test_create_session_same_name_joins_one_training_run(trainer, lock, provider):
    r1 = _open_with_headers(
        trainer,
        HTTP_X_FI_TRAINING_RUN="run-a",
        HTTP_X_FI_ROUND="1",
        HTTP_X_FI_CHECKPOINT="ckpt-1",
    )
    r2 = _open_with_headers(
        trainer,
        HTTP_X_FI_TRAINING_RUN="run-a",
        HTTP_X_FI_ROUND="2",
        HTTP_X_FI_CHECKPOINT="ckpt-2",
    )
    assert r1.status_code == 200 and r2.status_code == 200
    sid1 = _events(_content(r1))[0][1]
    sid2 = _events(_content(r2))[0][1]

    s1 = RlSession.no_workspace_objects.get(id=sid1)
    s2 = RlSession.no_workspace_objects.get(id=sid2)
    assert s1.training_run_id == s2.training_run_id
    assert RlTrainingRun.no_workspace_objects.filter(name="run-a").count() == 1
    run = RlTrainingRun.no_workspace_objects.get(id=s1.training_run_id)
    assert run.last_round == 2
    assert run.last_checkpoint == "ckpt-2"


def test_create_session_without_headers_leaves_fields_empty(trainer, lock, provider):
    resp = _open_with_headers(trainer)
    assert resp.status_code == 200
    sid = _events(_content(resp))[0][1]
    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.training_run is None
    assert session.round is None
    assert session.checkpoint == ""
    assert RlTrainingRun.no_workspace_objects.count() == 0


@pytest.mark.parametrize(
    "headers",
    [
        {"HTTP_X_FI_ROUND": "-1"},
        {"HTTP_X_FI_ROUND": "abc"},
        {"HTTP_X_FI_ROUND": "1.5"},
        {"HTTP_X_FI_ROUND": ""},
        {"HTTP_X_FI_TRAINING_RUN": ""},
        {"HTTP_X_FI_TRAINING_RUN": "x" * 129},
        {"HTTP_X_FI_CHECKPOINT": ""},
        {"HTTP_X_FI_CHECKPOINT": "c" * 129},
    ],
)
def test_create_session_invalid_labels_return_400_label_invalid(
    trainer, lock, provider, headers
):
    resp = _open_with_headers(trainer, **headers)
    assert resp.status_code == 400
    assert resp.json()["error"] == "label_invalid"


def test_training_run_workspace_falls_back_to_environment_for_org_wide_key(
    user, lock, provider
):
    from accounts.models.user import OrgApiKey

    key = _key(lock.environment.organization, None, user, kind="rl_trainer")
    OrgApiKey.no_workspace_objects.filter(id=key.id).update(workspace=None)
    client = _Client()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    resp = _open_with_headers(client, HTTP_X_FI_TRAINING_RUN="org-wide-run")
    assert resp.status_code == 200
    run = RlTrainingRun.no_workspace_objects.get(name="org-wide-run")
    assert run.workspace_id == lock.environment.workspace_id
    assert run.api_key is not None
    assert run.api_key.workspace_id is None


def test_post_runs_labels_land_in_metadata_and_create_agent_run(
    trainer, chat_agent, started
):
    resp = _start(
        trainer,
        {
            "training_run": "hosted-run-1",
            "round": 4,
            "checkpoint": "ckpt-4",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["training_run"] == "hosted-run-1"
    assert body["round"] == 4
    assert body["checkpoint"] == "ckpt-4"

    job = HostedHarnessJob.no_workspace_objects.get(id=body["run_id"])
    meta = job.payload["metadata"]
    tr = RlTrainingRun.no_workspace_objects.get(name="hosted-run-1")
    assert tr.trains == RlTrainingRun.Trains.AGENT
    assert tr.last_round == 4
    assert tr.last_checkpoint == "ckpt-4"
    assert meta["training_run_id"] == str(tr.id)
    assert meta["training_run"] == "hosted-run-1"
    assert meta["round"] == 4
    assert meta["checkpoint"] == "ckpt-4"


@pytest.mark.parametrize(
    "payload",
    [
        {"training_run": ""},
        {"training_run": "x" * 129},
        {"round": -1},
        {"round": "bad"},
        {"checkpoint": ""},
        {"checkpoint": "c" * 129},
    ],
)
def test_post_runs_invalid_labels_return_400_label_invalid(
    trainer, chat_agent, started, payload
):
    resp = _start(trainer, payload)
    assert resp.status_code == 400
    assert resp.json()["error"] == "label_invalid"


def test_cross_kind_training_run_is_refused_with_409(
    trainer, released_chat_agent, provider, started
):
    resp1 = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="shared-name")
    assert resp1.status_code == 200

    resp2 = _start(trainer, {"env_name": RELEASED, "training_run": "shared-name"})
    assert resp2.status_code == 409
    assert resp2.json()["error"] == "training_run_kind_mismatch"


def test_finish_training_run_without_policy_and_unknown_404(trainer, lock, provider):
    unknown = trainer.post(
        f"{BASE}/training_runs/finish",
        data=json.dumps({"training_run": "does-not-exist"}),
        content_type="application/json",
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"] == "training_run_not_found"

    _open_with_headers(
        trainer,
        HTTP_X_FI_TRAINING_RUN="run-to-finish",
        HTTP_X_FI_ROUND="5",
        HTTP_X_FI_CHECKPOINT="ckpt-5",
    )
    resp = trainer.post(
        f"{BASE}/training_runs/finish",
        data=json.dumps({"training_run": "run-to-finish", "checkpoint": "ckpt-5"}),
        content_type="application/json",
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "training_run": "run-to-finish",
        "state": "finished",
        "evaluation_id": None,
    }
    tr = RlTrainingRun.no_workspace_objects.get(name="run-to-finish")
    assert tr.state == RlTrainingRun.State.FINISHED
    assert tr.finished_at is not None


def test_finish_training_run_with_policy_starts_evaluation_and_repeat_returns_same(
    trainer, lock, provider, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    monkeypatch.setattr(
        "simulate.services.rl_test_trials.begin", lambda *args, **kwargs: None
    )

    _open_with_headers(
        trainer,
        HTTP_X_FI_TRAINING_RUN="run-eval",
        HTTP_X_FI_ROUND="2",
        HTTP_X_FI_CHECKPOINT="ckpt-2",
    )
    payload = {
        "training_run": "run-eval",
        "checkpoint": "ckpt-2",
        "policy": {
            "base_url": "https://checkpoint.example.com/v1",
            "api_key": KEY,
            "model": "qwen-ckpt-2",
        },
    }
    first = trainer.post(
        f"{BASE}/training_runs/finish",
        data=json.dumps(payload),
        content_type="application/json",
    )
    assert first.status_code == 200
    body1 = first.json()
    assert body1["state"] == "finished"
    assert body1["evaluation_id"] is not None

    ev = RlEvaluation.no_workspace_objects.get(id=body1["evaluation_id"])
    assert ev.training_run.name == "run-eval"
    assert ev.auto_started is True
    assert ev.started_by is None
    assert ev.api_key_id is not None
    assert ev.api_key_id == ev.training_run.api_key_id

    second = trainer.post(
        f"{BASE}/training_runs/finish",
        data=json.dumps(payload),
        content_type="application/json",
    )
    assert second.status_code == 200
    assert second.json() == body1
    assert (
        RlEvaluation.no_workspace_objects.filter(training_run=ev.training_run).count()
        == 1
    )


def test_test_evaluation_sessions_are_isolated_from_trainer_reads(
    user, trainer, lock, provider, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    monkeypatch.setattr(
        "simulate.services.rl_test_trials.begin", lambda *args, **kwargs: None
    )
    ev_resp = trainer.post(
        f"{BASE}/evaluations",
        data=json.dumps(
            {
                "env_name": ENV,
                "checkpoint_id": "ckpt-1",
                "mode": "policy_only",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": KEY,
                    "model": "m",
                },
                "trials": 1,
            }
        ),
        content_type="application/json",
    )
    assert ev_resp.status_code == 202
    ev = RlEvaluation.no_workspace_objects.get(id=ev_resp.json()["evaluation_id"])
    assert ev.api_key_id is not None
    assert ev.started_by is None
    assert ev.auto_started is False

    test_session = RlSession.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        locked_version=lock,
        api_key=_key(
            lock.environment.organization,
            lock.environment.workspace,
            user,
            kind="rl_trainer",
        ),
        sandbox_token="tok",
        last_seen_at=timezone.now(),
        expires_at=timezone.now(),
        task="secret-test-task",
        split="test",
        test_evaluation=ev,
    )
    assert trainer.get(f"{BASE}/sessions/{test_session.id}").status_code == 404
    listed = trainer.get(f"{BASE}/sessions").json()["sessions"]
    assert all(row["session_id"] != str(test_session.id) for row in listed)
