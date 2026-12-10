"""End-to-end tests for live-updatable Managed Tool Dynamic Pricing and
atomic, idempotent credit deduction (ScopedCreditGrant -> ManagedCreditAccount).
"""

from __future__ import annotations

import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.management import call_command
from django.db import close_old_connections
from django.test import RequestFactory
from django.utils import timezone

from accounts.models import Organization, User
from agentcc.admin import ManagedToolPriceRateAdmin
from agentcc.models import AgentccToolCall, ManagedToolPriceRate
from agentcc.services import connector_catalog, mcp_tool_call_ingestion
from agentcc.services.managed_tool_pricing import (
    DEFAULT_MANAGED_TOOL_RATES,
    MANAGED_TOOL_APP_IDS,
    build_tool_price_cards_payload,
    resolve_managed_tool_rate,
    seed_default_managed_tool_rates,
)
from agentcc.views.mcp_internal_tool_prices import tool_price_cards
from ee.usage.models.custom_billing import ScopedCreditGrant, ScopedCreditLedgerEntry
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.services import managed_credits
from ee.usage.services.tool_credit_settlement import settle_managed_tool_call

pytestmark = pytest.mark.django_db


def _make_org(name: str = "Pricing Test Org") -> Organization:
    return Organization.objects.create(name=name)


def _make_admin_user(org: Organization) -> User:
    email = f"pricing-admin-{secrets.token_hex(4)}@futureagi.com"
    kwargs = {
        "email": email,
        "is_staff": True,
        "is_superuser": True,
        "organization": org,
    }
    field_names = {f.name for f in User._meta.get_fields()}
    if "username" in field_names:
        kwargs["username"] = email.split("@")[0]
    return User.objects.create(**kwargs)


def _fund_wallet(org: Organization, micros: int) -> None:
    managed_credits.grant(
        org,
        micros,
        idempotency_key=f"seed-wallet-{org.pk}-{secrets.token_hex(6)}",
        note="test wallet seed",
        actor=None,
        staff_authorized=True,
    )


def _wallet_balance(org: Organization) -> int:
    acct = ManagedCreditAccount.objects.get(organization=org)
    return acct.granted_total_micros - acct.settled_spend_micros - acct.platform_spend_micros


class TestManagedToolPricingCatalogAndFeed:
    def test_all_26_instant_managed_connectors_seeded_and_served_by_internal_feed(self):
        assert len(DEFAULT_MANAGED_TOOL_RATES) == 26
        res = seed_default_managed_tool_rates()
        assert res["created"] + res["updated"] == 26
        assert ManagedToolPriceRate.objects.filter(is_active=True).count() == 26

        for app_id in MANAGED_TOOL_APP_IDS:
            rate = resolve_managed_tool_rate(app_id)
            assert rate is not None, f"Missing rate for {app_id}"
            assert rate.upstream_micros_per_unit > 0
            assert rate.billed_micros_per_unit >= rate.upstream_micros_per_unit
            assert rate.free_on_failure is True

        # Internal gateway feed API requires X-Agentcc-MCP-Internal auth.
        rf = RequestFactory()
        with patch(
            "agentcc.views.mcp_internal_tool_prices.internal_secret",
            return_value="test-gateway-hmac-secret",
        ):
            unauth = rf.get("/agentcc/internal/mcp/tool-price-cards/")
            assert tool_price_cards(unauth).status_code == 401

            bad_method = rf.post(
                "/agentcc/internal/mcp/tool-price-cards/",
                HTTP_X_AGENTCC_MCP_INTERNAL="test-gateway-hmac-secret",
            )
            assert tool_price_cards(bad_method).status_code == 405

            authed = rf.get(
                "/agentcc/internal/mcp/tool-price-cards/",
                HTTP_X_AGENTCC_MCP_INTERNAL="test-gateway-hmac-secret",
            )
            resp = tool_price_cards(authed)
            assert resp.status_code == 200
            assert resp["Cache-Control"] == "no-store"
            body = json.loads(resp.content)
            assert body["schema"] == "tool-price-card-v1"
            assert body["count"] >= 26
            returned_apps = {c["app_id"] for c in body["cards"] if c["tool_name"] == ""}
            assert MANAGED_TOOL_APP_IDS.issubset(returned_apps)

    def test_connector_catalog_exposes_managed_pricing_metadata(self):
        seed_default_managed_tool_rates()
        # Verify catalog app card helper returns managed_pricing for instant-managed apps.
        summary = build_tool_price_cards_payload()
        assert summary["count"] >= 26
        from agentcc.services.managed_tool_pricing import get_managed_pricing_summary

        exa_pricing = get_managed_pricing_summary("exa")
        assert exa_pricing is not None
        assert exa_pricing["upstream_usd_per_unit"] == "0.005000"
        assert exa_pricing["billed_usd_per_unit"] == "0.005000"
        assert exa_pricing["unit"] == "search"
        assert exa_pricing["markup_bps"] == 0
        assert exa_pricing["free_on_failure"] is True
        assert exa_pricing["last_verified_at"] is not None

        # Verify connector_catalog module imports managed_tool_pricing cleanly.
        assert hasattr(connector_catalog, "managed_tool_pricing")


