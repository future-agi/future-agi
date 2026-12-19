"""Voice simulation call duration normalization helpers (per-second, 10s floor)."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.services.voice_billing import (
    billable_voice_sim_minutes,
    billable_voice_sim_seconds,
    voice_sim_seconds_to_minutes,
)

# Legacy/custom per-minute rate fixtures used solely to verify per-second duration math.
# Under Pricing V2, separate per-minute voice simulation pricing is retired in favor
# of uniform simulation pricing (sandbox compute + model credits).
SAMPLE_RATE_A = Decimal("0.08")
SAMPLE_RATE_B = Decimal("0.04")
BOUNDARIES = [1, 10, 11, 59, 60, 61]


@pytest.mark.parametrize(
    ("duration", "seconds"),
    [(1, 10), (10, 10), (11, 11), (59, 59), (60, 60), (61, 61), (89, 89)],
)
def test_billable_seconds_floor_is_10s(duration, seconds):
    assert billable_voice_sim_seconds(duration) == Decimal(seconds)


@pytest.mark.parametrize("duration", [None, 0, -5, "", "abc", True, float("nan")])
def test_calls_that_never_connected_bill_nothing(duration):
    assert billable_voice_sim_seconds(duration) == Decimal(0)
    assert billable_voice_sim_minutes(duration) == Decimal(0)


def test_61_seconds_is_not_two_minutes():
    assert billable_voice_sim_minutes(61) == Decimal("1.016667")
    assert billable_voice_sim_minutes(60) == Decimal("1.000000")
    # The old round()-based emit billed 89 s as 1 minute.
    assert billable_voice_sim_minutes(89) == Decimal("1.483333")


@pytest.mark.parametrize(
    "rate", [SAMPLE_RATE_A, SAMPLE_RATE_B], ids=["rate_a", "rate_b"]
)
@pytest.mark.parametrize("duration", BOUNDARIES)
def test_cost_is_per_second_at_the_published_rate(rate, duration):
    billed_seconds = max(10, duration)
    usd = (billable_voice_sim_minutes(duration) * rate).quantize(Decimal("0.0001"))
    expected = (Decimal(billed_seconds) * rate / 60).quantize(Decimal("0.0001"))
    assert usd == expected


def test_10s_call_scales_proportionally_not_whole_minute():
    usd = (billable_voice_sim_minutes(10) * SAMPLE_RATE_A).quantize(Decimal("0.0001"))
    assert usd == Decimal("0.0133")


def test_seconds_convert_to_minutes_once():
    total = sum((billable_voice_sim_seconds(d) for d in (10, 10, 10)), Decimal(0))
    assert voice_sim_seconds_to_minutes(total) == Decimal("0.500000")


def _call_model(*durations):
    """Stand-in for CallExecution whose query yields voice calls of `durations`."""
    from simulate.models import CallExecution

    voice = CallExecution.SimulationCallType.VOICE
    manager = MagicMock()
    manager.filter.return_value.values_list.return_value = [
        (voice, d) for d in durations
    ]
    return SimpleNamespace(
        no_workspace_objects=manager,
        SimulationCallType=CallExecution.SimulationCallType,
    )


@pytest.mark.parametrize(
    "rate", [SAMPLE_RATE_A, SAMPLE_RATE_B], ids=["rate_a", "rate_b"]
)
@pytest.mark.parametrize("duration", BOUNDARIES)
def test_native_run_usage_and_cost_bill_per_second(rate, duration):
    """Run cost, run caps and resume checks read native_sim_usd/native_sim_usage."""
    from simulate.services import harness_usage

    with (
        patch.object(harness_usage, "CallExecution", _call_model(duration)),
        patch.object(harness_usage, "is_oss", return_value=False),
        patch.object(harness_usage, "_paid_unit_usd", return_value=rate),
    ):
        usage = harness_usage.native_sim_usage("exec")
        usd, _ = harness_usage.native_sim_usd("exec", config=SimpleNamespace())

    assert usage["voice_sim_minutes"] == billable_voice_sim_minutes(duration)
    assert usd == (Decimal(max(10, duration)) * rate / 60).quantize(Decimal("0.0001"))


def test_native_run_usage_sums_seconds_before_dividing():
    from simulate.services import harness_usage

    with patch.object(harness_usage, "CallExecution", _call_model(10, 61, 5)):
        usage = harness_usage.native_sim_usage("exec")
    # 10 + 61 + 10 (floor) = 81 seconds, not 1 + 2 + 1 whole minutes.
    assert usage["voice_sim_minutes"] == Decimal("1.350000")
