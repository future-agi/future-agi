"""DB-backed regression tests for gateway credit sync, contract status defaults, and tool settlement ordering."""

from __future__ import annotations

import json
import time
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import redis
from django.conf import settings
from django.contrib import admin
from django.test import RequestFactory
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from agentcc.services.gateway_admin import credits as gateway_credits
from ee.usage.admin import OrganizationBillingContractAdmin
from ee.usage.models.custom_billing import (
    ContractPlanKeyChoices,
    ContractStatusChoices,
    OrganizationBillingContract,
    ScopedCreditGrant,
)
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.services import (
    gateway_push,
    ledger_reads,
    managed_credits,
    tool_credit_settlement,
)
from ee.usage.services import managed_settlement as ms
from ee.usage.tests.ledger_support import FakeGateway, patched_gateway

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _make_org(prefix: str = "BillingFixOrg") -> Organization:
    return Organization.objects.create(name=f"{prefix}-{uuid.uuid4().hex[:8]}")


def _make_superuser(prefix: str = "su") -> User:
    return User.objects.create(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.com",
        is_staff=True,
        is_superuser=True,
    )


def _redis_client() -> redis.Redis:
    return redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)


def _xadd_tool(rds: redis.Redis, org: Organization, record: dict[str, str]) -> str:
    rds.sadd(ms.OUTBOX_ORGS, str(org.pk))
    return rds.xadd(ms.outbox_key(str(org.pk)), record)


def _tool_outbox_record(
    org: Organization,
    request_id: str,
    event_key: str,
    *,
    billed_micros: int = 5250,
    upstream_cost_micros: int = 5250,
    markup_micros: int = 0,
    markup_bps: int = 0,
) -> dict[str, str]:
    return {
        "v": "1",
        "kind": "spend",
        "product": "tool",
        "org_id": str(org.pk),
        "request_id": request_id,
        "generation_id": request_id,
        "idempotency_key": event_key,
        "billed_micros": str(billed_micros),
        "upstream_cost_micros": str(upstream_cost_micros),
        "markup_micros": str(markup_micros),
        "markup_bps": str(markup_bps),
        "dimension": "web_search",
        "quantity": "1",
        "unit": "search_query",
        "vendor": "exa",
        "sku": "exa:search",
        "cost_source": "price_card",
        "charge_state": "charged",
        "platform_loss_micros": "0",
        "ts_ms": str(int(time.time() * 1000)),
    }


def test_gateway_admin_credits_client_puts_granted_and_gets_state():
    captured: list[tuple[str, str, dict | None, dict | None]] = []

    def _fake_request(
        self, method, path, params=None, json_body=None, extra_headers=None
    ):
        captured.append((method, path, params, json_body))
        return {
            "granted_total_micros": 5_000_000,
            "granted_version": 2,
            "spent_micros": 0,
            "held_micros": 0,
            "available_micros": 5_000_000,
        }

    with patch("agentcc.services.gateway_client.GatewayClient._request", _fake_request):
        put_res = gateway_credits.put_granted(
            "org/with space",
            granted_total_micros=5_000_000,
            version=2,
            settled_spend_floor_micros=100,
        )
        get_res = gateway_credits.get_credits("org/with space")

    assert put_res["granted_version"] == 2
    assert get_res["available_micros"] == 5_000_000
    assert captured == [
        (
            "PUT",
            "/-/orgs/org%2Fwith%20space/credits/granted",
            None,
            {
                "granted_total_micros": 5_000_000,
                "version": 2,
                "settled_spend_floor_micros": 100,
            },
        ),
        ("GET", "/-/orgs/org%2Fwith%20space/credits", None, None),
    ]


def test_push_granted_pushes_committed_topup_and_balance_reads_live_state():
    org = _make_org("GatewayPush")
    fake = FakeGateway()
    with patched_gateway(fake):
        managed_credits.grant(
            org,
            10_000_000,
            note="topup sync check",
            idempotency_key=f"grant-{uuid.uuid4().hex[:8]}",
            actor=None,
        )
        state = gateway_push.push_granted(org)
        block = ledger_reads._gateway_block(org)

    account = ManagedCreditAccount.objects.get(organization=org)
    pushes = fake.pushes_for(org)
    assert len(pushes) >= 1
    assert pushes[-1]["granted_total_micros"] == 10_000_000
    assert pushes[-1]["version"] == account.version
    assert state is not None
    assert state["granted_version"] == account.version
    assert account.gateway_acked_version == account.version
    assert block["state"] == "ok"
    assert block["granted_total_micros"] == 10_000_000
    assert block["granted_version"] == account.version


