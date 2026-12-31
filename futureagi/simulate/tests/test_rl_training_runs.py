"""PR #1 tests: attempt labels, RlTrainingRun grouping, and training_runs/finish."""

import json
import uuid
from types import SimpleNamespace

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


def test_cancelled_training_run_refuses_new_attempts_with_409(
    trainer, lock, provider, started
):
    resp1 = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="cancelled-run")
    assert resp1.status_code == 200

    RlTrainingRun.no_workspace_objects.filter(name="cancelled-run").update(
        state=RlTrainingRun.State.CANCELLED
    )

    resp2 = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="cancelled-run")
    assert resp2.status_code == 409
    assert resp2.json()["error"] == "training_run_cancelled"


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


def _evaluate(client, checkpoint="ckpt-2", **extra):
    return client.post(
        f"{BASE}/evaluations",
        data=json.dumps(
            {
                "env_name": ENV,
                "checkpoint_id": checkpoint,
                "mode": "policy_only",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": KEY,
                    "model": "qwen-ckpt-2",
                },
                **extra,
            }
        ),
        content_type="application/json",
    )


@pytest.fixture
def two_runs(trainer, lock, provider, settings, monkeypatch):
    """Two labelled runs on one environment whose checkpoints share the name ``ckpt-2``."""
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    monkeypatch.setattr(
        "simulate.services.rl_test_trials.begin", lambda *args, **kwargs: None
    )
    for name in ("returns-run-a", "returns-run-b"):
        _open_with_headers(
            trainer, HTTP_X_FI_TRAINING_RUN=name, HTTP_X_FI_CHECKPOINT="ckpt-2"
        )
    return {
        run.name: run
        for run in RlTrainingRun.no_workspace_objects.filter(
            name__startswith="returns-run-"
        )
    }


def test_evaluation_is_saved_on_the_training_run_it_names(trainer, two_runs):
    missing = _evaluate(trainer, training_run="no-such-run")
    assert missing.status_code == 404
    assert missing.json()["error"] == "training_run_not_found"
    # Without an environment the run's name alone never places an evaluation.
    nowhere = _evaluate(trainer, env_name="", training_run="returns-run-a")
    assert nowhere.status_code == 404
    assert nowhere.json()["error"] == "environment_not_found"
    assert not RlEvaluation.no_workspace_objects.exists()

    first = _evaluate(trainer, training_run="returns-run-a")
    assert first.status_code == 202
    evaluation = RlEvaluation.no_workspace_objects.get(id=first.json()["evaluation_id"])
    assert evaluation.training_run_id == two_runs["returns-run-a"].id
    assert two_runs["returns-run-a"].state == RlTrainingRun.State.RUNNING

    # The same run and checkpoint again is the same evaluation.
    again = _evaluate(trainer, training_run="returns-run-a")
    assert again.status_code == 200
    assert again.json()["evaluation_id"] == first.json()["evaluation_id"]

    # Another run that reused the checkpoint name gets its own.
    other = _evaluate(trainer, training_run="returns-run-b")
    assert other.status_code == 202
    assert other.json()["evaluation_id"] != first.json()["evaluation_id"]
    assert (
        RlEvaluation.no_workspace_objects.get(
            id=other.json()["evaluation_id"]
        ).training_run_id
        == two_runs["returns-run-b"].id
    )


def test_evaluation_without_a_training_run_is_unlinked_and_repeats_as_before(
    trainer, two_runs
):
    first = _evaluate(trainer)
    assert first.status_code == 202
    again = _evaluate(trainer)
    assert again.status_code == 200
    assert again.json()["evaluation_id"] == first.json()["evaluation_id"]
    evaluation = RlEvaluation.no_workspace_objects.get()
    assert evaluation.training_run_id is None

    for bad in ("", "x" * 129):
        refused = _evaluate(trainer, checkpoint="ckpt-3", training_run=bad)
        assert refused.status_code == 400
        assert refused.json()["error"] == "label_invalid"


def _finish(client, name, **headers):
    return client.post(
        f"{BASE}/training_runs/finish",
        data=json.dumps(
            {
                "env_name": ENV,
                "training_run": name,
                "checkpoint": "ckpt-2",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": KEY,
                    "model": "qwen-ckpt-2",
                },
            }
        ),
        content_type="application/json",
        **headers,
    )


