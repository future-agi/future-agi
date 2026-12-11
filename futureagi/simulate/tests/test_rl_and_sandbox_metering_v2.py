"""Unit tests for RL environment 1.2x model metering, active sandbox compute
metering (OME-1601), and deterministic hosted code check classification (OME-1814)."""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


def _install_fake_ee_emitter():
    emitted = []

    class _UsageEvent:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _BillingEventType:
        CODE_EVALUATOR = SimpleNamespace(value="code_evaluator")
        JEV_EVALUATOR = SimpleNamespace(value="jev_evaluator")

    ee_mod = sys.modules.setdefault("ee", ModuleType("ee"))
    usage_mod = sys.modules.setdefault("ee.usage", ModuleType("ee.usage"))
    schemas_mod = sys.modules.setdefault(
        "ee.usage.schemas", ModuleType("ee.usage.schemas")
    )
    events_mod = ModuleType("ee.usage.schemas.events")
    events_mod.UsageEvent = _UsageEvent
    event_types_mod = ModuleType("ee.usage.schemas.event_types")
    event_types_mod.BillingEventType = _BillingEventType
    services_mod = sys.modules.setdefault(
        "ee.usage.services", ModuleType("ee.usage.services")
    )
    emitter_mod = ModuleType("ee.usage.services.emitter")
    emitter_mod.emit = lambda ev: emitted.append(ev)

    ee_mod.usage = usage_mod
    usage_mod.schemas = schemas_mod
    usage_mod.services = services_mod
    schemas_mod.events = events_mod
    schemas_mod.event_types = event_types_mod
    services_mod.emitter = emitter_mod

    return emitted, {
        "ee.usage.schemas.events": events_mod,
        "ee.usage.schemas.event_types": event_types_mod,
        "ee.usage.services.emitter": emitter_mod,
    }


def test_rl_environment_model_multiplier_is_1_2x_in_cloud_and_1_0x_in_oss():
    from simulate.services import harness_usage

    with patch.object(harness_usage, "is_oss", return_value=False):
        assert harness_usage.billed_rl_environment_model_usd(
            Decimal("1.00")
        ) == Decimal("1.200000")
        assert harness_usage.billed_rl_environment_model_usd(
            Decimal("10.00")
        ) == Decimal("12.000000")

    with patch.object(harness_usage, "is_oss", return_value=True):
        assert harness_usage.billed_rl_environment_model_usd(
            Decimal("1.00")
        ) == Decimal("1.00")


def test_emit_rl_environment_model_usage_emits_micros_for_v2_1_2x_rating():
    from simulate.services import harness_usage

    emitted, mods = _install_fake_ee_emitter()
    org_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    with (
        patch.dict(sys.modules, mods),
        patch.object(harness_usage, "is_oss", return_value=False),
    ):
        ok = harness_usage.emit_rl_environment_model_usage(
            org_id,
            Decimal("2.50"),
            attempt_id=attempt_id,
        )
    assert ok is True
    assert len(emitted) == 1
    assert emitted[0].event_type == "rl_environment_model_micros"
    assert emitted[0].amount == 2_500_000
    assert emitted[0].org_id == str(org_id)


def test_paid_unit_usd_uses_v2_sandbox_rates_when_legacy_tiers_are_zero():
    from simulate.services import harness_usage

    fake_config = SimpleNamespace(get_pricing_tiers=lambda _dim: [])
    assert harness_usage._paid_unit_usd(fake_config, "sandbox_vcpu_hours") == Decimal(
        "0.048"
    )
    assert harness_usage._paid_unit_usd(
        fake_config, "sandbox_ram_gib_hours"
    ) == Decimal("0.015")
    assert harness_usage._paid_unit_usd(fake_config, "sandbox_seconds") == Decimal(
        "0.048"
    ) / Decimal("3600")
    assert harness_usage._paid_unit_usd(fake_config, "sandbox_cpu_seconds") == Decimal(
        "0.048"
    ) / Decimal("3600")
    assert harness_usage._paid_unit_usd(
        fake_config, "rl_environment_model_usd"
    ) == Decimal("1.2")