def test_billing_contract_defaults_to_pending_payment_in_model_and_superuser_admin():
    org_model = _make_org("ContractDefaultModel")
    contract = OrganizationBillingContract.objects.create(
        organization=org_model,
        plan_key=ContractPlanKeyChoices.ENTERPRISE,
        plan_display_name="Enterprise Pending",
    )
    assert contract.status == ContractStatusChoices.PENDING_PAYMENT

    org_admin = _make_org("ContractDefaultAdmin")
    superuser = _make_superuser("contract-su")
    req = RequestFactory().post("/admin/usage/organizationbillingcontract/add/")
    req.user = superuser
    contract_admin = OrganizationBillingContractAdmin(
        OrganizationBillingContract, admin.site
    )
    unsaved = OrganizationBillingContract(
        organization=org_admin,
        plan_key=ContractPlanKeyChoices.ENTERPRISE,
        plan_display_name="Enterprise Admin Create",
        status=ContractStatusChoices.ACTIVE,
    )
    contract_admin.save_model(req, unsaved, form=None, change=False)
    unsaved.refresh_from_db()
    assert unsaved.status == ContractStatusChoices.PENDING_PAYMENT

    # Activation requires explicit finance approval action.
    with patch.object(contract_admin, "message_user"):
        contract_admin.action_activate_contracts(
            req, OrganizationBillingContract.objects.filter(pk=unsaved.pk)
        )
    unsaved.refresh_from_db()
    assert unsaved.status == ContractStatusChoices.ACTIVE


@pytest.mark.parametrize("order", ["outbox_first", "direct_first"])
def test_managed_tool_settlement_fully_scoped_both_orders_zero_wallet_debit(
    order, monkeypatch
):
    rds = _redis_client()
    orgs_key = f"test:mc:orgs:{uuid.uuid4().hex[:8]}"
    push_key = f"test:mc:push:{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(ms, "OUTBOX_ORGS", orgs_key)
    monkeypatch.setattr(ms, "NEEDS_PUSH", push_key)
    fake_rate = SimpleNamespace(
        free_on_failure=True,
        markup_bps=0,
        unit="search_query",
        compute_call_costs=lambda _units: {
            "upstream_cost_micros": 5250,
            "billed_cost_micros": 5250,
            "markup_micros": 0,
            "markup_bps": 0,
        },
    )
    monkeypatch.setattr(
        tool_credit_settlement, "resolve_managed_tool_rate", lambda *_a: fake_rate
    )

    org = _make_org(f"ToolFull-{order}")
    managed_credits.grant(
        org,
        10_000_000,
        note="wallet seed",
        idempotency_key=f"seed-{uuid.uuid4().hex[:8]}",
        actor=None,
    )
    grant = ScopedCreditGrant.objects.create(
        organization=org,
        name="MCP Scoped Credits",
        eligible_categories=["gateway_mcp"],
        monthly_amount_usd=Decimal("10.000000"),
        remaining_balance_usd=Decimal("10.000000"),
        active=True,
    )

    event_key = f"tool-full-{order}-{uuid.uuid4().hex[:8]}"
    outbox_record = _tool_outbox_record(org, f"req-{event_key}", event_key)

    try:
        if order == "outbox_first":
            _xadd_tool(rds, org, outbox_record)
            drain_res = ms.drain_managed_settlements(rds)
            assert drain_res["settled"] == 1
            assert drain_res["dead"] == 0

            direct_res = tool_credit_settlement.settle_managed_tool_call(
                org,
                event_id=event_key,
                app_id="exa",
                tool_name="search",
                credential_type="managed",
                succeeded=True,
                reported_upstream_micros=5250,
                reported_billed_micros=5250,
                cost_source="price_card",
                gateway_idempotency_key=event_key,
                request_id=f"req-{event_key}",
                occurred_at=timezone.now(),
            )
            assert direct_res.idempotent_replay is True
            assert direct_res.charged_micros == 0
        else:
            direct_res = tool_credit_settlement.settle_managed_tool_call(
                org,
                event_id=event_key,
                app_id="exa",
                tool_name="search",
                credential_type="managed",
                succeeded=True,
                reported_upstream_micros=5250,
                reported_billed_micros=5250,
                cost_source="price_card",
                gateway_idempotency_key=event_key,
                request_id=f"req-{event_key}",
                occurred_at=timezone.now(),
            )
            assert direct_res.charge_state == "settled_scoped"
            assert direct_res.scoped_applied_micros == 5250
            assert direct_res.wallet_debited_micros == 0

            _xadd_tool(rds, org, outbox_record)
            drain_res = ms.drain_managed_settlements(rds)
            assert drain_res["settled"] == 0
            assert drain_res["redelivered"] == 1
            assert drain_res["dead"] == 0

        grant.refresh_from_db()
        account = ManagedCreditAccount.objects.get(organization=org)
        entries = list(
            ManagedCreditEntry.objects.filter(
                organization=org, kind=ManagedCreditEntry.Kind.SPEND
            )
        )
        assert len(entries) == 1
        assert entries[0].amount_micros == 0
        assert json.loads(entries[0].note)["charge_state"] == "settled_scoped"
        assert account.settled_spend_micros == 0
        assert grant.remaining_balance_usd == Decimal("9.994750")
    finally:
        rds.delete(
            orgs_key, push_key, ms.outbox_key(str(org.pk)), ms.dead_key(str(org.pk))
        )