def test_finish_with_a_repeated_checkpoint_name_evaluates_each_run(trainer, two_runs):
    def finish(name):
        resp = _finish(trainer, name)
        assert resp.status_code == 200
        return resp.json()["evaluation_id"]

    run_a = finish("returns-run-a")
    run_b = finish("returns-run-b")
    assert run_a != run_b
    assert finish("returns-run-a") == run_a
    assert {
        str(ev.id): ev.training_run.name
        for ev in RlEvaluation.no_workspace_objects.select_related("training_run")
    } == {run_a: "returns-run-a", run_b: "returns-run-b"}


def test_one_idempotency_key_names_one_runs_finish(trainer, two_runs):
    first = _finish(trainer, "returns-run-a", HTTP_IDEMPOTENCY_KEY="finish-1")
    assert first.status_code == 200
    again = _finish(trainer, "returns-run-a", HTTP_IDEMPOTENCY_KEY="finish-1")
    assert again.json()["evaluation_id"] == first.json()["evaluation_id"]
    reused = _finish(trainer, "returns-run-b", HTTP_IDEMPOTENCY_KEY="finish-1")
    assert reused.status_code == 409
    assert reused.json()["error"] == "idempotency_key_reused"


def test_evaluation_without_a_training_run_returns_the_one_a_run_already_has(
    trainer, two_runs
):
    linked = _finish(trainer, "returns-run-a").json()["evaluation_id"]
    unlinked = _evaluate(trainer)
    assert unlinked.status_code == 200
    assert unlinked.json()["evaluation_id"] == linked
    assert RlEvaluation.no_workspace_objects.count() == 1


def test_finish_after_an_unlinked_evaluation_gives_the_run_its_own(trainer, two_runs):
    unlinked = _evaluate(trainer)
    assert unlinked.status_code == 202
    linked = _finish(trainer, "returns-run-a").json()["evaluation_id"]
    assert linked != unlinked.json()["evaluation_id"]
    evaluation = RlEvaluation.no_workspace_objects.get(id=linked)
    assert evaluation.training_run_id == two_runs["returns-run-a"].id


def test_a_run_of_the_same_name_on_another_environment_is_not_found(trainer, two_runs):
    run = two_runs["returns-run-a"]
    RlTrainingRun.no_workspace_objects.create(
        organization=run.organization,
        workspace=run.workspace,
        target_key=f"env:{uuid.uuid4()}",
        name="run-elsewhere",
        trains=RlTrainingRun.Trains.MODEL,
        api_key=run.api_key,
    )

    refused = [
        _evaluate(trainer, training_run="run-elsewhere"),
        _finish(trainer, "run-elsewhere"),
    ]

    assert [(r.status_code, r.json()["error"]) for r in refused] == [
        (404, "training_run_not_found")
    ] * 2
    assert not RlEvaluation.no_workspace_objects.exists()


def test_finish_by_a_name_two_environments_bear_takes_the_sessions_run_first(
    trainer, two_runs, monkeypatch
):
    """``ENV`` names one environment to a session and, here, another to ``POST /runs``."""
    run, elsewhere = two_runs["returns-run-a"], uuid.uuid4()
    monkeypatch.setattr(
        "simulate.services.rl_runs._authored_lock",
        lambda *args, **kwargs: SimpleNamespace(environment_id=elsewhere),
    )
    for name in ("agent-run", run.name):
        RlTrainingRun.no_workspace_objects.create(
            organization=run.organization,
            workspace=run.workspace,
            target_key=f"env:{elsewhere}",
            name=name,
            trains=RlTrainingRun.Trains.AGENT,
            api_key=run.api_key,
        )

    for name in ("agent-run", run.name):
        finished = trainer.post(
            f"{BASE}/training_runs/finish",
            data=json.dumps({"env_name": ENV, "training_run": name}),
            content_type="application/json",
        )
        assert finished.status_code == 200, finished.content

    assert set(
        RlTrainingRun.no_workspace_objects.filter(
            state=RlTrainingRun.State.FINISHED
        ).values_list("name", "target_key")
    ) == {("agent-run", f"env:{elsewhere}"), (run.name, run.target_key)}


_HOSTED = {
    "mode": "hosted_agent",
    "policy": {"base_url": "https://checkpoint.example.com/v1", "api_key": KEY},
}


