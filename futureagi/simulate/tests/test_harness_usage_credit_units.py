"""Unit tests pinning simulation credit USD scale parity with Pricing V2."""

from __future__ import annotations

from decimal import Decimal

import pytest

from simulate.services.harness_usage import (
    SIMULATION_CREDIT_USD,
    SIMULATION_CREDITS_PER_USD,
    credits_decimal,
    credits_of,
    usd_from_simulation_credits,
)


@pytest.mark.unit
def test_simulation_credit_unit_constants_and_roundtrip():
    """Pin 1 simulation credit = $0.01 (100 simulation credits = $1.00 Pricing V2 credit)."""
    assert SIMULATION_CREDIT_USD == Decimal("0.01")
    assert SIMULATION_CREDITS_PER_USD == Decimal("100")

    assert credits_decimal(Decimal("1.00")) == Decimal("100.00")
    assert credits_decimal(Decimal("0.01")) == Decimal("1.00")
    assert credits_decimal(Decimal("2.3456")) == Decimal("234.56")
    assert credits_decimal(None) == Decimal("0.00")

    assert credits_of(Decimal("1.50")) == 150.0
    assert usd_from_simulation_credits(100) == Decimal("1.0000")
    assert usd_from_simulation_credits(Decimal("234.56")) == Decimal("2.3456")
    assert usd_from_simulation_credits(None) == Decimal("0.0000")
