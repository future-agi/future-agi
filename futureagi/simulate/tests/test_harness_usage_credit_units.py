"""OME-1975: Pin unified Simulate credit scale (1 credit = $1.00, matching Billing & Plans)."""

from __future__ import annotations

from decimal import Decimal

from simulate.services.harness_usage import (
    SIMULATION_CREDIT_USD,
    SIMULATION_CREDITS_PER_USD,
    credits_decimal,
    credits_of,
    usd_from_simulation_credits,
)


def test_simulate_credits_unified_to_one_dollar_per_credit():
    assert SIMULATION_CREDIT_USD == Decimal("1.00")
    assert SIMULATION_CREDITS_PER_USD == Decimal("1")
    assert credits_decimal(Decimal("1.00")) == Decimal("1.00")
    assert credits_of(Decimal("1.00")) == 1.0
    assert credits_of(Decimal("0.01")) == 0.01
    assert usd_from_simulation_credits(Decimal("1")) == Decimal("1.0000")
    assert usd_from_simulation_credits(Decimal("2.50")) == Decimal("2.5000")