@pytest.mark.parametrize(
    ("agent", "env"), [("chat_agent", ENV), ("released_chat_agent", RELEASED)]
)
def test_a_hosted_evaluation_is_saved_on_the_agent_run_it_names(
    request, trainer, started, settings, agent, env
):
    """Both an environment locked with no sealed release and one started from a prebuilt
    environment under the user's own name."""
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    request.getfixturevalue(agent)
    run = _start(trainer, {"env_name": env, "training_run": "agent-run"})
    assert run.status_code == 201, run.content

    linked = _evaluate(trainer, env_name=env, training_run="agent-run", **_HOSTED)

    assert linked.status_code == 202, linked.content
    evaluation = RlEvaluation.no_workspace_objects.get(
        id=linked.json()["evaluation_id"]
    )
    assert evaluation.training_run.name == "agent-run"
    unknown = _evaluate(trainer, env_name=env, training_run="no-such-run", **_HOSTED)
    assert (unknown.status_code, unknown.json()["error"]) == (
        404,
        "training_run_not_found",
    )


@pytest.mark.parametrize(
    ("agent", "env"), [("chat_agent", ENV), ("released_chat_agent", RELEASED)]
)
def test_finish_finds_an_agent_run_on_the_environments_start_accepts(
    request, trainer, started, agent, env
):
    """The same two environments: finish names them as ``POST /runs`` does."""
    request.getfixturevalue(agent)
    run = _start(trainer, {"env_name": env, "training_run": "agent-run"})
    assert run.status_code == 201, run.content

    def finish(env_name):
        return trainer.post(
            f"{BASE}/training_runs/finish",
            data=json.dumps({"env_name": env_name, "training_run": "agent-run"}),
            content_type="application/json",
        )

    # A name no start accepts keeps the refusal a session's start gives.
    unknown = finish("no-such-environment")
    assert (unknown.status_code, unknown.json()["error"]) == (
        404,
        "environment_not_found",
    )
    assert "published for training" in unknown.json()["message"]
    finished = finish(env)
    assert finished.status_code == 200, finished.content
    assert finished.json()["state"] == "finished"


def test_an_evaluation_of_the_other_kind_is_refused_for_a_run(
    trainer, released_chat_agent, provider, started, settings
):
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="model-run")
    _start(trainer, {"env_name": RELEASED, "training_run": "agent-run"})
    assert set(RlTrainingRun.no_workspace_objects.values_list("name", "trains")) == {
        ("model-run", "model"),
        ("agent-run", "agent"),
    }

    refused = [
        _evaluate(trainer, env_name=RELEASED, training_run="model-run", **_HOSTED),
        _evaluate(trainer, training_run="agent-run"),
    ]

    assert [(r.status_code, r.json()["error"]) for r in refused] == [
        (409, "training_run_kind_mismatch")
    ] * 2
    assert not RlEvaluation.no_workspace_objects.exists()


@pytest.mark.parametrize(
    ("agent", "env"), [("chat_agent", ENV), ("released_chat_agent", RELEASED)]
)
def test_finish_with_a_policy_is_refused_for_a_run_that_trains_an_agent(
    request, trainer, provider, started, settings, agent, env
):
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    request.getfixturevalue(agent)
    _start(trainer, {"env_name": env, "training_run": "agent-run"})

    refused = _finish(trainer, "agent-run")

    assert (refused.status_code, refused.json()["error"]) == (
        409,
        "training_run_kind_mismatch",
    )
    assert not RlEvaluation.no_workspace_objects.exists()
    run = RlTrainingRun.no_workspace_objects.get(name="agent-run")
    assert run.state == RlTrainingRun.State.RUNNING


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


def test_finish_training_run_4xx_does_not_mark_run_finished(
    trainer, lock, provider, settings
):
    _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="run-atomic")
    no_ckpt = trainer.post(
        f"{BASE}/training_runs/finish",
        data=json.dumps(
            {
                "training_run": "run-atomic",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": KEY,
                    "model": "qwen",
                },
            }
        ),
        content_type="application/json",
    )
    assert no_ckpt.status_code == 400
    assert no_ckpt.json()["error"] == "label_invalid"
    tr = RlTrainingRun.no_workspace_objects.get(name="run-atomic")
    assert tr.state == RlTrainingRun.State.RUNNING
    assert tr.finished_at is None

    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    mode_off = trainer.post(
        f"{BASE}/training_runs/finish",
        data=json.dumps(
            {
                "training_run": "run-atomic",
                "checkpoint": "ckpt-1",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": KEY,
                    "model": "qwen",
                },
            }
        ),
        content_type="application/json",
    )
    assert mode_off.status_code == 422
    assert mode_off.json()["error"] == "evaluation_mode_unavailable"
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.RUNNING
    assert tr.finished_at is None


