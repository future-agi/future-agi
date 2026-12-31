"""Targeted unit tests for PR #2: complete attempt record, episode log, unserved persistence,
hosted-agent auto held-out, and credits lookup."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.core.cache import cache
from django.utils import timezone

from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessAttempt,
    HostedHarnessJob,
    HostedHarnessScenario,
    HostedHarnessSecret,
    RlEvaluation,
    RlSession,
)
from simulate.services import (
    harness_usage,
    rl_built,
    rl_credits,
    rl_runs,
    rl_sessions,
)
from simulate.services.hosted_harness import project_terminal_job_onto_run
from simulate.tests.test_rl_front_door import BASE, ENV, _call, _content, _create, _open
from simulate.tests.test_rl_front_door import provider as _provider_fixture
from simulate.tests.test_rl_path_b import chat_agent as _chat_agent_fixture
from simulate.tests.test_rl_path_b import started as _started_fixture

pytestmark = pytest.mark.django_db(transaction=True)

provider = _provider_fixture
chat_agent = _chat_agent_fixture
started = _started_fixture


@pytest.fixture(autouse=True)
def _enable_versioning(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


class _FakeStorage:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.objects: dict[tuple[str, str], bytes] = {}

    def bucket_exists(self, bucket_name: str) -> bool:
        return True

    def make_bucket(self, bucket_name: str) -> None:
        return None

    def put_object(
        self,
        *,
        bucket_name: str,
        object_name: str,
        data,
        length: int,
        content_type: str = "",
    ) -> None:
        if self.fail:
            raise OSError("storage unavailable")
        self.objects[(bucket_name, object_name)] = data.read(length)


def test_prompt_stored_once_as_first_message(trainer, lock, provider):
    sid = _open(trainer)
    assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200

    first = _call(trainer, "get", "/prompt", sid)
    assert first.status_code == 200
    assert _content(first)
    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.first_message == "Hi, my order is late."

    # A second /prompt call does not overwrite the stored first_message.
    RlSession.no_workspace_objects.filter(id=sid).update(
        first_message="Original opening message"
    )
    second = _call(trainer, "get", "/prompt", sid)
    assert second.status_code == 200
    assert _content(second)
    session.refresh_from_db()
    assert session.first_message == "Original opening message"


def test_speech_tool_resolved_when_environment_has_say(organization):
    env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        digest=f"sha256:{'a' * 64}",
        name="env-with-say",
        object_key="releases/env-with-say.tar.gz",
        manifest={"name": "env-with-say", "tools": {}},
        tools=[{"name": "say", "description": "domain say"}],
    )
    suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        digest=f"sha256:{'b' * 64}",
        name="suite-with-say",
        environment=env_release,
        object_key="releases/suite-with-say.tar.gz",
        manifest={"name": "suite-with-say"},
        splits={"s1": "train"},
    )
    playable = rl_sessions.Playable.of_release(suite_release)
    assert rl_sessions._speech_tool_for(playable) == "say_"

    env_release.manifest = {"name": "env-with-say", "tools": {"speech_tool": "say__"}}
    env_release.save(update_fields=["manifest"])
    assert rl_sessions._speech_tool_for(playable) == "say__"


def test_speech_output_20000_and_200kb_budget_with_moves_truncated(
    trainer, lock, provider
):
    sid = _open(trainer)
    assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
    RlSession.no_workspace_objects.filter(id=sid).update(speech_tool="say")

    def _sse_answer(text: str) -> bytes:
        payload = {
            "ok": True,
            "output": {
                "blocks": [{"type": "text", "text": text}],
                "finished": False,
                "reward": None,
                "metadata": None,
            },
        }
        return f"event: task_id\ndata: t1\n\nevent: end\ndata: {json.dumps(payload)}\n\n".encode()

    long_speech = "a" * 20500
    rl_sessions.record_call(
        sid,
        json.dumps({"name": "say", "input": {"message": "hi"}}).encode(),
        _sse_answer(long_speech),
    )
    rl_sessions.record_call(
        sid,
        json.dumps({"name": "lookup_order", "input": {}}).encode(),
        _sse_answer("b" * 3000),
    )
    session = RlSession.no_workspace_objects.get(id=sid)
    assert len(session.moves[0]["output"]) == 20001  # 20000 + ellipsis
    assert len(session.moves[1]["output"]) == 2001  # 2000 + ellipsis
    assert session.moves_truncated is False

    # Push stored output past 200 KB (204800 bytes): next speech move is cut to 2000.
    for _ in range(10):
        rl_sessions.record_call(
            sid,
            json.dumps({"name": "say", "input": {"message": "next"}}).encode(),
            _sse_answer("c" * 20000),
        )
    session.refresh_from_db()
    assert session.moves_truncated is True
    assert len(session.moves[-1]["output"]) == 2001


def test_episode_log_and_sub_goal_reasons_fetched_on_commit_not_relayed(
    trainer, lock, provider, monkeypatch
):
    storage = _FakeStorage()
    monkeypatch.setattr("tfc.utils.storage_client.get_storage_client", lambda: storage)
    monkeypatch.setattr("tfc.utils.storage_client.ensure_bucket", lambda *a, **kw: None)

    enqueued: list[str] = []
    monkeypatch.setattr(
        "simulate.tasks.rl_sessions.fetch_rl_episode_log.apply_async",
        lambda args=None, **kw: enqueued.append(args[0]),
    )

    sid = _open(trainer)
    assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200

    # Trainer cannot reach episode_log via EpisodeRelayView.
    assert _call(trainer, "get", "/episode_log", sid).status_code == 404

    # Terminal /call answer has no sub_goal_reasons and enqueues the on-commit log task.
    end_resp = _call(
        trainer, "post", "/call", sid, {"name": "end_conversation", "input": {}}
    )
    end_bytes = _content(end_resp)
    assert b"sub_goal_reasons" not in end_bytes
    assert enqueued == [sid]

    # Mock sandbox GET /episode_log returning rows (>256 KB) and sub_goal_reasons.
    big_rows = [{"at": "2026-12-10T00:00:00Z", "text": "x" * 1024} for _ in range(300)]
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "rows": big_rows,
        "sub_goal_reasons": {"rule_1": "Missed confirmation"},
    }
    monkeypatch.setattr(rl_sessions.requests, "get", lambda *a, **kw: mock_resp)

    assert rl_sessions.fetch_episode_log(sid) is True
    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.log_key == f"rl-logs/{session.organization_id}/{session.id}.jsonl"
    assert session.log_truncated is True
    assert session.grading["observations"]["sub_goal_reasons"] == {
        "rule_1": "Missed confirmation"
    }
    stored_bytes = next(iter(storage.objects.values()))
    assert len(stored_bytes) <= 256 * 1024

    # Test-split sessions never store sub_goal_reasons.
    test_sid = _open(trainer)
    RlSession.no_workspace_objects.filter(id=test_sid).update(
        provider_ref=session.provider_ref,
        sandbox_session_id="sbx-test",
        split="test",
        state=RlSession.State.CLOSED,
    )
    assert rl_sessions.fetch_episode_log(test_sid) is True
    test_session = RlSession.no_workspace_objects.get(id=test_sid)
    assert "sub_goal_reasons" not in (
        (test_session.grading or {}).get("observations") or {}
    )

    # Ready-made catalogue sessions (locked_version is None) fail closed for sub_goal_reasons.
    ready_sid = _open(trainer)
    RlSession.no_workspace_objects.filter(id=ready_sid).update(
        locked_version=None,
        provider_ref=session.provider_ref,
        sandbox_session_id="sbx-ready",
        split="train",
        state=RlSession.State.CLOSED,
    )
    assert rl_sessions.fetch_episode_log(ready_sid) is True
    ready_session = RlSession.no_workspace_objects.get(id=ready_sid)
    assert "sub_goal_reasons" not in (
        (ready_session.grading or {}).get("observations") or {}
    )


def test_delete_sandbox_fetches_log_first_and_still_deletes_on_failure(
    trainer, lock, provider, monkeypatch
):
    sid = _open(trainer)
    assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
    rl_sessions.close_session(RlSession.no_workspace_objects.get(id=sid))

    calls: list[str] = []

    def _failing_fetch(session_id):
        calls.append(str(session_id))
        raise RuntimeError("sandbox unreachable")

    monkeypatch.setattr(rl_sessions, "fetch_episode_log", _failing_fetch)
    assert rl_sessions._delete_sandbox(sid) is True
    assert calls == [sid]
    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.sandbox_deleted_at is not None


def test_remember_unserved_persists_on_lock_and_checks_bundle_key(
    chat_agent, monkeypatch
):
    monkeypatch.setattr(
        rl_built, "active_bundle_identity", lambda _lock: ("bundle-v1", None)
    )
    monkeypatch.setattr(
        rl_built, "_filter_unserved_to_lock", lambda _lock, raw: dict(raw)
    )
    cache.clear()
    rl_built.remember_unserved(chat_agent, {"sc-1": "local_tool"})

    chat_agent.refresh_from_db()
    assert chat_agent.rl_unserved == {
        "bundle_digest": "bundle-v1",
        "unserved": {"sc-1": "local_tool"},
    }

    # Cache miss still reads from the persisted lock field for the same bundle.
    cache.clear()
    assert rl_built.unserved(chat_agent) == {"sc-1": "local_tool"}

    # Bundle change invalidates the stored list.
    monkeypatch.setattr(
        rl_built, "active_bundle_identity", lambda _lock: ("bundle-v2", None)
    )
    assert rl_built.unserved(chat_agent) == {}


def test_terminal_hosted_run_starts_auto_evaluation_and_key_survives_sweep(
    trainer, chat_agent, started, settings, monkeypatch
):
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    settings.RL_TEST_EVALUATIONS_PER_DAY = 5

    response = trainer.post(
        f"{BASE}/runs",
        json.dumps(
            {
                "env_name": ENV,
                "trials": 1,
                "policy": {
                    "base_url": "https://policy.example.com/v1",
                    "api_key": "sk-live-secret",
                },
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    run_id = response.json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    secret_name = run.payload["metadata"]["policy_endpoint"]["secret"]
    started.clear()

    run.state = HostedHarnessJob.State.COMPLETED
    run.terminal_at = timezone.now()
    run.save(update_fields=["state", "terminal_at"])
    project_terminal_job_onto_run(run, timezone.now())

    eval_row = RlEvaluation.no_workspace_objects.get(
        organization=run.organization, idempotency_key=f"rl-auto-eval:{run.id}"
    )
    assert eval_row.mode == RlEvaluation.Mode.HOSTED_AGENT
    assert eval_row.auto_started is True
    assert eval_row.checkpoint_id == f"run-{str(run.id)[:8]}"
    assert eval_row.policy_secret == secret_name
    assert str(eval_row.api_key_id) == run.payload["metadata"]["rl_api_key_id"]
    assert eval_row.state == RlEvaluation.State.RUNNING
    assert len(started) == 1

    # Policy key survives the sweep while the auto evaluation is live.
    assert rl_runs.forget_ended_policy_keys() == 0
    assert HostedHarnessSecret.no_workspace_objects.filter(name=secret_name).exists()

    # Once the evaluation and its test run finish, the sweep deletes the key.
    eval_row.run.state = HostedHarnessJob.State.COMPLETED
    eval_row.run.terminal_at = timezone.now()
    eval_row.run.save(update_fields=["state", "terminal_at"])
    eval_row.state = RlEvaluation.State.COMPLETED
    eval_row.ended_at = timezone.now()
    eval_row.save(update_fields=["state", "ended_at"])
    assert rl_runs.forget_ended_policy_keys() == 1
    assert not HostedHarnessSecret.no_workspace_objects.filter(
        name=secret_name
    ).exists()


def test_terminal_hosted_run_records_daily_cap_message(
    trainer, chat_agent, started, settings
):
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    settings.RL_TEST_EVALUATIONS_PER_DAY = 1

    RlEvaluation.no_workspace_objects.create(
        organization=chat_agent.environment.organization,
        workspace=chat_agent.environment.workspace,
        mode=RlEvaluation.Mode.HOSTED_AGENT,
        checkpoint_id="prior-ckpt",
        env_name=ENV,
        locked_version=chat_agent,
        target_key=f"lock:{chat_agent.id}",
        policy_base_url="https://policy.example.com/v1",
        trials=1,
        test_tasks=1,
        total=1,
        request_digest="d" * 64,
        state=RlEvaluation.State.COMPLETED,
        started_at=timezone.now(),
        graded=1,
    )

    response = trainer.post(
        f"{BASE}/runs",
        json.dumps(
            {
                "env_name": ENV,
                "trials": 1,
                "policy": {
                    "base_url": "https://policy.example.com/v1",
                    "api_key": "sk-cap-secret",
                },
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == 201
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    run.state = HostedHarnessJob.State.COMPLETED
    run.terminal_at = timezone.now()
    run.save(update_fields=["state", "terminal_at"])
    project_terminal_job_onto_run(run, timezone.now())

    run.refresh_from_db()
    assert (
        run.payload["metadata"]["auto_held_out_error"]
        == "held-out not started: daily limit reached"
    )


# US dollars per unit of the dimensions the usage consumer writes an attempt's events on
# (billing.yaml); separate voice minutes have no price under Pricing V2.
_UNIT_USD = {
    "text_sim_tokens": Decimal("0.000002"),
    "simulate_text_tokens": Decimal("0.000002"),
    "rl_environment_model_usd": Decimal("1.2"),
    "voice_sim_minutes": Decimal("0"),
}


def _priced(monkeypatch):
    monkeypatch.setattr(rl_credits, "is_oss", lambda: False)
    monkeypatch.setattr(
        harness_usage,
        "dimension_unit_usd",
        lambda dimension, **_kwargs: _UNIT_USD[dimension],
    )


@pytest.mark.parametrize(
    ("new_pricing", "event_type", "dimension", "unit_usd"),
    [
        (True, "text_call", "simulate_text_tokens", "0.000002"),
        (True, "rl_environment_model_micros", "rl_environment_model_usd", "1.2"),
        (False, "text_call", "text_sim_tokens", "0.000002"),
    ],
)
def test_an_attempts_events_are_counted_on_a_dimension_with_a_price(
    monkeypatch, new_pricing, event_type, dimension, unit_usd
):
    """The dimensions of the rows below are the ones billing really writes, on plans
    from before Pricing V2 and on the new ones."""
    consumer = pytest.importorskip("ee.cloud.billing.consumer")
    from ee.usage.services.config import BillingConfig

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(
        harness_usage, "_org_uses_v2_pricing", lambda _org_id: new_pricing
    )
    written, _divisor, _per_call = consumer._resolve_event_mapping(
        BillingConfig.get(),
        event_type,
        consumer._load_v2_catalog_safe(),
        v2_first=new_pricing,
    )
    assert written == dimension
    price = harness_usage.dimension_unit_usd(written, org_id=str(uuid.uuid4()))
    assert price == Decimal(unit_usd)


def test_hosted_credits_count_the_model_cost_event_and_leave_unpriced_minutes_out(
    organization, lock, monkeypatch
):
    from ee.usage.models.usage import UsageEventLog

    now = timezone.now()
    job = lock.environment
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=98,
        expires_at=now,
        usage_report={
            "records": [
                {
                    "id": "rec-model",
                    "scenario_key": "priced",
                    "amount": 900,
                    "provider_cost_usd": 0.5,
                },
                {"id": "rec-voice", "scenario_key": "voice", "amount": 3},
            ]
        },
    )
    for record, event_type, dimension, raw, display in (
        # emit_rl_environment_model_usage sends micros; the consumer writes dollars.
        (
            "rl-model:rec-model",
            "rl_environment_model_micros",
            "rl_environment_model_usd",
            "500000",
            "0.500000",
        ),
        ("rec-voice", "voice_call", "voice_sim_minutes", "3", "3.000000"),
    ):
        UsageEventLog.objects.create(
            event_id=uuid.uuid5(attempt.id, record),
            organization=organization,
            event_type=event_type,
            dimension=dimension,
            amount_raw=Decimal(raw),
            amount_display=Decimal(display),
            period="2026-12",
            timestamp=now,
        )
    priced, voice = (
        SimpleNamespace(
            id=uuid.uuid4(), job_id=job.id, source_scenario=None, execution_key=key
        )
        for key in ("priced", "voice")
    )

    _priced(monkeypatch)
    by_exec = rl_credits.hosted_execution_credits([priced, voice])
    assert by_exec[priced.id] == Decimal("0.60")
    # Its minutes have no price of their own: not priced, never free.
    assert by_exec[voice.id] is None


def test_credits_lookup_helper_for_sessions_executions_and_oss(
    organization, lock, monkeypatch
):
    from ee.usage.models.usage import UsageEventLog

    now = timezone.now()
    session = RlSession.no_workspace_objects.create(
        organization=organization,
        locked_version=lock,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now,
    )
    no_row_session = RlSession.no_workspace_objects.create(
        organization=organization,
        locked_version=lock,
        sandbox_token="tok2",
        last_seen_at=now,
        expires_at=now,
    )
    UsageEventLog.objects.create(
        event_id=rl_sessions._usage_event_id(session),
        organization=organization,
        event_type="text_call",
        dimension="simulate_text_tokens",
        amount_raw=Decimal("3456"),
        amount_display=Decimal("3456.000000"),
        period="2026-12",
        timestamp=now,
    )

    _priced(monkeypatch)
    by_session = rl_credits.session_credits([session, no_row_session])
    # 3,456 tokens at $2 a million, in $1 credits.
    assert by_session[session.id] == Decimal("0.006912")
    assert by_session[no_row_session.id] is None
    assert rl_credits.format_credits(by_session[session.id]).startswith("0.006912")
    total, partial = rl_credits.sum_credits(by_session.values())
    assert total == Decimal("0.006912")
    assert partial is True

    # Hosted execution credits lookup.
    job = lock.environment
    scenario = HostedHarnessScenario.no_workspace_objects.filter(job=job).first()
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=99,
        expires_at=now,
        usage_report={
            "records": [
                {"id": "rec-1", "scenario_key": scenario.scenario_key, "amount": 2}
            ]
        },
    )
    execution = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=job.id,
        source_scenario=scenario,
        execution_key=scenario.scenario_key,
    )
    UsageEventLog.objects.create(
        event_id=uuid.uuid5(attempt.id, "rec-1"),
        organization=organization,
        event_type="text_call",
        dimension="text_sim_tokens",
        amount_raw=Decimal("1500000"),
        amount_display=Decimal("1500000.000000"),
        period="2026-12",
        timestamp=now,
    )
    by_exec = rl_credits.hosted_execution_credits([execution])
    assert by_exec[execution.id] == Decimal("3")

    # OSS mode always returns None.
    monkeypatch.setattr(rl_credits, "is_oss", lambda: True)
    oss_by_session = rl_credits.session_credits([session])
    assert oss_by_session[session.id] is None


def test_boot_non_json_502_logs_refusal_and_raises_sandbox_serve_failed(
    trainer, lock, provider, monkeypatch
):
    from structlog.testing import capture_logs

    class _NonJsonResponse:
        status_code = 502
        text = "<html>502 Bad Gateway</html>"

        def json(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr(
        rl_sessions.requests, "post", lambda url, **kw: _NonJsonResponse()
    )
    with capture_logs() as logs:
        sid = _open(trainer)
        _create(trainer, sid, {"split": "train", "index": 0})
        response = _call(
            trainer, "post", "/create", sid, {"split": "train", "index": 0}
        )

    assert response.status_code == 410
    assert response.json()["error"] == "sandbox_serve_failed"
    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.state == RlSession.State.FAILED
    assert session.failure["code"] == "sandbox_serve_failed"
    (refused,) = [entry for entry in logs if entry["event"] == "rl_serve_refused"]
    assert refused["status"] == 502
    assert "502 Bad Gateway" in refused["detail"]


def test_hosted_execution_event_ids_avoids_multi_trial_double_count(
    organization, lock, monkeypatch
):
    from ee.usage.models.usage import UsageEventLog

    now = timezone.now()
    job = lock.environment
    scenario = HostedHarnessScenario.no_workspace_objects.filter(job=job).first()
    trial_2_key = f"{scenario.scenario_key}__trial_2"
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=100,
        expires_at=now,
        usage_report={
            "records": [
                {"id": "rec-t1", "scenario_key": scenario.scenario_key, "amount": 2},
                {"id": "rec-t2", "scenario_key": trial_2_key, "amount": 5},
            ]
        },
    )
    UsageEventLog.objects.create(
        event_id=uuid.uuid5(attempt.id, "rec-t1"),
        organization=organization,
        event_type="text_call",
        dimension="simulate_text_tokens",
        amount_raw=Decimal("1000000"),
        amount_display=Decimal("1000000.000000"),
        period="2026-12",
        timestamp=now,
    )
    UsageEventLog.objects.create(
        event_id=uuid.uuid5(attempt.id, "rec-t2"),
        organization=organization,
        event_type="text_call",
        dimension="simulate_text_tokens",
        amount_raw=Decimal("2500000"),
        amount_display=Decimal("2500000.000000"),
        period="2026-12",
        timestamp=now,
    )
    trial_1 = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=job.id,
        source_scenario=scenario,
        execution_key=scenario.scenario_key,
    )
    trial_2 = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=job.id,
        source_scenario=scenario,
        execution_key=trial_2_key,
    )
    legacy = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=job.id,
        source_scenario=scenario,
        execution_key="",
    )

    _priced(monkeypatch)
    by_exec = rl_credits.hosted_execution_credits([trial_1, trial_2, legacy])
    assert by_exec[trial_1.id] == Decimal("2.000000")
    assert by_exec[trial_2.id] == Decimal("5.000000")
    assert by_exec[legacy.id] == Decimal("2.000000")


def test_fetch_episode_log_and_delete_sandbox_skip_test_evaluation_sessions(
    trainer, lock, provider, monkeypatch
):
    from tfc.utils import storage_client

    eval_row = RlEvaluation.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        checkpoint_id="ckpt-skip-log",
        env_name=ENV,
        locked_version=lock,
        target_key=f"lock:{lock.id}",
        policy_base_url="https://policy.example.com/v1",
        trials=1,
        test_tasks=1,
        total=1,
        request_digest="e" * 64,
    )
    sid = _open(trainer)
    RlSession.no_workspace_objects.filter(id=sid).update(
        test_evaluation=eval_row,
        provider_ref="sbx-ref-test-eval",
        sandbox_session_id="sbx-test-eval",
        split="test",
        state=RlSession.State.CLOSED,
    )

    storage = _FakeStorage()
    monkeypatch.setattr(storage_client, "get_storage_client", lambda: storage)
    monkeypatch.setattr(storage_client, "ensure_bucket", lambda *_a, **_kw: None)

    get_calls: list[str] = []

    def _unexpected_get(url, *a, **kw):
        get_calls.append(url)
        raise AssertionError("requests.get should not be called for test_evaluation")

    monkeypatch.setattr(rl_sessions.requests, "get", _unexpected_get)
    assert rl_sessions.fetch_episode_log(sid) is True
    assert get_calls == []
    assert storage.objects == {}
    session = RlSession.no_workspace_objects.get(id=sid)
    assert session.log_key == ""

    fetch_calls: list[str] = []
    monkeypatch.setattr(
        rl_sessions, "fetch_episode_log", lambda s: fetch_calls.append(str(s)) or True
    )
    assert rl_sessions._delete_sandbox(sid) is True
    assert fetch_calls == []


def test_auto_held_out_skips_expired_key_and_records_error(
    trainer, chat_agent, started, settings
):
    from accounts.models.user import OrgApiKey

    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True

    response = trainer.post(
        f"{BASE}/runs",
        json.dumps(
            {
                "env_name": ENV,
                "trials": 1,
                "policy": {
                    "base_url": "https://policy.example.com/v1",
                    "api_key": "sk-exp-secret",
                },
            }
        ),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    key_id = run.payload["metadata"]["rl_api_key_id"]
    OrgApiKey.no_workspace_objects.filter(id=key_id).update(
        expires_at=timezone.now() - timedelta(minutes=5)
    )

    run.state = HostedHarnessJob.State.COMPLETED
    run.terminal_at = timezone.now()
    run.save(update_fields=["state", "terminal_at"])
    project_terminal_job_onto_run(run, timezone.now())

    assert not RlEvaluation.no_workspace_objects.filter(
        organization=run.organization, idempotency_key=f"rl-auto-eval:{run.id}"
    ).exists()
    run.refresh_from_db()
    assert (
        run.payload["metadata"]["auto_held_out_error"]
        == "The training API key is missing, revoked, or expired."
    )


@pytest.mark.django_db
def test_delete_view_fetches_episode_log_before_relaying_delete(
    lock, organization, workspace, trainer, monkeypatch
):
    """Blocker 5 + Should-fix 7: DeleteView fetches /episode_log synchronously before
    relaying POST /delete so logs and log_error_count are stored even when /delete closes the episode."""
    from simulate.models import RlSession
    from simulate.services import rl_sessions

    now = timezone.now()
    session = RlSession.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        locked_version=lock,
        state=RlSession.State.READY,
        provider_ref="sbx-1",
        sandbox_session_id="sbx-sess-1",
        task="s1",
        split="train",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
    )

    events: list[str] = []

    class FakePreview:
        url = "http://sandbox.local"
        headers = {}

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "rows": [
                    {"level": "info", "text": "ok"},
                    {"level": "error", "text": "boom"},
                ]
            }

    class FakeStorage:
        def bucket_exists(self, *args, **kwargs):
            return True

        def put_object(self, *args, **kwargs):
            return None

    monkeypatch.setattr(rl_sessions, "_preview", lambda ref: FakePreview())
    monkeypatch.setattr(
        "simulate.services.rl_sessions.requests.get",
        lambda *args, **kwargs: (events.append("fetch"), FakeResp())[1],
    )
    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client",
        lambda: FakeStorage(),
    )
    monkeypatch.setattr(
        "tfc.utils.storage_client.ensure_bucket",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        rl_sessions,
        "relay_buffered",
        lambda *args, **kwargs: (
            events.append("delete"),
            (200, b"{}", "application/json"),
        )[1],
    )

    res = trainer.post(
        "/simulate/api/rl/v1/delete",
        HTTP_X_SESSION_ID=str(session.id),
    )
    assert res.status_code == 200
    assert events == ["fetch", "delete"]
    session.refresh_from_db()
    assert session.log_key == f"rl-logs/{organization.id}/{session.id}.jsonl"
    assert session.log_error_count == 1


def test_delete_view_returns_200_when_put_object_raises_server_error(
    lock, organization, workspace, trainer, monkeypatch
):
    """Blocker B1: a Minio ServerError during episode log upload must not break /delete."""
    from minio.error import ServerError
    from urllib3.response import HTTPResponse

    from simulate.models import RlSession
    from simulate.services import rl_sessions

    now = timezone.now()
    session = RlSession.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        locked_version=lock,
        state=RlSession.State.READY,
        provider_ref="sbx-b1",
        sandbox_session_id="sbx-sess-b1",
        task="s1",
        split="train",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
    )

    class FakePreview:
        url = "http://sandbox.local"
        headers = {}

    class FakeResp:
        status_code = 200

        def json(self):
            return {"rows": [{"level": "info", "text": "ok"}]}

    class FailingStorage:
        def bucket_exists(self, *args, **kwargs):
            return True

        def put_object(self, *args, **kwargs):
            raise ServerError(HTTPResponse(status=500))

    monkeypatch.setattr(rl_sessions, "_preview", lambda ref: FakePreview())
    monkeypatch.setattr(
        "simulate.services.rl_sessions.requests.get",
        lambda *args, **kwargs: FakeResp(),
    )
    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client",
        lambda: FailingStorage(),
    )
    monkeypatch.setattr(
        "tfc.utils.storage_client.ensure_bucket",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        rl_sessions,
        "relay_buffered",
        lambda *args, **kwargs: (200, b"{}", "application/json"),
    )

    res = trainer.post(
        "/simulate/api/rl/v1/delete",
        HTTP_X_SESSION_ID=str(session.id),
    )
    assert res.status_code == 200
    session.refresh_from_db()
    assert session.log_key == ""


def test_delete_view_returns_200_when_fetch_episode_log_raises_value_error(
    lock, organization, workspace, trainer, monkeypatch
):
    """DeleteView.post must still return 200 if fetch_episode_log raises."""
    now = timezone.now()
    session = RlSession.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        locked_version=lock,
        state=RlSession.State.READY,
        provider_ref="sbx-val-err",
        sandbox_session_id="sbx-sess-val-err",
        task="s1",
        split="train",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
    )

    def _raise_value_error(_session_id):
        raise ValueError("unexpected log fetch error")

    monkeypatch.setattr(rl_sessions, "fetch_episode_log", _raise_value_error)
    monkeypatch.setattr(
        rl_sessions,
        "relay_buffered",
        lambda *args, **kwargs: (200, b"{}", "application/json"),
    )

    res = trainer.post(
        "/simulate/api/rl/v1/delete",
        HTTP_X_SESSION_ID=str(session.id),
    )
    assert res.status_code == 200
    session.refresh_from_db()
    assert session.log_key == ""


def test_fetch_episode_log_maps_alk_tool_trace_rows_and_counts_errors(
    lock, organization, workspace, monkeypatch
):
    """ALK /episode_log emits _alk_tool_trace rows (name/ok/error/at); fetch_episode_log
    must count ok=False / error rows in log_error_count."""
    now = timezone.now()
    session = RlSession.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        locked_version=lock,
        state=RlSession.State.READY,
        provider_ref="sbx-alk-trace",
        sandbox_session_id="sbx-sess-alk-trace",
        task="s1",
        split="train",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
    )

    class FakePreview:
        url = "http://sandbox.local"
        headers = {}

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "rows": [
                    {
                        "name": "lookup_order",
                        "ok": True,
                        "at": 1733840000.0,
                        "outcome": "committed",
                    },
                    {
                        "name": "cancel_order",
                        "ok": False,
                        "error": "order not found",
                        "at": 1733840001.5,
                        "outcome": "refused",
                    },
                ]
            }

    class FakeStorage:
        def bucket_exists(self, *args, **kwargs):
            return True

        def put_object(self, *args, **kwargs):
            return None

    monkeypatch.setattr(rl_sessions, "_preview", lambda ref: FakePreview())
    monkeypatch.setattr(
        "simulate.services.rl_sessions.requests.get",
        lambda *args, **kwargs: FakeResp(),
    )
    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client",
        lambda: FakeStorage(),
    )
    monkeypatch.setattr(
        "tfc.utils.storage_client.ensure_bucket",
        lambda *args, **kwargs: None,
    )

    assert rl_sessions.fetch_episode_log(session.id) is True
    session.refresh_from_db()
    assert session.log_error_count == 1
