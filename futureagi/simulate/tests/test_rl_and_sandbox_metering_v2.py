"""Unit tests for RL environment model usage and canonical sandbox compute metering."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from simulate.serializers.harness_usage import HarnessUsageRecordSerializer
from simulate.services import harness_usage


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


def test_emit_harness_usage_provider_cost_does_not_double_bill():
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
        started_at=datetime.now(tz=UTC) - timedelta(minutes=1),
        finished_at=datetime.now(tz=UTC),
        result_receipts=SimpleNamespace(
            select_related=lambda *_a: SimpleNamespace(all=lambda: [receipt])
        ),
        receipt_history={},
    )
    rec = {
        "id": str(uuid4()),
        "action": "text_call",
        "scenario_key": "s1",
        "amount": 1000,
        "occurred_at": datetime.now(tz=UTC),
        "funding": "platform",
        "outcome": "completed",
        "provider_cost_usd": 0.50,
    }
    with (
        patch("simulate.services.harness_usage.is_oss", return_value=False),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        # The stub job has no authored modality; the job is a text environment.
        patch(
            "simulate.services.harness_usage._expected_harness_call_action",
            return_value="text_call",
        ),
    ):
        harness_usage.emit_harness_usage(attempt, {"records": [rec]})

    assert len(emitted) == 1
    assert emitted[0].event_type == "rl_environment_model_micros"
    assert emitted[0].amount == 500_000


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