def test_start_evaluation_hosted_agent_with_request_none(
    user, chat_agent, settings, started
):
    from simulate.services import rl_evaluations
    from simulate.services.hosted_harness import HostedHarnessError

    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"

    org = chat_agent.environment.organization
    ws = chat_agent.environment.workspace
    key = _key(org, ws, user, kind="rl_trainer")
    tr = RlTrainingRun.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        environment=chat_agent.environment,
        target_key=f"env:{chat_agent.environment_id}",
        name="hosted-eval-run",
        trains=RlTrainingRun.Trains.AGENT,
        api_key=key,
    )

    ev, created = rl_evaluations.start_evaluation(
        {
            "env_name": ENV,
            "checkpoint_id": "ckpt-1",
            "mode": "hosted_agent",
            "policy": {"base_url": "https://checkpoint.example.com/v1", "api_key": KEY},
            "trials": 1,
        },
        organization=org,
        workspace=ws,
        api_key=key,
        started_by=user,
        training_run=tr,
        auto_started=True,
        request=None,
    )
    assert created is True
    assert ev.state == RlEvaluation.State.RUNNING
    assert ev.api_key_id == key.id
    assert ev.started_by_id == user.id
    assert ev.training_run_id == tr.id
    assert ev.auto_started is True
    assert ev.run is not None
    assert ev.run.payload["metadata"]["rl_api_key_id"] == str(key.id)

    settings.HARNESS_PUBLIC_BASE_URL = ""
    with pytest.raises(HostedHarnessError) as exc_info:
        rl_evaluations.start_evaluation(
            {
                "env_name": ENV,
                "checkpoint_id": "ckpt-2",
                "mode": "hosted_agent",
                "policy": {
                    "base_url": "https://checkpoint.example.com/v1",
                    "api_key": KEY,
                },
                "trials": 1,
            },
            organization=org,
            workspace=ws,
            api_key=key,
            started_by=user,
            training_run=tr,
            auto_started=True,
            request=None,
        )
    assert exc_info.value.code == "public_base_url_missing"


def test_unnamed_hosted_runs_sharing_a_checkpoint_name_each_get_an_evaluation(
    user, trainer, chat_agent, settings, started
):
    from simulate.services import rl_evaluations

    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.com"
    env = chat_agent.environment
    key = _key(env.organization, env.workspace, user, kind="rl_trainer")
    jobs = [
        HostedHarnessJob.no_workspace_objects.get(
            id=_start(trainer, {"checkpoint": "ckpt-1"}).json()["run_id"]
        )
        for _ in range(2)
    ]

    def held_out(job):
        evaluation, _ = rl_evaluations.start_evaluation(
            {"env_name": ENV, "checkpoint_id": "ckpt-1", "trials": 1, **_HOSTED},
            organization=env.organization,
            workspace=env.workspace,
            api_key=key,
            started_by=user,
            source_run=job,
            request=None,
        )
        return evaluation

    first, second, again = held_out(jobs[0]), held_out(jobs[1]), held_out(jobs[0])

    assert jobs[0].id != jobs[1].id
    assert (first.source_run_id, second.source_run_id) == (jobs[0].id, jobs[1].id)
    assert again.id == first.id != second.id


def test_sweep_idle_training_runs_closes_idle_run(trainer, lock, provider):
    from datetime import timedelta

    from simulate.services.rl_training_runs import sweep_idle_training_runs

    resp = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="idle-run")
    assert resp.status_code == 200
    sid = _events(_content(resp))[0][1]

    stale = timezone.now() - timedelta(hours=25)
    RlSession.no_workspace_objects.filter(id=sid).update(
        state=RlSession.State.CLOSED, last_seen_at=stale
    )
    tr = RlTrainingRun.no_workspace_objects.get(name="idle-run")
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=stale)

    closed = sweep_idle_training_runs()
    assert closed == 1
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.FINISHED
    assert tr.finished_at is not None