@pytest.mark.parametrize("order", ["outbox_first", "direct_first"])
def test_managed_tool_settlement_partially_scoped_both_orders_no_double_charge(
    order, monkeypatch
):
    rds = _redis_client()
    orgs_key = f"test:mc:orgs:{uuid.uuid4().hex[:8]}"
    push_key = f"test:mc:push:{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(ms, "OUTBOX_ORGS", orgs_key)
    monkeypatch.setattr(ms, "NEEDS_PUSH", push_key)
    fake_rate = SimpleNamespace(
        free_on_failure=True,
        markup_bps=0,
        unit="search_query",
        compute_call_costs=lambda _units: {
            "upstream_cost_micros": 5250,
            "billed_cost_micros": 5250,
            "markup_micros": 0,
            "markup_bps": 0,
        },
    )
    monkeypatch.setattr(
        tool_credit_settlement, "resolve_managed_tool_rate", lambda *_a: fake_rate
    )

    org = _make_org(f"ToolPartial-{order}")
    managed_credits.grant(
        org,
        10_000_000,
        note="wallet seed",
        idempotency_key=f"seed-{uuid.uuid4().hex[:8]}",
        actor=None,
    )
    grant = ScopedCreditGrant.objects.create(
        organization=org,
        name="Small MCP Grant",
        eligible_categories=["gateway_mcp"],
        monthly_amount_usd=Decimal("0.002000"),
        remaining_balance_usd=Decimal("0.002000"),
        active=True,
    )

    event_key = f"tool-partial-{order}-{uuid.uuid4().hex[:8]}"
    outbox_record = _tool_outbox_record(org, f"req-{event_key}", event_key)

    try:
        if order == "outbox_first":
            _xadd_tool(rds, org, outbox_record)
            drain_res = ms.drain_managed_settlements(rds)
            assert drain_res["settled"] == 1
            assert drain_res["dead"] == 0

            direct_res = tool_credit_settlement.settle_managed_tool_call(
                org,
                event_id=event_key,
                app_id="exa",
                tool_name="search",
                credential_type="managed",
                succeeded=True,
                reported_upstream_micros=5250,
                reported_billed_micros=5250,
                cost_source="price_card",
                gateway_idempotency_key=event_key,
                request_id=f"req-{event_key}",
                occurred_at=timezone.now(),
            )
            assert direct_res.idempotent_replay is True
            assert direct_res.charged_micros == 0
        else:
            direct_res = tool_credit_settlement.settle_managed_tool_call(
                org,
                event_id=event_key,
                app_id="exa",
                tool_name="search",
                credential_type="managed",
                succeeded=True,
                reported_upstream_micros=5250,
                reported_billed_micros=5250,
                cost_source="price_card",
                gateway_idempotency_key=event_key,
                request_id=f"req-{event_key}",
                occurred_at=timezone.now(),
            )
            assert direct_res.charge_state == "settled_mixed"
            assert direct_res.scoped_applied_micros == 2000
            assert direct_res.wallet_debited_micros == 3250

            _xadd_tool(rds, org, outbox_record)
            drain_res = ms.drain_managed_settlements(rds)
            assert drain_res["settled"] == 0
            assert drain_res["redelivered"] == 1
            assert drain_res["dead"] == 0

        grant.refresh_from_db()
        account = ManagedCreditAccount.objects.get(organization=org)
        entries = list(
            ManagedCreditEntry.objects.filter(
                organization=org, kind=ManagedCreditEntry.Kind.SPEND
            )
        )
        assert len(entries) == 1
        assert entries[0].amount_micros == -3250
        assert json.loads(entries[0].note)["charge_state"] == "settled_mixed"
        assert account.settled_spend_micros == 3250
        assert grant.remaining_balance_usd == Decimal("0.000000")
    finally:
        rds.delete(
            orgs_key, push_key, ms.outbox_key(str(org.pk)), ms.dead_key(str(org.pk))
        )
