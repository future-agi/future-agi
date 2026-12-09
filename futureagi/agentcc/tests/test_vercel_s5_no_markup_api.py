"""S5 API tests: omit markup fields from catalog, credits summary, and statements;
balances carry over 1:1 in USD micros."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agentcc.serializers.managed_credits import STATEMENT_CSV_COLUMNS
from agentcc.views.managed_credits import (
    credit_statement,
    credit_summary,
    statement_csv_rows,
)
from agentcc.views.managed_models import (
    CATALOG_CACHE_KEY,
    AgentccManagedModelsViewSet,
    disabled_catalog,
)


def test_catalog_payload_has_no_markup_percent():
    assert "markup_percent" not in disabled_catalog()

    client = MagicMock()
    # Even if an upstream/cached response carried markup_percent, strip it.
    client.get_catalog.return_value = {
        "snapshot_id": "snap-1",
        "stale": False,
        "markup_percent": 5,
        "providers": [{"provider": "vercel", "source": "bundled", "models": 1}],
        "models": [
            {
                "id": "openai/gpt-4o",
                "provider": "vercel",
                "input_per_mtok": 2.5,
                "output_per_mtok": 10.0,
                "billed_input_per_mtok": 2.5,
                "billed_output_per_mtok": 10.0,
            }
        ],
    }
    client.get_org_credits.return_value = {"balance_usd": 12.5, "markup_percent": 5}

    view = AgentccManagedModelsViewSet()
    fake_cache = {}
    with (
        patch("agentcc.views.managed_models.get_gateway_client", return_value=client),
        patch("agentcc.views.managed_models.cache.get", side_effect=fake_cache.get),
        patch(
            "agentcc.views.managed_models.cache.set",
            side_effect=lambda k, v, _ttl=None: fake_cache.__setitem__(k, v),
        ),
    ):
        resp = view.catalog(MagicMock())

    assert resp.status_code == 200
    payload = resp.data["result"]
    assert "markup_percent" not in payload
    assert payload["models"][0]["input_per_mtok"] == 2.5
    assert payload["models"][0]["billed_input_per_mtok"] == 2.5

    # Status endpoint also omits markup_percent.
    org = SimpleNamespace(id="org-1")
    req = SimpleNamespace(organization=org)
    qs = MagicMock()
    qs.first.return_value = SimpleNamespace(managed_models={"enabled": True})
    with (
        patch("agentcc.views.managed_models.get_gateway_client", return_value=client),
        patch(
            "agentcc.views.managed_models.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=qs,
        ),
    ):
        status_resp = view.list(req)

    assert status_resp.status_code == 200
    status_result = status_resp.data["result"]
    assert "markup_percent" not in status_result
    assert status_result["balance_usd"] == 12.5
    assert CATALOG_CACHE_KEY in fake_cache


def test_statement_rows_have_no_markup_column():
    assert "markup_usd" not in STATEMENT_CSV_COLUMNS
    assert list(STATEMENT_CSV_COLUMNS) == [
        "line",
        "key",
        "count",
        "amount_usd",
        "estimated",
    ]

    before_qs = MagicMock()
    before_qs.order_by.return_value = before_qs
    before_qs.aggregate.return_value = {"total": 10_000_000}

    credit_qs = MagicMock()
    credit_qs.values_list.return_value = credit_qs
    credit_qs.annotate.return_value = [("topup", 5_000_000)]

    spend_qs = MagicMock()
    spend_qs.values.return_value = spend_qs
    spend_qs.annotate.return_value = spend_qs
    spend_qs.order_by.return_value = [
        {
            "model": "openai/gpt-4o",
            "usage_estimated": False,
            "count": 3,
            "billed": -2_500_000,
        }
    ]

    during_qs = MagicMock()
    during_qs.order_by.return_value = during_qs
    during_qs.aggregate.return_value = {"total": 2_500_000}

    def _filter(**kwargs):
        if "kind__in" in kwargs:
            return credit_qs
        return spend_qs

    during_qs.filter.side_effect = _filter

    ledger = SimpleNamespace(Kind=SimpleNamespace(SPEND="spend"))

    def _ledger_entries(_org, start=None, end=None):
        return before_qs if start is None else during_qs

    ledger.ledger_entries = _ledger_entries

    stmt = credit_statement(ledger, SimpleNamespace(pk="org-1"), 2026, 11)
    assert len(stmt["spend_by_model"]) == 1
    row = stmt["spend_by_model"][0]
    assert "markup_usd" not in row
    assert row == {
        "model": "openai/gpt-4o",
        "count": 3,
        "spend_usd": Decimal("2.500000"),
        "estimated": False,
    }

    csv_rows = statement_csv_rows(stmt)
    for csv_row in csv_rows:
        assert len(csv_row) == len(STATEMENT_CSV_COLUMNS)
    spend_csv = [r for r in csv_rows if r[0] == "spend"]
    assert spend_csv == [["spend", "openai/gpt-4o", 3, "2.500000", "false"]]


def test_balance_carries_over_one_to_one():
    org = SimpleNamespace(pk="org-carryover")
    ledger_balance = SimpleNamespace(
        credit_total_micros=30_000_000,  # $30.000000
        settled_spend_micros=2_500_000,  # $2.500000
        balance_micros=27_500_000,  # $27.500000
    )
    account = SimpleNamespace(
        version=2,
        settled_spend_micros=2_500_000,
        low_balance_threshold_micros=5_000_000,
        autoreload_enabled=False,
        autoreload_threshold_micros=None,
        autoreload_amount_micros=None,
        autoreload_disabled_reason="",
        last_reconciled_at=datetime(2026, 11, 1, tzinfo=UTC),
    )
    ledger = SimpleNamespace(
        get_account=lambda _org: account,
        ledger_balance=lambda _org: ledger_balance,
        freeze_reason=lambda _org: "",
    )
    gw_state = {
        "granted_total_micros": 30_000_000,
        "granted_version": 2,
        "spent_micros": 2_500_000,
        "held_micros": 100_000,
        "available_micros": 27_400_000,
        "markup_percent": 0,
    }
    active_cfg = SimpleNamespace(managed_models={"enabled": True})
    with (
        patch("agentcc.views.managed_credits._active_config", return_value=active_cfg),
        patch(
            "agentcc.views.managed_credits.gateway_credits.get_credits",
            return_value=gw_state,
        ),
        patch("agentcc.views.managed_credits._balance_exhausted", return_value=False),
        patch("agentcc.views.managed_credits._billing_available", return_value=True),
    ):
        summary = credit_summary(ledger, org)

    assert "markup_percent" not in summary
    assert summary["granted_usd"] == Decimal("30.000000")
    assert summary["settled_spend_usd"] == Decimal("2.500000")
    assert summary["available_usd"] == Decimal("27.500000")
    assert summary["gateway"] == {
        "spent_usd": Decimal("2.500000"),
        "held_usd": Decimal("0.100000"),
        "available_usd": Decimal("27.400000"),
    }
    assert summary["currency"] == "USD"