class TestLiveAdminUpdatesAndSyncCommand:
    def test_admin_rate_update_immediately_changes_billed_micros(self):
        seed_default_managed_tool_rates()
        org = _make_org("Admin Live Rate Org")
        _fund_wallet(org, 1_000_000)

        # Initial Exa call: $0.005 upstream + 0% default pass-through = 5,000 micros.
        r1 = settle_managed_tool_call(
            org,
            event_id="evt-live-1",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            succeeded=True,
        )
        assert r1.upstream_cost_micros == 5_000
        assert r1.billed_cost_micros == 5_000
        assert r1.charged_micros == 5_000

        # Admin updates Exa rate in DB + invokes Django Admin bulk action to 10% (1000 bps).
        exa_row = ManagedToolPriceRate.objects.get(app_id="exa", tool_name="")
        exa_row.upstream_usd_per_unit = Decimal("0.010000")
        exa_row.is_custom_override = True
        exa_row.save()

        admin_user = _make_admin_user(org)
        rf = RequestFactory()
        req = rf.post("/admin/")
        req.user = admin_user
        req.session = {}
        req._messages = FallbackStorage(req)

        model_admin = ManagedToolPriceRateAdmin(ManagedToolPriceRate, admin.site)
        qs = ManagedToolPriceRate.objects.filter(pk=exa_row.pk)
        model_admin.action_set_markup_1000_bps(req, qs)
        model_admin.action_mark_verified(req, qs)

        # Next call immediately bills at $0.010 * 1.10 = 11,000 micros!
        r2 = settle_managed_tool_call(
            org,
            event_id="evt-live-2",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            succeeded=True,
        )
        assert r2.upstream_cost_micros == 10_000
        assert r2.billed_cost_micros == 11_000
        assert r2.markup_bps == 1000
        assert r2.charged_micros == 11_000

    def test_sync_managed_tool_pricing_command_preserves_custom_overrides_and_flags_stale(self, tmp_path):
        seed_default_managed_tool_rates()

        # Customize Exa and mark Tavily stale.
        exa = ManagedToolPriceRate.objects.get(app_id="exa", tool_name="")
        exa.upstream_usd_per_unit = Decimal("0.012345")
        exa.is_custom_override = True
        exa.save()

        tavily = ManagedToolPriceRate.objects.get(app_id="tavily", tool_name="")
        tavily.price_effective_until = timezone.now() - timedelta(days=2)
        tavily.save()

        feed_file = tmp_path / "rates.json"
        feed_file.write_text(
            json.dumps(
                {
                    "cards": [
                        {
                            "app_id": "exa",
                            "tool_name": "",
                            "unit": "search",
                            "upstream_usd_per_unit": "0.004000",
                            "markup_bps": 2000,
                        },
                        {
                            "app_id": "firecrawl",
                            "tool_name": "",
                            "unit": "page",
                            "upstream_usd_per_unit": "0.002000",
                            "markup_bps": 1500,
                        },
                        {
                            "app_id": "parallel-task",
                            "tool_name": "deep_research",
                            "unit": "task",
                            "upstream_usd_per_unit": "0.100000",
                            "markup_bps": 2000,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        out = StringIO()
        call_command("sync_managed_tool_pricing", from_json=str(feed_file), stdout=out)
        output_text = out.getvalue()
        assert "skipped_custom=1" in output_text
        assert "stale=1" in output_text
        assert "tavily" in output_text

        # Exa custom override was preserved; Firecrawl updated; parallel-task:deep_research created.
        exa.refresh_from_db()
        assert exa.upstream_usd_per_unit == Decimal("0.012345")
        firecrawl = ManagedToolPriceRate.objects.get(app_id="firecrawl", tool_name="")
        assert firecrawl.upstream_usd_per_unit == Decimal("0.002000")
        assert firecrawl.markup_bps == 1500
        deep_rate = resolve_managed_tool_rate("parallel-task", "deep_research")
        assert deep_rate is not None
        assert deep_rate.billed_micros_per_unit == 120_000

        # --force overwrites the custom override.
        out_force = StringIO()
        call_command(
            "sync_managed_tool_pricing",
            from_json=str(feed_file),
            force=True,
            stdout=out_force,
        )
        exa.refresh_from_db()
        assert exa.upstream_usd_per_unit == Decimal("0.004000")
        assert exa.is_custom_override is False


class TestRealCreditDeductionAndEdgeCases:
    def test_mcp_scoped_credits_deduct_first_then_spill_to_wallet(self):
        seed_default_managed_tool_rates()
        org = _make_org("Startup MCP Scoped Org")
        # Grant $0.010000 (10,000 micros) of MCP-scoped credits + $1.00 wallet.
        grant = ScopedCreditGrant.objects.create(
            organization=org,
            name="Startup MCP Credits",
            eligible_categories=["mcp"],
            monthly_amount_usd=Decimal("0.008000"),
            remaining_balance_usd=Decimal("0.008000"),
            active=True,
        )
        _fund_wallet(org, 1_000_000)

        # Call 1: Exa = 5,000 micros -> fully covered by scoped credits!
        r1 = settle_managed_tool_call(
            org,
            event_id="evt-scoped-1",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            succeeded=True,
        )
        assert r1.charge_state == "settled_scoped"
        assert r1.scoped_applied_micros == 5_000
        assert r1.wallet_debited_micros == 0
        assert r1.charged_micros == 5_000
        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("0.003000")
        assert _wallet_balance(org) == 1_000_000

        # Call 2: Exa = 5,000 micros -> 3,000 from scoped credits + 2,000 spillover to wallet!
        r2 = settle_managed_tool_call(
            org,
            event_id="evt-scoped-2",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            succeeded=True,
        )
        assert r2.charge_state == "settled_mixed"
        assert r2.scoped_applied_micros == 3_000
        assert r2.wallet_debited_micros == 2_000
        assert r2.charged_micros == 5_000
        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("0.000000")
        assert _wallet_balance(org) == 998_000

    def test_observe_only_scoped_credits_bypassed_and_wallet_debited_directly(self):
        seed_default_managed_tool_rates()
        org = _make_org("Observe Only Org")
        grant = ScopedCreditGrant.objects.create(
            organization=org,
            name="Startup Observe Only",
            eligible_categories=["observe", "evaluate"],
            monthly_amount_usd=Decimal("1000.00"),
            remaining_balance_usd=Decimal("1000.000000"),
            active=True,
        )
        _fund_wallet(org, 500_000)

        res = settle_managed_tool_call(
            org,
            event_id="evt-obs-bypass-1",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            succeeded=True,
        )
        assert res.charge_state == "settled_wallet"
        assert res.scoped_applied_micros == 0
        assert res.wallet_debited_micros == 5_000
        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("1000.000000")
        assert _wallet_balance(org) == 495_000

    def test_idempotency_replay_never_double_deducts(self):
        seed_default_managed_tool_rates()
        org = _make_org("Idempotent Org")
        grant = ScopedCreditGrant.objects.create(
            organization=org,
            name="MCP Small Grant",
            eligible_categories=["gateway_mcp"],
            monthly_amount_usd=Decimal("0.01"),
            remaining_balance_usd=Decimal("0.002000"),
            active=True,
        )
        _fund_wallet(org, 100_000)

        first = settle_managed_tool_call(
            org,
            event_id="evt-idem-99",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            succeeded=True,
        )
        assert first.idempotent_replay is False
        assert first.scoped_applied_micros == 2_000
        assert first.wallet_debited_micros == 3_000
        assert first.charged_micros == 5_000

        # Replay exact same event_id -> 0 extra micros deducted!
        replay = settle_managed_tool_call(
            org,
            event_id="evt-idem-99",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            succeeded=True,
        )
        assert replay.idempotent_replay is True
        assert replay.charged_micros == 0
        assert replay.scoped_applied_micros == 0
        assert replay.wallet_debited_micros == 0
        grant.refresh_from_db()
        assert grant.remaining_balance_usd == Decimal("0.000000")
        assert _wallet_balance(org) == 97_000
        assert ScopedCreditLedgerEntry.objects.filter(organization=org).count() == 1
        assert ManagedCreditEntry.objects.filter(
            organization=org, kind=ManagedCreditEntry.Kind.SPEND
        ).count() == 1

    def test_free_on_failure_and_byo_never_charge_credits(self):
        seed_default_managed_tool_rates()
        org = _make_org("Free And BYO Org")
        _fund_wallet(org, 100_000)

        failed = settle_managed_tool_call(
            org,
            event_id="evt-fail-1",
            app_id="exa",
            tool_name="search",
            credential_type="managed",
            succeeded=False,
        )
        assert failed.charge_state == "free_on_failure"
        assert failed.charged_micros == 0

        for cred_type in ("byok", "api_key", "oauth2", "org", "user", ""):
            byo = settle_managed_tool_call(
                org,
                event_id=f"evt-byo-{cred_type or 'empty'}",
                app_id="exa",
                tool_name="search",
                credential_type=cred_type,
                succeeded=True,
            )
            assert byo.charge_state == "byo"
            assert byo.charged_micros == 0

        assert _wallet_balance(org) == 100_000

    def test_mcp_tool_call_ingestion_stamps_pricing_and_settles_credits(self):
        seed_default_managed_tool_rates()
        org = _make_org("Ingestion Settlement Org")
        _fund_wallet(org, 100_000)

        inserted = mcp_tool_call_ingestion.ingest(
            [
                {
                    "event_id": "evt-ingest-managed-1",
                    "tool_call_id": "evt-ingest-managed-1",
                    "org_id": str(org.pk),
                    "server_id": "exa",
                    "tool": "exa_search",
                    "upstream_tool": "search",
                    "outcome": "success",
                    "is_error": False,
                    "billing_mode": "managed",
                    "credential_type": "managed",
                    "started_at": timezone.now().isoformat(),
                },
                {
                    "event_id": "evt-ingest-byo-1",
                    "tool_call_id": "evt-ingest-byo-1",
                    "org_id": str(org.pk),
                    "server_id": "exa",
                    "tool": "exa_search",
                    "upstream_tool": "search",
                    "outcome": "success",
                    "is_error": False,
                    "billing_mode": "byok",
                    "credential_type": "byok",
                    "started_at": timezone.now().isoformat(),
                },
            ]
        )
        assert inserted == 2
        row = AgentccToolCall.objects.get(event_id="evt-ingest-managed-1")
        assert row.upstream_cost_micros == 5_000
        assert row.billed_cost_micros == 5_000
        assert row.cost_source == "price_table"
        assert _wallet_balance(org) == 95_000


@pytest.mark.django_db(transaction=True)
class TestManagedToolSettlementConcurrency:
    def test_ten_parallel_settlements_deduct_exact_ten_times_rate(self):
        seed_default_managed_tool_rates()
        org = _make_org("Concurrency Org")
        _fund_wallet(org, 1_000_000)

        def _worker(idx: int):
            close_old_connections()
            try:
                return settle_managed_tool_call(
                    org,
                    event_id=f"evt-par-{idx}",
                    app_id="exa",
                    tool_name="search",
                    credential_type="managed",
                    succeeded=True,
                )
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(_worker, range(10)))

        assert len(results) == 10
        assert sum(r.charged_micros for r in results) == 50_000
        assert _wallet_balance(org) == 1_000_000 - 50_000
        assert (
            ManagedCreditEntry.objects.filter(
                organization=org, kind=ManagedCreditEntry.Kind.SPEND
            ).count()
            == 10
        )