def test_sweep_idle_training_runs_skips_run_with_live_session(trainer, lock, provider):
    from datetime import timedelta

    from simulate.services.rl_training_runs import sweep_idle_training_runs

    resp = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="live-session-run")
    assert resp.status_code == 200
    sid = _events(_content(resp))[0][1]

    stale = timezone.now() - timedelta(hours=25)
    RlSession.no_workspace_objects.filter(id=sid).update(last_seen_at=stale)
    tr = RlTrainingRun.no_workspace_objects.get(name="live-session-run")
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=stale)

    closed = sweep_idle_training_runs()
    assert closed == 0
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.RUNNING
    assert tr.finished_at is None


def test_sweep_idle_training_runs_skips_run_with_active_job(
    trainer, chat_agent, started
):
    from datetime import timedelta

    from simulate.services.rl_training_runs import sweep_idle_training_runs

    resp = _start(trainer, {"training_run": "active-job-run"})
    assert resp.status_code == 201
    job_id = resp.json()["run_id"]

    tr = RlTrainingRun.no_workspace_objects.get(name="active-job-run")
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(
        updated_at=timezone.now() - timedelta(hours=25)
    )

    # Job is still active (queued), so the run must stay RUNNING.
    assert sweep_idle_training_runs() == 0
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.RUNNING
    assert tr.finished_at is None

    # A freshly completed job keeps the 24h idle grace window open.
    HostedHarnessJob.no_workspace_objects.filter(id=job_id).update(
        state=HostedHarnessJob.State.COMPLETED,
        updated_at=timezone.now(),
    )
    assert sweep_idle_training_runs() == 0
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.RUNNING
    assert tr.finished_at is None

    # Once the completed job itself ages past the 24h cutoff, the idle run closes.
    HostedHarnessJob.no_workspace_objects.filter(id=job_id).update(
        updated_at=timezone.now() - timedelta(hours=25)
    )
    assert sweep_idle_training_runs() == 1
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.FINISHED
    assert tr.finished_at is not None


def test_sweep_idle_training_runs_skips_run_within_idle_window(trainer, lock, provider):
    from datetime import timedelta

    from simulate.services.rl_training_runs import sweep_idle_training_runs

    resp = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="fresh-run")
    assert resp.status_code == 200
    sid = _events(_content(resp))[0][1]

    stale = timezone.now() - timedelta(hours=25)
    RlSession.no_workspace_objects.filter(id=sid).update(
        state=RlSession.State.CLOSED, last_seen_at=stale
    )
    tr = RlTrainingRun.no_workspace_objects.get(name="fresh-run")
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(
        updated_at=timezone.now() - timedelta(hours=1)
    )

    closed = sweep_idle_training_runs()
    assert closed == 0
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.RUNNING
    assert tr.finished_at is None


def test_sweep_idle_training_runs_skips_run_with_recent_expired_session(
    trainer, lock, provider
):
    from datetime import timedelta

    from simulate.services.rl_training_runs import sweep_idle_training_runs

    resp = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="recent-expired-run")
    assert resp.status_code == 200
    sid = _events(_content(resp))[0][1]

    now = timezone.now()
    tr = RlTrainingRun.no_workspace_objects.get(name="recent-expired-run")
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(
        updated_at=now - timedelta(hours=30)
    )
    RlSession.no_workspace_objects.filter(id=sid).update(
        state=RlSession.State.EXPIRED,
        last_seen_at=now - timedelta(minutes=20),
    )

    assert sweep_idle_training_runs() == 0
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.RUNNING
    assert tr.finished_at is None

    RlSession.no_workspace_objects.filter(id=sid).update(
        last_seen_at=now - timedelta(hours=25)
    )
    assert sweep_idle_training_runs() == 1
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.FINISHED
    assert tr.finished_at is not None


def test_sweep_idle_training_runs_uses_single_atomic_update(trainer, lock, provider):
    from datetime import timedelta

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.services.rl_training_runs import sweep_idle_training_runs

    resp = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="atomic-update-run")
    assert resp.status_code == 200
    sid = _events(_content(resp))[0][1]

    stale = timezone.now() - timedelta(hours=30)
    RlSession.no_workspace_objects.filter(id=sid).update(
        state=RlSession.State.CLOSED, last_seen_at=stale
    )
    tr = RlTrainingRun.no_workspace_objects.get(name="atomic-update-run")
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=stale)

    with CaptureQueriesContext(connection) as ctx:
        closed = sweep_idle_training_runs()

    assert closed == 1
    assert len(ctx) == 1
    assert ctx[0]["sql"].lstrip().upper().startswith("UPDATE")