def test_record_sandbox_runtime_emits_idempotent_v2_vcpu_and_ram_seconds_in_cloud():
    from simulate.services import harness_usage

    emitted, mods = _install_fake_ee_emitter()
    org_id = uuid.uuid4()
    job_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    started = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    now_box = [started]

    fake_attempt = SimpleNamespace(
        id=attempt_id,
        sandbox_runtime={},
        job=SimpleNamespace(
            id=job_id,
            organization_id=org_id,
            workspace_id=uuid.uuid4(),
            payload={"sandbox": {"vcpus": 2, "ram_gib": 4}},
        ),
        save=MagicMock(),
    )

    class _FakeAtomic:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_manager = SimpleNamespace(
        select_for_update=lambda: SimpleNamespace(get=lambda id: fake_attempt)
    )

    with (
        patch.dict(sys.modules, mods),
        patch.object(harness_usage, "is_cloud_billing_active", return_value=True),
        patch.object(harness_usage.timezone, "now", side_effect=lambda: now_box[0]),
        patch.object(harness_usage.transaction, "atomic", return_value=_FakeAtomic()),
        patch.object(
            harness_usage.HostedHarnessAttempt, "no_workspace_objects", fake_manager
        ),
    ):
        # Start at t=0 -> 0s elapsed, nothing billed yet
        harness_usage.record_sandbox_runtime(fake_attempt, started=True)
        assert emitted == []

        # 30s active -> emits 60 vCPU-s + 120 GiB-s
        now_box[0] = started + timedelta(seconds=30)
        harness_usage.record_sandbox_runtime(fake_attempt)
        assert len(emitted) == 2
        by_type_1 = {e.event_type: e.amount for e in emitted}
        assert by_type_1 == {
            "sandbox_vcpu_seconds": 60.0,
            "sandbox_ram_gib_seconds": 120.0,
        }

        # Finalize at t=60s -> emits ONLY the remaining 30s delta (60 vCPU-s + 120 GiB-s)
        now_box[0] = started + timedelta(seconds=60)
        harness_usage.record_sandbox_runtime(fake_attempt, final=True)
        assert len(emitted) == 4
        by_type_2 = {e.event_type: e.amount for e in emitted[2:]}
        assert by_type_2 == {
            "sandbox_vcpu_seconds": 60.0,
            "sandbox_ram_gib_seconds": 120.0,
        }
        assert fake_attempt.sandbox_runtime["billed_seconds"] == pytest.approx(60.0)

        # Late call after teardown at t=90s -> ignored, ZERO extra events!
        now_box[0] = started + timedelta(seconds=90)
        harness_usage.record_sandbox_runtime(fake_attempt)
        assert len(emitted) == 4


def test_deterministic_hosted_code_check_classifies_as_code_evaluator():
    from sdk.utils import helpers

    _, mods = _install_fake_ee_emitter()
    wer_template = SimpleNamespace(
        name="word_error_rate",
        eval_type="code",
        config={"eval_type_id": "WordErrorRate"},
    )
    assert (
        helpers._is_deterministic_code_eval(eval_template=wer_template, model=None)
        is True
    )

    # Even if eval_type was not backfilled yet, word_error_rate name / config classifies as code!
    wer_unmigrated = SimpleNamespace(
        name="word_error_rate",
        eval_type="",
        config={},
    )
    assert (
        helpers._is_deterministic_code_eval(eval_template=wer_unmigrated, model=None)
        is True
    )

    llm_template = SimpleNamespace(
        name="faithfulness",
        eval_type="llm",
        config={"eval_type_id": "DeterministicEvaluator"},
    )
    assert (
        helpers._is_deterministic_code_eval(
            eval_template=llm_template, model="turing_large"
        )
        is False
    )

    with patch.dict(sys.modules, mods):
        assert (
            helpers._get_billing_event_type(
                "turing_large_evaluator", None, eval_template=wer_template
            )
            == "code_evaluator"
        )
        assert (
            helpers._get_billing_event_type(
                "turing_large_evaluator", "turing_large", eval_template=llm_template
            )
            == "turing_large_evaluator"
        )
