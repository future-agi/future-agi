"""Customer ledger entries API and CSV exports never expose internal markup columns."""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from ee.usage.services.ledger_reads import _ENTRY_COLUMNS, _csv, entry_json

SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "contracts"
    / "billing-ledger-read-v1.schema.json"
)


def _sample_entry():
    now = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
    return SimpleNamespace(
        id=uuid4(),
        kind="spend",
        amount_micros=-500_000,
        occurred_at=now,
        created_at=now,
        product="gateway",
        dimension="managed_spend",
        quantity=500_000,
        unit="usd_micros",
        funding="purchased",
        period="2026-10",
        late_of_period="",
        workspace_id=uuid4(),
        agent_id="agent-1",
        agent_run_id="run-1",
        api_key_id="key-1",
        purpose="chat",
        source_kind="gateway_request",
        source_ref="req-1",
        request_id="req-1",
        model="openai/gpt-4o-mini",
        markup_bps=500,
        markup_micros=25_000,
        price_catalog_version="v1",
        catalog_snapshot_id="snap-1",
        stripe_ref="",
        expires_at=None,
        category="model",
    )


def test_entry_json_and_csv_omit_markup_columns():
    payload = entry_json(_sample_entry())
    for forbidden in ("markup_bps", "markup_usd", "markup_micros"):
        assert forbidden not in payload
        assert forbidden not in _ENTRY_COLUMNS

    csv_text = _csv([payload], _ENTRY_COLUMNS)
    header = csv_text.splitlines()[0].split(",")
    for forbidden in ("markup_bps", "markup_usd", "markup_micros"):
        assert forbidden not in header


def test_ledger_read_schema_omits_markup_bps():
    schema = json.loads(SCHEMA_PATH.read_text())
    entry_def = schema["$defs"]["Entry"]
    assert "markup_bps" not in entry_def["required"]
    assert "markup_bps" not in entry_def["properties"]
    assert "markup_usd" not in entry_def["properties"]
