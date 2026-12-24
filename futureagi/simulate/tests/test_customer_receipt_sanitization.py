"""Regression tests ensuring customer reads scrub internal text across all receipt fields."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from simulate.services.harness_provider import (
    _sanitize_customer_receipt,
    serialize_job,
)
from simulate.services.hosted_harness_conversation import (
    conversation_run_status,
    conversation_runs,
)


def test_sanitize_customer_receipt_handles_non_dict_failure():
    raw = {
        "scenario_key": "s1",
        "failure": "Traceback (most recent call last): /srv/work/fi/alk/runner.py crash",
    }
    sanitized = _sanitize_customer_receipt(raw)
    assert isinstance(sanitized["failure"], dict)
    assert "/srv/work" not in sanitized["failure"]["message"]
    assert "Traceback" not in sanitized["failure"]["message"]


def test_sanitize_customer_receipt_scrubs_evaluations_sub_goals_and_stop_reason():
    raw = {
        "scenario_key": "s2",
        "stop_reason": "Traceback (most recent call last): /tmp/alk/fi/alk/harness/run.py failed",
        "call": {
            "turns": 4,
            "duration_ms": 12000,
            "stop_reason": "Traceback (most recent call last): /tmp/alk/fi/alk/harness/call.py failed",
        },
        "evaluations": [
            {
                "name": "accuracy",
                "passed": False,
                "reason": "Error in fi.alk.harness.grader at /opt/fi/alk/runner.py",
            }
        ],
        "sub_goals": [
            {
                "name": "confirm_order",
                "passed": False,
                "reason": "Traceback (most recent call last): /var/task/fi/alk/step.py",
            }
        ],
    }
    sanitized = _sanitize_customer_receipt(raw)
    assert "Traceback" not in sanitized["stop_reason"]
    assert "fi/alk" not in sanitized["stop_reason"]
    assert "Traceback" not in sanitized["call"]["stop_reason"]
    assert "fi/alk" not in sanitized["call"]["stop_reason"]
    assert sanitized["call"]["turns"] == 4
    assert sanitized["call"]["duration_ms"] == 12000
    assert "fi.alk.harness" not in sanitized["evaluations"][0]["reason"]
    assert "fi/alk" not in sanitized["evaluations"][0]["reason"]
    assert "Traceback" not in sanitized["sub_goals"][0]["reason"]
    assert "/var/task" not in sanitized["sub_goals"][0]["reason"]


def test_sanitize_customer_receipt_preserves_safe_stop_reason_token():
    raw = {
        "scenario_key": "s3",
        "stop_reason": "max_turns_reached",
        "reason": "caller_disconnected",
        "benchmark_verdict": {"passed": True, "reason": "exact_match"},
        "call": {
            "turns": 3,
            "stop_reason": "agent_hangup",
            "target_metrics": {"provider_end_reason": "assistant-ended-call"},
        },
    }
    sanitized = _sanitize_customer_receipt(raw)
    assert sanitized["stop_reason"] == "max_turns_reached"
    assert sanitized["reason"] == "caller_disconnected"
    assert sanitized["benchmark_verdict"]["reason"] == "exact_match"
    assert sanitized["call"]["stop_reason"] == "agent_hangup"
    assert (
        sanitized["call"]["target_metrics"]["provider_end_reason"]
        == "assistant-ended-call"
    )


def test_sanitize_customer_receipt_scrubs_top_reason_benchmark_verdict_and_provider_end_reason():
    raw = {
        "scenario_key": "s4",
        "reason": "Traceback (most recent call last): /srv/app/fi/alk/runner.py boom",
        "benchmark_verdict": {
            "passed": False,
            "score": 0.0,
            "reason": "Error in fi.alk.harness.benchmark at /opt/fi/alk/grade.py",
        },
        "call": {
            "turns": 2,
            "target_metrics": {
                "latency_ms": 420,
                "provider_end_reason": "Traceback (most recent call last): /var/task/fi/alk/provider.py",
            },
        },
    }
    sanitized = _sanitize_customer_receipt(raw)
    assert "Traceback" not in sanitized["reason"]
    assert "/srv/app" not in sanitized["reason"]
    assert "fi.alk.harness" not in sanitized["benchmark_verdict"]["reason"]
    assert "/opt/fi/alk" not in sanitized["benchmark_verdict"]["reason"]
    assert sanitized["benchmark_verdict"]["passed"] is False
    assert "Traceback" not in sanitized["call"]["target_metrics"]["provider_end_reason"]
    assert "/var/task" not in sanitized["call"]["target_metrics"]["provider_end_reason"]
    assert sanitized["call"]["target_metrics"]["latency_ms"] == 420


def test_conversation_run_status_returns_sanitized_receipts_for_customer():
    raw_receipt = {
        "scenario_key": "s1",
        "failure": {
            "domain": "platform",
            "stage": "running",
            "code": "sandbox_lost",
            "message": "Internal crash at /srv/app/fi/alk/runner.py",
        },
        "evaluations": [
            {"name": "check", "reason": "fi.alk.harness.eval failed at /tmp/run.py"}
        ],
    }
    fake_job = SimpleNamespace(
        id="job-1",
        state="failed",
        current_stage="running",
        completed_count=0,
        failed_count=1,
        scenario_count=1,
        payload={"metadata": {"adjustments": []}},
    )
    fake_conv = SimpleNamespace(job_id="job-1")
    fake_qs = MagicMock()
    fake_qs.order_by.return_value = fake_qs
    fake_qs.values_list.return_value = [raw_receipt]
    fake_job_mgr = MagicMock()
    fake_job_mgr.get.return_value = fake_job
    fake_receipt_mgr = MagicMock()
    fake_receipt_mgr.filter.return_value = fake_qs

    with (
        patch(
            "simulate.services.hosted_harness_conversation.HostedHarnessJob",
            SimpleNamespace(no_workspace_objects=fake_job_mgr),
        ),
        patch(
            "simulate.services.hosted_harness_conversation.HostedHarnessReceipt",
            SimpleNamespace(no_workspace_objects=fake_receipt_mgr),
        ),
    ):
        status = conversation_run_status(fake_conv)

    receipt = status["receipts"][0]
    assert "/srv/app" not in receipt["failure"]["message"]
    assert "fi.alk.harness" not in receipt["evaluations"][0]["reason"]


def test_serialize_job_sanitizes_receipts_even_when_attribution_disabled():
    now = datetime(2026, 12, 19, tzinfo=UTC)
    raw_receipt = {
        "scenario_key": "s1",
        "stop_reason": "Traceback (most recent call last): /srv/app/fi/alk/runner.py",
        "failure": {
            "domain": "platform",
            "stage": "running",
            "code": "sandbox_lost",
            "message": "Internal crash at /srv/app/fi/alk/runner.py",
        },
        "evaluations": [
            {"name": "check", "reason": "fi.alk.harness.eval failed at /tmp/run.py"}
        ],
    }
    attempts_qs = MagicMock()
    attempts_qs.order_by.return_value.first.return_value = None
    fake_job = SimpleNamespace(
        id="job-1",
        pk="job-1",
        run_id="run-1",
        state="failed",
        current_stage="running",
        completed_count=0,
        failed_count=1,
        scenario_count=1,
        run_test_id=None,
        test_execution_id=None,
        stage_outputs=[],
        payload={"source": {"kind": "prompt"}, "metadata": {}, "runtime": {}},
        failure=None,
        updated_at=now,
        deadline_at=now,
        cancel_requested_at=None,
        cancel_confirmed_at=None,
        cancel_confirmed_by="",
        attempts=attempts_qs,
    )

    empty_qs = MagicMock()
    empty_qs.order_by.return_value.__getitem__.return_value = []
    empty_qs.select_related.return_value.order_by.return_value.__getitem__.return_value = []
    empty_qs.values_list.return_value = []
    empty_qs.first.return_value = None

    receipt_row = SimpleNamespace(body=raw_receipt, attempt_number=1)
    receipt_qs = MagicMock()
    receipt_qs.order_by.return_value.__getitem__.return_value = [receipt_row]

    empty_mgr = MagicMock()
    empty_mgr.filter.return_value = empty_qs
    receipt_mgr = MagicMock()
    receipt_mgr.filter.return_value = receipt_qs

    with (
        patch(
            "simulate.services.harness_failure_attribution.attribution_enabled",
            return_value=False,
        ),
        patch(
            "simulate.services.harness_provider.HostedHarnessStageOutput",
            SimpleNamespace(no_workspace_objects=empty_mgr),
        ),
        patch(
            "simulate.services.harness_provider.HostedHarnessScenario",
            SimpleNamespace(no_workspace_objects=empty_mgr),
        ),
        patch(
            "simulate.services.harness_provider.HostedHarnessReceipt",
            SimpleNamespace(no_workspace_objects=receipt_mgr),
        ),
        patch(
            "simulate.services.harness_provider.HostedHarnessExecution",
            SimpleNamespace(no_workspace_objects=empty_mgr),
        ),
        patch(
            "simulate.services.harness_provider.HostedHarnessConversation",
            SimpleNamespace(no_workspace_objects=empty_mgr),
        ),
        patch(
            "simulate.services.harness_provider._metadata_for_read",
            return_value={},
        ),
        patch(
            "simulate.services.harness_provider._source_for_read",
            return_value={"kind": "prompt"},
        ),
        patch(
            "simulate.services.harness_provider._retry_from",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_provider._public_build_checkpoint",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_provider._is_environment_build",
            return_value=False,
        ),
        patch(
            "simulate.services.harness_provider.run_cost_detail",
            return_value={},
        ),
        patch(
            "simulate.services.harness_environment.job_stage_for",
            return_value="running",
        ),
        patch(
            "simulate.services.harness_cancel.cancel_status",
            return_value={},
        ),
        patch(
            "simulate.services.harness_build_checkpoint.build_input_request_of",
            return_value=None,
        ),
        patch(
            "simulate.services.sandbox_admission.get_capacity_queue_summary",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_usage.harness_consumption",
            return_value={},
        ),
        patch(
            "simulate.services.harness_versioning.read.versioning_flags",
            return_value={},
        ),
        patch(
            "simulate.services.harness_versioning.upgrade_state.backfill_state",
            return_value={},
        ),
    ):
        customer_payload = serialize_job(
            fake_job, audience="customer", source_review=None
        )
        staff_payload = serialize_job(fake_job, audience="staff", source_review=None)

    customer_receipt = customer_payload["receipts"][0]
    assert "/srv/app" not in customer_receipt["failure"]["message"]
    assert "Traceback" not in customer_receipt["stop_reason"]
    assert "fi.alk.harness" not in customer_receipt["evaluations"][0]["reason"]
    assert staff_payload["receipts"][0] == raw_receipt


def test_conversation_runs_detail_scrubs_call_stop_reason_sub_goals_and_evaluations():
    run_uuid = uuid4()
    raw_receipt = {
        "scenario_attempt": 1,
        "call": {
            "turns": 5,
            "duration_ms": 15000,
            "stop_reason": "Traceback (most recent call last): /srv/app/fi/alk/call.py",
        },
        "sub_goals": [
            {
                "name": "verify_identity",
                "held": False,
                "judged": True,
                "reason": "Error in fi.alk.harness.judge at /var/task/fi/alk/judge.py",
            }
        ],
        "evaluations": [
            {
                "name": "policy_check",
                "reason": "Traceback (most recent call last): /opt/fi/alk/eval.py",
            }
        ],
        "failure": {
            "domain": "platform",
            "stage": "running",
            "code": "sandbox_lost",
            "message": "Internal crash at /srv/app/fi/alk/runner.py",
        },
    }
    fake_run = SimpleNamespace(
        id=run_uuid,
        state="failed",
        current_stage="running",
        failure=None,
    )
    fake_receipt = SimpleNamespace(
        scenario=SimpleNamespace(number=1, name="Refund flow", call_execution=None),
        execution=SimpleNamespace(trial_index=1, call_execution=None),
        status="failed",
        outcome="failed",
        attempt_number=1,
        body=raw_receipt,
    )
    fake_runs_qs = MagicMock()
    fake_runs_qs.filter.return_value.first.return_value = fake_run

    fake_receipts_qs = MagicMock()
    fake_receipts_qs.exclude.return_value = fake_receipts_qs
    fake_receipts_qs.annotate.return_value = fake_receipts_qs
    fake_receipts_qs.select_related.return_value = fake_receipts_qs
    fake_receipts_qs.order_by.return_value = [fake_receipt]
    fake_receipt_mgr = MagicMock()
    fake_receipt_mgr.filter.return_value = fake_receipts_qs

    fake_env = SimpleNamespace(id="env-1", environment=None)
    fake_conv = SimpleNamespace(job=fake_env)

    with (
        patch(
            "simulate.services.hosted_harness_conversation.user_environment_runs",
            return_value=fake_runs_qs,
        ),
        patch(
            "simulate.services.hosted_harness_conversation.HostedHarnessReceipt",
            SimpleNamespace(no_workspace_objects=fake_receipt_mgr),
        ),
        patch(
            "simulate.services.hosted_harness_conversation.current_receipt_filter",
            return_value=MagicMock(),
        ),
        patch(
            "simulate.services.hosted_harness_conversation.receipt_outcome_expressions",
            return_value=(MagicMock(), MagicMock()),
        ),
        patch(
            "simulate.services.hosted_harness_conversation.is_harness_verdict_withheld",
            return_value=False,
        ),
        patch(
            "simulate.services.harness_failure_attribution.attribution_enabled",
            return_value=False,
        ),
    ):
        customer_detail = conversation_runs(
            fake_conv, run_id=str(run_uuid), audience="customer"
        )
        staff_detail = conversation_runs(
            fake_conv, run_id=str(run_uuid), audience="staff"
        )

    c_call = customer_detail["calls"][0]
    assert "Traceback" not in c_call["stop_reason"]
    assert "fi/alk" not in c_call["stop_reason"]
    assert "fi.alk.harness" not in c_call["sub_goals"][0]["reason"]
    assert "/var/task" not in c_call["sub_goals"][0]["reason"]
    assert "Traceback" not in c_call["evaluations"][0]["reason"]
    assert "/opt/fi/alk" not in c_call["evaluations"][0]["reason"]
    assert "/srv/app" not in c_call["failure"]["message"]

    s_call = staff_detail["calls"][0]
    assert s_call["stop_reason"] == raw_receipt["call"]["stop_reason"]
    assert s_call["sub_goals"][0]["reason"] == raw_receipt["sub_goals"][0]["reason"]
    assert s_call["evaluations"][0]["reason"] == raw_receipt["evaluations"][0]["reason"]
