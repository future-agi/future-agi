"""Regression tests for Billing P0-2, P0-3, Managed Tool P1-1..P1-3, and Admin P2-2."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ValidationError

from ee.usage.admin import ScopedCreditGrantAdmin, ScopedCreditGrantInline
from ee.usage.models.custom_billing import ScopedCreditGrant
from ee.usage.serializers.contracts import (
    PricingCardDetailsResultSerializer,
    UsageBillingOverviewResultSerializer,
)
from ee.usage.services import billing_engine, rating, tool_credit_settlement
from ee.usage.views.custom_billing import enrich_billing_summary_payload


def _managed_tool_price_rate():
    return pytest.importorskip(
        "agentcc.models.managed_tool_price_rate"
    ).ManagedToolPriceRate


def _managed_tool_pricing():
    return pytest.importorskip("agentcc.services.managed_tool_pricing")


class TestBillingP02CustomBillingEnrichment:
    def test_enrich_billing_summary_payload_merges_and_strips_internal_fields(self):
        fake_org = SimpleNamespace(pk="org-123")
        raw_summary = {
            "custom_contract": {
                "active": True,
                "plan_key": "startup",
                "plan_display_name": "Startup Plan",
                "internal_notes": "SECRET_SALES_NOTE",
                "mercury_account_note": "SECRET_MERCURY_NOTE",
            },
            "scoped_credits": {
                "total_remaining_usd": 1000.0,
                "total_monthly_usd": 1000.0,
                "grants": [{"id": 1, "eligible_categories": ["observe", "evaluate"]}],
            },
        }
        with patch(
            "ee.usage.views.custom_billing.get_org_custom_billing_summary",
            return_value=raw_summary,
        ):
            merged = enrich_billing_summary_payload(
                fake_org, {"plan": "startup", "total": "0.00"}
            )

        assert merged["plan"] == "startup"
        assert merged["custom_contract"]["plan_display_name"] == "Startup Plan"
        assert "internal_notes" not in merged["custom_contract"]
        assert "mercury_account_note" not in merged["custom_contract"]
        assert merged["scoped_credits"]["total_remaining_usd"] == 1000.0

    def test_contract_serializers_accept_custom_contract_and_scoped_credits(self):
        assert "custom_contract" in UsageBillingOverviewResultSerializer().fields
        assert "scoped_credits" in UsageBillingOverviewResultSerializer().fields
        assert "custom_contract" in PricingCardDetailsResultSerializer().fields
        assert "scoped_credits" in PricingCardDetailsResultSerializer().fields


class TestBillingP03ScopedCreditsProductRating:
    def test_observe_and_evaluate_bill_reduction_and_mcp_sandbox_isolation(self):
        """Startup Plan $1,000/mo observe+evaluate credits reduce Observe & Evaluate bills
        and NEVER deduct on mcp or sandboxes."""
        fake_org = SimpleNamespace(pk="org-startup")
        remaining = {"balance": Decimal("1000.00")}

        def fake_consume(org, category, amount_usd=None, **kwargs):
            req = Decimal(str(amount_usd))
            if category in ("observe", "evaluate"):
                applied = min(remaining["balance"], req)
                remaining["balance"] -= applied
            else:
                applied = Decimal("0.00")
            rem = req - applied
            return {
                "applied_usd": applied,
                "remainder_to_bill_usd": rem,
                "applied_micros": int(applied * Decimal("1000000")),
                "remainder_micros": int(rem * Decimal("1000000")),
                "grants_used": [{"grant_id": 1, "applied_usd": applied}]
                if applied > 0
                else [],
                "idempotent_replay": False,
            }

        lines = [
            {"product": "observability", "amount_usd": Decimal("450.00")},
            {"product": "evals", "amount_usd": Decimal("700.00")},
            {"product": "mcp", "amount_usd": Decimal("120.00")},
            {"product": "sandboxes", "amount_usd": Decimal("80.00")},
        ]

        with patch(
            "ee.usage.services.scoped_credits.consume_scoped_credits",
            side_effect=fake_consume,
        ):
            result = billing_engine.apply_scoped_credits_to_invoice_lines(
                fake_org, lines, invoice_period="2026-12"
            )

        assert result["gross_total_usd"] == Decimal("1350.00")
        assert result["scoped_credits_applied_usd"] == Decimal("1000.00")
        assert result["net_total_usd"] == Decimal("350.00")

        by_cat = {item["credit_category"]: item for item in result["line_items"]}
        assert by_cat["observe"]["scoped_credits_applied_usd"] == Decimal("450.00")
        assert by_cat["observe"]["net_amount_usd"] == Decimal("0.00")
        assert by_cat["evaluate"]["scoped_credits_applied_usd"] == Decimal("550.00")
        assert by_cat["evaluate"]["net_amount_usd"] == Decimal("150.00")
        # Unallowed categories MUST NOT receive Startup Plan observe+evaluate credits
        assert by_cat["gateway_mcp"]["scoped_credits_applied_usd"] == Decimal("0.00")
        assert by_cat["gateway_mcp"]["net_amount_usd"] == Decimal("120.00")
        assert by_cat["sandboxes"]["scoped_credits_applied_usd"] == Decimal("0.00")
        assert by_cat["sandboxes"]["net_amount_usd"] == Decimal("80.00")

    def test_product_to_credit_category_mappings(self):
        assert rating.product_to_credit_category("tracing") == "observe"
        assert rating.product_to_credit_category("eval_judges") == "evaluate"
        assert rating.product_to_credit_category("mcp") == "gateway_mcp"
        assert rating.product_to_credit_category("sandboxes") == "sandboxes"


class TestManagedToolSettlementP11ZeroDoubleCharge:
    def test_no_unbounded_org_locks_dict(self):
        assert not hasattr(tool_credit_settlement, "_ORG_LOCKS")

    def test_replay_after_scoped_grant_added_never_double_charges(self):
        """If Attempt 1 settled against wallet (no scoped grant), and Attempt 2 replays
        the same event_id after an mcp scoped grant was added, consume_scoped_credits
        MUST NOT be called and charged_micros MUST be 0."""
        _managed_tool_pricing()
        fake_org = SimpleNamespace(pk="org-p11")
        existing_entry = SimpleNamespace(pk="entry-1", charge_state="settled_wallet")

        mock_account_qs = MagicMock()
        mock_account_qs.filter.return_value.first.return_value = None
        mock_entry_qs = MagicMock()
        mock_entry_qs.first.return_value = existing_entry

        with (
            patch.object(
                tool_credit_settlement.ManagedCreditAccount.objects,
                "select_for_update",
                return_value=mock_account_qs,
            ),
            patch.object(
                tool_credit_settlement.ManagedCreditEntry.objects,
                "filter",
                return_value=mock_entry_qs,
            ),
            patch.object(
                tool_credit_settlement,
                "consume_scoped_credits",
            ) as mock_consume,
            patch.object(
                tool_credit_settlement.managed_credits,
                "settle_spend",
            ) as mock_settle,
            patch("ee.usage.services.tool_credit_settlement.transaction.atomic"),
        ):
            res = tool_credit_settlement.settle_managed_tool_call(
                fake_org,
                event_id="evt-replay-1",
                app_id="exa",
                tool_name="search",
                credential_type="managed_vendor",
                succeeded=True,
            )

        assert res.idempotent_replay is True
        assert res.charged_micros == 0
        assert res.scoped_applied_micros == 0
        assert res.wallet_debited_micros == 0
        assert res.wallet_entry_id == "entry-1"
        mock_consume.assert_not_called()
        mock_settle.assert_not_called()


class TestManagedToolIngestionP12CredentialType:
    def test_credential_type_field_and_text_helper_allow_managed_vendor(self):
        AgentccToolCall = pytest.importorskip(
            "agentcc.models.mcp_tool_call"
        ).AgentccToolCall
        _text = pytest.importorskip("agentcc.services.mcp_tool_call_ingestion")._text
        field = AgentccToolCall._meta.get_field("credential_type")
        assert field.max_length == 32
        assert _text("managed_vendor", 32) == "managed_vendor"


class TestManagedToolPricingP13ValidationAndSSRF:
    def test_check_constraints_present_on_model(self):
        ManagedToolPriceRate = _managed_tool_price_rate()
        names = {c.name for c in ManagedToolPriceRate._meta.constraints}
        assert "agentcc_mtpr_upstream_gte_0" in names
        assert "agentcc_mtpr_markup_bps_range" in names

    def test_sync_managed_tool_rates_rejects_negative_upstream_via_full_clean(self):
        ManagedToolPriceRate = _managed_tool_price_rate()
        managed_tool_pricing = _managed_tool_pricing()
        mock_qs = MagicMock()
        mock_qs.filter.return_value.first.return_value = None
        with (
            patch.object(
                ManagedToolPriceRate.objects,
                "select_for_update",
                return_value=mock_qs,
            ),
            patch("agentcc.services.managed_tool_pricing.transaction.atomic"),
        ):
            with pytest.raises(ValidationError):
                managed_tool_pricing.sync_managed_tool_rates(
                    [
                        {
                            "app_id": "exa",
                            "upstream_usd_per_unit": "-0.01",
                            "markup_bps": 2000,
                        }
                    ]
                )

    def test_ssrf_private_and_metadata_ips_blocked(self):
        managed_tool_pricing = _managed_tool_pricing()
        if not hasattr(managed_tool_pricing, "load_rates_from_json_source"):
            pytest.skip(
                "this build serves price cards from code; no URL or file loader"
            )
        for bad_url in (
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1:8080/prices.json",
            "http://10.0.0.1/prices.json",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://localhost/prices.json",
        ):
            with pytest.raises(ValueError):
                managed_tool_pricing.load_rates_from_json_source(bad_url)

    def test_feed_size_cap_enforced(self, tmp_path: Path):
        managed_tool_pricing = _managed_tool_pricing()
        if not hasattr(managed_tool_pricing, "load_rates_from_json_source"):
            pytest.skip(
                "this build serves price cards from code; no URL or file loader"
            )
        big_file = tmp_path / "huge.json"
        big_file.write_bytes(b" " * (managed_tool_pricing.MAX_PRICING_FEED_BYTES + 10))
        with pytest.raises(ValueError, match="maximum allowed size"):
            managed_tool_pricing.load_rates_from_json_source(str(big_file))

    def test_expired_db_rate_is_not_served(self):
        ManagedToolPriceRate = _managed_tool_price_rate()
        managed_tool_pricing = _managed_tool_pricing()
        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        expired_row = SimpleNamespace(
            app_id="exa",
            tool_name="",
            unit="search",
            upstream_usd_per_unit=Decimal("9.990000"),
            markup_bps=2000,
            free_on_failure=True,
            max_usd_per_call=None,
            vendor_pricing_url="",
            last_verified_at=now - timedelta(days=30),
            price_effective_until=now - timedelta(hours=1),
        )
        with patch.object(
            ManagedToolPriceRate.objects, "filter", return_value=[expired_row]
        ):
            resolved = managed_tool_pricing.resolve_managed_tool_rate("exa", now=now)

        assert resolved is not None
        assert resolved.source == "code_default"
        assert resolved.upstream_usd_per_unit != Decimal("9.990000")


class TestAdminP22ImmutableLedger:
    def test_remaining_balance_usd_readonly_on_existing_grant(self):
        admin_inst = ScopedCreditGrantAdmin(ScopedCreditGrant, MagicMock())
        existing = SimpleNamespace(pk=42)
        assert "remaining_balance_usd" in admin_inst.get_readonly_fields(
            MagicMock(), obj=existing
        )
        assert "remaining_balance_usd" not in admin_inst.get_readonly_fields(
            MagicMock(), obj=None
        )
        assert "remaining_balance_usd" in ScopedCreditGrantInline.readonly_fields