def test_sweep_rl_sessions_calls_sweep_idle_training_runs(
    trainer, lock, provider, monkeypatch
):
    from datetime import timedelta

    from simulate.tasks import rl_sessions as rl_sessions_tasks
    from simulate.tasks.rl_sessions import sweep_rl_sessions
    from tfc.temporal.drop_in import decorator as temporal_decorator

    monkeypatch.setattr(rl_sessions_tasks, "close_old_connections", lambda: None)
    monkeypatch.setattr(temporal_decorator, "close_old_connections", lambda: None)

    resp = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="task-sweep-run")
    assert resp.status_code == 200
    sid = _events(_content(resp))[0][1]

    stale = timezone.now() - timedelta(hours=25)
    RlSession.no_workspace_objects.filter(id=sid).update(
        state=RlSession.State.CLOSED, last_seen_at=stale
    )
    tr = RlTrainingRun.no_workspace_objects.get(name="task-sweep-run")
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=stale)

    counts = sweep_rl_sessions()
    assert counts["training_runs_closed_idle"] == 1
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.FINISHED
    assert tr.finished_at is not None


def test_join_running_run_bumps_updated_at_and_prevents_idle_sweep(
    trainer, lock, provider
):
    from datetime import timedelta

    from simulate.services.rl_training_runs import (
        join_or_create_training_run,
        sweep_idle_training_runs,
    )

    resp = _open_with_headers(trainer, HTTP_X_FI_TRAINING_RUN="join-touch-run")
    assert resp.status_code == 200
    sid = _events(_content(resp))[0][1]

    stale = timezone.now() - timedelta(hours=25)
    RlSession.no_workspace_objects.filter(id=sid).update(
        state=RlSession.State.EXPIRED, last_seen_at=stale
    )
    tr = RlTrainingRun.no_workspace_objects.get(name="join-touch-run")
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=stale)

    join_or_create_training_run(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        environment=lock.environment,
        name="join-touch-run",
        trains=tr.trains,
    )
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.RUNNING
    assert tr.updated_at > timezone.now() - timedelta(minutes=1)
    assert sweep_idle_training_runs() == 0


def test_sweep_failed_training_runs_closes_all_failed_hosted_run_promptly(
    trainer, chat_agent, started
):
    from datetime import timedelta

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.services.rl_training_runs import (
        TRAINING_RUN_FAILED_GRACE_SECONDS,
        sweep_failed_training_runs,
        sweep_idle_training_runs,
    )

    resp = _start(trainer, {"training_run": "all-failed-run"})
    assert resp.status_code == 201
    job_id = resp.json()["run_id"]
    tr = RlTrainingRun.no_workspace_objects.get(name="all-failed-run")

    # Immediately after failure (within grace window), keep RUNNING.
    now = timezone.now()
    HostedHarnessJob.no_workspace_objects.filter(id=job_id).update(
        state=HostedHarnessJob.State.FAILED,
        updated_at=now,
    )
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(
        updated_at=now - timedelta(minutes=10)
    )
    assert sweep_failed_training_runs() == 0
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.RUNNING

    # Once past the short grace window (well under 24h), mark FAILED in one atomic UPDATE.
    aged = now - timedelta(seconds=TRAINING_RUN_FAILED_GRACE_SECONDS + 30)
    HostedHarnessJob.no_workspace_objects.filter(id=job_id).update(updated_at=aged)
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=aged)

    # Idle sweep must not mislabel an all-failed run as FINISHED even after 24h.
    old = now - timedelta(hours=25)
    HostedHarnessJob.no_workspace_objects.filter(id=job_id).update(updated_at=old)
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=old)
    assert sweep_idle_training_runs() == 0

    HostedHarnessJob.no_workspace_objects.filter(id=job_id).update(updated_at=aged)
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=aged)
    with CaptureQueriesContext(connection) as ctx:
        closed = sweep_failed_training_runs()
    assert closed == 1
    assert len(ctx) == 1
    assert ctx[0]["sql"].lstrip().upper().startswith("UPDATE")

    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.FAILED
    assert tr.finished_at is not None


