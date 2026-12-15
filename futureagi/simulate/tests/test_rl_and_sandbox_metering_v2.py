"""Unit tests for RL 1.2x model pricing and canonical sandbox compute metering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.utils import timezone

from simulate.services import harness_usage


def test_billed_rl_environment_model_usd_applies_1_2x_markup():
    with patch.object(harness_usage, "is_oss", return_value=False):
        assert harness_usage.billed_rl_environment_model_usd(
            Decimal("10.00")
        ) == Decimal("12.000000")
    with patch.object(harness_usage, "is_oss", return_value=True):
        assert harness_usage.billed_rl_environment_model_usd(
            Decimal("10.00")
        ) == Decimal("10.00")


def test_emit_rl_environment_model_usage_emits_provider_micros():
    emitted = []
    attempt_id = uuid4()
    org_id = uuid4()
    with (
        patch.object(harness_usage, "is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        ok = harness_usage.emit_rl_environment_model_usage(
            org_id,
            Decimal("2.50"),
            attempt_id=attempt_id,
            workspace_id=uuid4(),
        )
    assert ok is True
    assert len(emitted) == 1
    ev = emitted[0]
    assert ev.event_type == "rl_environment_model_micros"
    assert ev.amount == 2_500_000
    assert ev.org_id == str(org_id)


def test_record_sandbox_runtime_emits_only_canonical_second_events_with_watermark():
    attempt_id = uuid4()
    job_id = uuid4()
    org_id = uuid4()
    ws_id = uuid4()
    start_ts = datetime(2026, 12, 12, 0, 0, 0, tzinfo=UTC)
    mid_ts = start_ts + timedelta(seconds=60)
    end_ts = start_ts + timedelta(seconds=150)

    current = SimpleNamespace(
        id=attempt_id,
        job=SimpleNamespace(
            id=job_id,
            organization_id=org_id,
            workspace_id=ws_id,
            payload={"runtime": {"cpu_units": 4, "memory_mb": 8192}},
        ),
        sandbox_runtime={"started_at": start_ts.isoformat()},
        save=MagicMock(),
    )
    current.job_id = job_id
    current.terminal_failure = None
    current.failure_attribution = None
    qs = MagicMock()
    qs.select_for_update.return_value.select_related.return_value.get.return_value = (
        current
    )
    qs.select_for_update.return_value.get.return_value = current
    qs.select_related.return_value.filter.return_value.first.return_value = current
    emitted = []

    def _capture_emit(ev):
        emitted.append(ev)
        return True

    with (
        patch.object(harness_usage, "is_cloud_billing_active", return_value=True),
        patch.object(harness_usage.transaction, "atomic"),
        patch.object(
            harness_usage.transaction, "on_commit", side_effect=lambda fn: fn()
        ),
        patch.object(
            harness_usage,
            "_enforce_run_credit_cap_after_sandbox_tick",
            return_value=False,
        ),
        patch.object(
            harness_usage.HostedHarnessAttempt,
            "no_workspace_objects",
            qs,
        ),
        patch("ee.usage.services.emitter.emit", side_effect=_capture_emit),
    ):
        with patch.object(harness_usage.timezone, "now", return_value=mid_ts):
            harness_usage.record_sandbox_runtime(current)
        with patch.object(harness_usage.timezone, "now", return_value=end_ts):
            harness_usage.record_sandbox_runtime(current, final=True)
        # Re-calling after final must be a no-op (no double billing).
        with patch.object(
            harness_usage.timezone, "now", return_value=end_ts + timedelta(seconds=30)
        ):
            harness_usage.record_sandbox_runtime(current, final=True)

    event_types = [ev.event_type for ev in emitted]
    assert event_types == [
        "sandbox_vcpu_seconds",
        "sandbox_ram_gib_seconds",
        "sandbox_vcpu_seconds",
        "sandbox_ram_gib_seconds",
    ]
    # Zero dual emission of *_hours events
    assert "sandbox_vcpu_hours" not in event_types
    assert "sandbox_ram_gib_hours" not in event_types
    # First delta: 60s * 4 vCPU = 240, 60s * 8 GiB = 480
    # Second delta: 90s * 4 vCPU = 360, 90s * 8 GiB = 720
    assert emitted[0].amount == 240.0
    assert emitted[1].amount == 480.0
    assert emitted[2].amount == 360.0
    assert emitted[3].amount == 720.0
    assert current.sandbox_runtime["billed_seconds"] == 150.0


def test_emit_harness_usage_routes_rl_environment_model_usage_tagged_by_job_and_attempt():
    from types import SimpleNamespace
    from uuid import uuid4

    job_id = uuid4()
    attempt_id = uuid4()
    org_id = uuid4()
    ws_id = uuid4()

    attempt = SimpleNamespace(
        id=attempt_id,
        created_at=timezone.now(),
        cleanup_verified_at=None,
        expires_at=None,
        receipt_history={
            "sc-1": {"status": "passed", "body": {"call": {"id": "c1"}}},
            "sc-2": {"status": "passed", "body": {"call": {"id": "c2"}}},
            "sc-byok": {"status": "passed", "body": {"call": {"id": "c3"}}},
        },
        _prefetched_objects_cache={"result_receipts": []},
        job=SimpleNamespace(
            id=job_id,
            organization_id=org_id,
            workspace_id=ws_id,
            test_execution_id="exec-1",
        ),
    )

    report = {
        "records": [
            {
                "id": "rec-rl-direct",
                "scenario_key": "sc-1",
                "action": "rl_environment_model_usd",
                "amount": "1.00",
                "occurred_at": timezone.now().isoformat(),
                "funding": "platform",
                "outcome": "completed",
            },
            {
                "id": "rec-with-cost",
                "scenario_key": "sc-2",
                "action": "text_call",
                "amount": 1500,
                "provider_cost_usd": "0.50",
                "occurred_at": timezone.now().isoformat(),
                "funding": "platform",
                "outcome": "completed",
            },
            {
                "id": "rec-byok",
                "scenario_key": "sc-byok",
                "action": "rl_environment_model_usd",
                "amount": "2.00",
                "occurred_at": timezone.now().isoformat(),
                "funding": "byok",
                "outcome": "completed",
            },
        ]
    }

    emitted = []
    with (
        patch.object(harness_usage, "is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        harness_usage.emit_harness_usage(attempt, report)

    rl_events = [e for e in emitted if e.event_type == "rl_environment_model_micros"]
    text_events = [e for e in emitted if e.event_type == "text_call"]
    # Guest-reported funding="byok" on a platform-funded job is retained for audit
    # only and does not waive RL model metering.
    assert len(rl_events) == 3
    assert len(text_events) == 1
    assert rl_events[0].amount == 1_000_000
    assert rl_events[0].properties["harness_job_id"] == str(job_id)
    assert rl_events[0].properties["attempt_id"] == str(attempt_id)
    assert rl_events[0].properties["scenario_key"] == "sc-1"
    assert rl_events[1].amount == 500_000
    assert rl_events[1].properties["scenario_key"] == "sc-2"
    assert rl_events[2].amount == 2_000_000
    assert rl_events[2].properties["scenario_key"] == "sc-byok"

    # Server-configured BYOK job skips platform RL model metering while still
    # emitting simulator call counts.
    attempt.job.payload = {"metadata": {"model_funding": "byok"}}
    emitted.clear()
    with (
        patch.object(harness_usage, "is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        harness_usage.emit_harness_usage(attempt, report)
    assert [e for e in emitted if e.event_type == "rl_environment_model_micros"] == []
    assert len([e for e in emitted if e.event_type == "text_call"]) == 1
