"""Unit tests for RL environment model usage and canonical sandbox compute metering."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from simulate.serializers.harness_usage import HarnessUsageRecordSerializer
from simulate.services import harness_usage
from simulate.tests.test_harness_usage import (  # noqa: F401
    hosted_attempt as hosted_attempt,
)


def test_emit_rl_environment_model_usage_emits_provider_micros():
    emitted = []
    with (
        patch("simulate.services.harness_usage.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        ok = harness_usage.emit_rl_environment_model_usage(
            org_id="org-1",
            provider_cost_usd=Decimal("0.50"),
            event_id=str(uuid4()),
            workspace_id="ws-1",
        )
    assert ok is True
    assert len(emitted) == 1
    assert emitted[0].event_type == "rl_environment_model_micros"
    assert emitted[0].amount == 500_000


def _emitted_for_a_call(*, uses_v2_pricing, and_also=(), **reported):
    """The usage events for one call of a text environment, reported like this."""
    emitted = []
    job = SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        workspace_id=uuid4(),
        test_execution_id=uuid4(),
    )
    receipt = SimpleNamespace(
        execution_id=None,
        scenario=SimpleNamespace(scenario_key="s1"),
        status="passed",
        body={"call": {"id": "c1", "status": "completed"}},
    )
    attempt = SimpleNamespace(
        id=uuid4(),
        job=job,
        created_at=datetime.now(tz=UTC) - timedelta(minutes=2),
        started_at=datetime.now(tz=UTC) - timedelta(minutes=1),
        finished_at=datetime.now(tz=UTC),
        cleanup_verified_at=None,
        expires_at=None,
        result_receipts=SimpleNamespace(
            select_related=lambda *_a: SimpleNamespace(all=lambda: [receipt])
        ),
        receipt_history={},
    )
    rec = {
        "id": str(uuid4()),
        "scenario_key": "s1",
        "occurred_at": datetime.now(tz=UTC).isoformat(),
        "funding": "platform",
        "outcome": "completed",
        **reported,
    }
    records = [rec, *({**rec, "id": str(uuid4()), **more} for more in and_also)]
    with (
        patch("simulate.services.harness_usage.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        # The stub job has no authored modality; the job is a text environment.
        patch(
            "simulate.services.harness_usage._expected_harness_call_action",
            return_value="text_call",
        ),
        patch(
            "simulate.services.harness_usage._org_uses_v2_pricing",
            return_value=uses_v2_pricing,
        ),
        patch(
            "simulate.services.harness_usage._is_new_organization",
            return_value=False,
        ),
    ):
        harness_usage.emit_harness_usage(attempt, {"records": records})
    return [(event.event_type, event.amount) for event in emitted]


@pytest.mark.parametrize(
    ("action", "amount"),
    [("rl_environment_model_usd", 0.5), ("rl_environment_model_micros", 500_000)],
)
def test_a_report_of_the_model_cost_counts_on_pricing_v2_only(action, amount):
    call = {"action": action, "amount": amount}

    assert _emitted_for_a_call(uses_v2_pricing=True, **call) == [
        ("rl_environment_model_micros", 500_000)
    ]
    assert _emitted_for_a_call(uses_v2_pricing=False, **call) == []


def test_a_cost_without_its_call_is_named_in_the_log_of_an_older_plan(caplog):
    """The call can come in a later report, and would be counted twice then."""
    cost = {"action": "rl_environment_model_usd", "amount": 0.5}
    call = {"action": "text_call", "amount": 1000}
    named = "harness_usage_model_cost_without_a_call"

    assert _emitted_for_a_call(uses_v2_pricing=False, **cost) == []
    assert [record.message for record in caplog.records].count(named) == 1
    caplog.clear()

    assert _emitted_for_a_call(uses_v2_pricing=False, **cost, and_also=[call]) == [
        ("text_call", 1000)
    ]
    assert named not in [record.message for record in caplog.records]


@pytest.mark.parametrize(
    ("uses_v2_pricing", "event_type", "amount"),
    [
        (True, "rl_environment_model_micros", 500_000),
        # A plan from before Pricing V2 limits and invoices the tokens.
        (False, "text_call", 1000),
    ],
)
def test_emit_harness_usage_provider_cost_does_not_double_bill(
    uses_v2_pricing, event_type, amount
):
    call = {"action": "text_call", "amount": 1000, "provider_cost_usd": 0.50}

    assert _emitted_for_a_call(uses_v2_pricing=uses_v2_pricing, **call) == [
        (event_type, amount)
    ]


def test_emit_harness_usage_keeps_call_units_for_a_plan_from_before_v2():
    """The invoice of such a plan has no price for model cost, so a call that also
    reports its cost must still arrive as the tokens it used, once."""
    emitted = []
    now = datetime.now(tz=UTC)
    job = SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        workspace_id=uuid4(),
        test_execution_id=uuid4(),
    )
    receipt = SimpleNamespace(
        execution_id=None,
        scenario=SimpleNamespace(scenario_key="s1"),
        status="passed",
        body={"call": {"id": "c1", "status": "completed"}},
    )
    attempt = SimpleNamespace(
        id=uuid4(),
        job=job,
        created_at=now - timedelta(minutes=1),
        cleanup_verified_at=None,
        expires_at=now + timedelta(minutes=1),
        result_receipts=SimpleNamespace(
            select_related=lambda *_a: SimpleNamespace(all=lambda: [receipt])
        ),
        receipt_history={},
    )
    records = [
        {
            "id": f"call-{n}",
            "action": "text_call",
            "scenario_key": "s1",
            "amount": 1000,
            "occurred_at": now.isoformat(),
            "funding": "platform",
            "outcome": "completed",
            "provider_cost_usd": 0.50,
        }
        for n in range(2)
    ]
    with (
        patch("simulate.services.harness_usage.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        patch(
            "simulate.services.harness_usage._org_uses_v2_pricing", return_value=False
        ) as uses_v2,
        patch(
            "simulate.services.harness_usage._is_new_organization", return_value=False
        ),
        patch(
            "simulate.services.harness_usage._expected_harness_call_action",
            return_value="text_call",
        ),
    ):
        harness_usage.emit_harness_usage(attempt, {"records": records})

    assert [(e.event_type, e.amount) for e in emitted] == [("text_call", 1000)] * 2
    assert [e.event_id for e in emitted] == [
        str(harness_usage.usage_event_id(attempt.id, r["id"])) for r in records
    ]
    uses_v2.assert_called_once_with(str(job.organization_id))


def test_harness_usage_record_serializer_accepts_provider_cost_and_rl_action():
    ser = HarnessUsageRecordSerializer(
        data={
            "id": str(uuid4()),
            "action": "rl_environment_model_micros",
            "scenario_key": "s1",
            "amount": 500000,
            "occurred_at": datetime.now(tz=UTC).isoformat(),
            "funding": "platform",
            "provider_cost_usd": 0.50,
        }
    )
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["provider_cost_usd"] == 0.50


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_record_sandbox_runtime_emits_only_canonical_second_events_with_watermark(
    hosted_attempt,  # noqa: F811
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    from ee.usage.services import emitter

    attempt = hosted_attempt.attempt
    start_ts = datetime(2026, 12, 12, 0, 0, 0, tzinfo=UTC)
    moment = [start_ts]
    emitted = []
    monkeypatch.setattr(harness_usage.timezone, "now", lambda: moment[0])
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(
        harness_usage, "_enforce_run_credit_cap_after_sandbox_tick", lambda *_: False
    )
    monkeypatch.setattr(emitter, "emit", emitted.append)

    def tick(at, **kwargs):
        moment[0] = at
        with django_capture_on_commit_callbacks(execute=True):
            harness_usage.record_sandbox_runtime(attempt, **kwargs)

    tick(start_ts, started=True, vcpus=4, ram_gib=8)
    tick(start_ts + timedelta(seconds=60))
    tick(start_ts + timedelta(seconds=150), final=True)
    # Re-calling after final must be a no-op (no double billing).
    tick(start_ts + timedelta(seconds=180), final=True)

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
    # Each interval has its own event ids, so a replayed interval is deduplicated.
    assert len({ev.event_id for ev in emitted}) == 4
    attempt.refresh_from_db()
    assert attempt.sandbox_runtime["billed_seconds"] == 150.0
