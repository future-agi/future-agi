"""Regression test for Tab 3 P1-4: monthly credit statement & CSV include platform_usage_usd."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from agentcc.views.managed_credits import credit_statement, statement_csv_rows
from ee.usage.models.managed_credits import ManagedCreditEntry
from ee.usage.services import managed_credits as ledger

pytestmark = pytest.mark.django_db


def test_credit_statement_reconciles_platform_usage_debits(organization):
    now = datetime.now(tz=timezone.utc)

    # Current month: $20.00 grant, $8.00 platform usage debit, $2.00 model spend -> $10.00 closing
    ManagedCreditEntry.objects.create(
        organization=organization,
        kind=ManagedCreditEntry.Kind.GRANT,
        amount_micros=20_000_000,
        idempotency_key="stmt-grant-1",
    )
    ManagedCreditEntry.objects.create(
        organization=organization,
        kind=ManagedCreditEntry.Kind.USAGE_DEBIT,
        amount_micros=-8_000_000,
        idempotency_key="stmt-usage-1",
    )
    ManagedCreditEntry.objects.create(
        organization=organization,
        kind=ManagedCreditEntry.Kind.SPEND,
        amount_micros=-2_000_000,
        model="gpt-4o",
        idempotency_key="stmt-model-1",
    )

    stmt = credit_statement(ledger, organization, now.year, now.month)
    assert Decimal(stmt["opening_balance"]) == Decimal("0.00")
    assert Decimal(stmt["credits_by_kind"]["grant"]) == Decimal("20.00")
    assert Decimal(stmt["platform_usage_usd"]) == Decimal("8.00")
    assert stmt["platform_usage_count"] == 1
    assert Decimal(stmt["other_adjustments_usd"]) == Decimal("0.00")
    assert Decimal(stmt["closing_balance"]) == Decimal("10.00")

    # Verify exact reconciliation: opening + credits - model_spend - platform_usage == closing
    credits_sum = sum(Decimal(v) for v in stmt["credits_by_kind"].values())
    model_sum = sum(Decimal(line["spend_usd"]) for line in stmt["spend_by_model"])
    assert (
        Decimal(stmt["opening_balance"])
        + credits_sum
        - model_sum
        - Decimal(stmt["platform_usage_usd"])
        + Decimal(stmt["other_adjustments_usd"])
        == Decimal(stmt["closing_balance"])
    )

    csv_rows = statement_csv_rows(stmt)
    assert any(r[0] == "platform_usage" and Decimal(r[3]) == Decimal("8.00") for r in csv_rows)

    # Next month's opening balance matches this month's closing balance ($10.00)
    next_year = now.year + (now.month // 12)
    next_month = (now.month % 12) + 1
    next_stmt = credit_statement(ledger, organization, next_year, next_month)
    assert Decimal(next_stmt["opening_balance"]) == Decimal("10.00")
    assert Decimal(next_stmt["platform_usage_usd"]) == Decimal("0.00")
    assert Decimal(next_stmt["closing_balance"]) == Decimal("10.00")
