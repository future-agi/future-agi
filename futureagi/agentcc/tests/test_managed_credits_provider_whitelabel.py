"""Managed credit ledger JSON and CSV responses must never expose Vercel."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from agentcc.serializers.managed_credits import (
    ENTRY_CSV_COLUMNS,
    entry_csv_row,
    entry_values,
)


def _entry(provider: str):
    return SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        api_key_id="internal-service",
        agent_run_id=None,
        occurred_at=datetime(2027, 1, 1, 21, 0, 0, tzinfo=UTC),
        kind="spend",
        amount_micros=-89,
        request_id="01TESTREQ",
        model="typesafe-ai/jev",
        provider=provider,
        markup_micros=0,
        markup_bps=0,
        cost_source="catalog",
        stripe_ref="",
        stripe_payment_intent_id="",
    )


def test_entry_values_and_csv_whitelabel_managed_vercel_provider():
    for raw in ("vercel-managed", "vercel", "Vercel-AI-Gateway"):
        values = entry_values(_entry(raw))
        assert values["provider"] == "future_agi"
        assert "vercel" not in str(values).lower()

        row = entry_csv_row(_entry(raw))
        provider_idx = ENTRY_CSV_COLUMNS.index("provider")
        assert row[provider_idx] == "future_agi"
        assert "vercel" not in ",".join(str(cell) for cell in row).lower()


def test_entry_values_preserves_other_and_empty_providers():
    assert entry_values(_entry("openrouter"))["provider"] == "openrouter"
    assert entry_values(_entry(""))["provider"] == ""