def test_sweep_failed_training_runs_skips_mixed_jobs_and_reopens_failed_run(
    trainer, chat_agent, started
):
    from datetime import timedelta

    from simulate.services.rl_training_runs import (
        TRAINING_RUN_FAILED_GRACE_SECONDS,
        join_or_create_training_run,
        sweep_failed_training_runs,
    )

    first = _start(trainer, {"training_run": "mixed-jobs-run"})
    second = _start(trainer, {"training_run": "mixed-jobs-run"})
    assert first.status_code == 201 and second.status_code == 201
    job1_id, job2_id = first.json()["run_id"], second.json()["run_id"]
    tr = RlTrainingRun.no_workspace_objects.get(name="mixed-jobs-run")

    aged = timezone.now() - timedelta(seconds=TRAINING_RUN_FAILED_GRACE_SECONDS + 30)
    HostedHarnessJob.no_workspace_objects.filter(id=job1_id).update(
        state=HostedHarnessJob.State.FAILED, updated_at=aged
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job2_id).update(
        state=HostedHarnessJob.State.COMPLETED, updated_at=aged
    )
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=aged)

    assert sweep_failed_training_runs() == 0
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.RUNNING

    # If the second job also failed, the run closes as FAILED and can be reopened on retry.
    HostedHarnessJob.no_workspace_objects.filter(id=job2_id).update(
        state=HostedHarnessJob.State.FAILED, updated_at=aged
    )
    assert sweep_failed_training_runs() == 1
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.FAILED
    assert tr.finished_at is not None

    reopened = join_or_create_training_run(
        organization=tr.organization,
        workspace=tr.workspace,
        environment=tr.environment,
        name="mixed-jobs-run",
        trains=tr.trains,
    )
    assert reopened.id == tr.id
    assert reopened.state == RlTrainingRun.State.RUNNING
    assert reopened.finished_at is None


def test_sweep_rl_sessions_closes_failed_training_runs(
    trainer, chat_agent, started, monkeypatch
):
    from datetime import timedelta

    from simulate.services.rl_training_runs import TRAINING_RUN_FAILED_GRACE_SECONDS
    from simulate.tasks import rl_sessions as rl_sessions_tasks
    from simulate.tasks.rl_sessions import sweep_rl_sessions
    from tfc.temporal.drop_in import decorator as temporal_decorator

    monkeypatch.setattr(rl_sessions_tasks, "close_old_connections", lambda: None)
    monkeypatch.setattr(temporal_decorator, "close_old_connections", lambda: None)

    resp = _start(trainer, {"training_run": "task-failed-run"})
    assert resp.status_code == 201
    job_id = resp.json()["run_id"]
    tr = RlTrainingRun.no_workspace_objects.get(name="task-failed-run")

    aged = timezone.now() - timedelta(seconds=TRAINING_RUN_FAILED_GRACE_SECONDS + 30)
    HostedHarnessJob.no_workspace_objects.filter(id=job_id).update(
        state=HostedHarnessJob.State.FAILED, updated_at=aged
    )
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=aged)

    counts = sweep_rl_sessions()
    assert counts["training_runs_closed_failed"] == 1
    assert counts["training_runs_closed_idle"] == 0
    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.FAILED
    assert tr.finished_at is not None


def test_finish_training_run_keeps_failed_state(trainer, chat_agent, started):
    from datetime import timedelta

    from simulate.services.rl_training_runs import (
        TRAINING_RUN_FAILED_GRACE_SECONDS,
        sweep_failed_training_runs,
    )

    resp = _start(trainer, {"training_run": "keep-failed-run"})
    assert resp.status_code == 201
    job_id = resp.json()["run_id"]
    tr = RlTrainingRun.no_workspace_objects.get(name="keep-failed-run")

    aged = timezone.now() - timedelta(seconds=TRAINING_RUN_FAILED_GRACE_SECONDS + 30)
    HostedHarnessJob.no_workspace_objects.filter(id=job_id).update(
        state=HostedHarnessJob.State.FAILED, updated_at=aged
    )
    RlTrainingRun.no_workspace_objects.filter(id=tr.id).update(updated_at=aged)
    assert sweep_failed_training_runs() == 1

    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.FAILED
    original_finished_at = tr.finished_at
    assert original_finished_at is not None

    finished = trainer.post(
        f"{BASE}/training_runs/finish",
        data=json.dumps({"env_name": ENV, "training_run": "keep-failed-run"}),
        content_type="application/json",
    )
    assert finished.status_code == 200
    assert finished.json()["state"] == "failed"

    tr.refresh_from_db()
    assert tr.state == RlTrainingRun.State.FAILED
    assert tr.finished_at == original_finished_at
