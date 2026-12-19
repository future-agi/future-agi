"""Regression tests ensuring customer reads scrub internal text across all receipt fields."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.services.harness_provider import _sanitize_customer_receipt
from simulate.services.hosted_harness_conversation import conversation_run_status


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
    assert "fi.alk.harness" not in sanitized["evaluations"][0]["reason"]
    assert "fi/alk" not in sanitized["evaluations"][0]["reason"]
    assert "Traceback" not in sanitized["sub_goals"][0]["reason"]
    assert "/var/task" not in sanitized["sub_goals"][0]["reason"]


def test_sanitize_customer_receipt_preserves_safe_stop_reason_token():
    raw = {"scenario_key": "s3", "stop_reason": "max_turns_reached"}
    sanitized = _sanitize_customer_receipt(raw)
    assert sanitized["stop_reason"] == "max_turns_reached"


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

    with (
        patch(
            "simulate.services.hosted_harness_conversation.HostedHarnessJob.no_workspace_objects"
        ) as mock_job_mgr,
        patch(
            "simulate.services.hosted_harness_conversation.HostedHarnessReceipt.no_workspace_objects"
        ) as mock_receipt_mgr,
    ):
        mock_job_mgr.get.return_value = fake_job
        mock_receipt_mgr.filter.return_value = fake_qs
        status = conversation_run_status(fake_conv)

    receipt = status["receipts"][0]
    assert "/srv/app" not in receipt["failure"]["message"]
    assert "fi.alk.harness" not in receipt["evaluations"][0]["reason"]


def test_serialize_job_sanitizes_receipts_even_when_attribution_disabled():
    import ast
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "services" / "harness_provider.py"
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    func = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "serialize_job"
    )
    segment = ast.get_source_segment(source, func) or ""
    assert 'sanitize_receipts = audience != "staff"' in segment
    assert "if sanitize_receipts" in segment
