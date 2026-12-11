"""DB-independent regression tests for Django billing-integrity red-team findings
(P1-1, P1-2, P2-3, P2-5, P3-6) plus r4 MCP Streamable HTTP routes (F1) and
Connectors Personal/Workspace scope PATCH route (F5).

Follows the exact DB-free unit/view testing pattern of
``ee/usage/tests/test_retention_policy.py`` and
``ee/usage/tests/test_billing_and_managed_tool_fixes.py`` so every security
invariant executes locally and in CI with zero external Postgres dependency.
"""

from __future__ import annotations

import json
import uuid
from contextlib import nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db.migrations.loader import MigrationLoader
from django.test import RequestFactory, override_settings
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.views import organization_views
from accounts.views.organization_views import CreateAdditionalOrganizationView
from agentcc.models import AgentccToolCall
from agentcc.services import connector_catalog, mcp_tool_call_ingestion
from agentcc.views.connector_catalog import ConnectorConnectionScopeView
from ee.usage.admin import (
    CustomContractInvoiceAdmin,
    OrganizationBillingContractAdmin,
    OrganizationSubscriptionAdmin,
    ScopedCreditGrantAdmin,
)
from ee.usage.models.custom_billing import (
    ContractPlanKeyChoices,
    ContractStatusChoices,
    CustomContractInvoice,
    OrganizationBillingContract,
    ScopedCreditGrant,
)
from ee.usage.models.managed_credits import ManagedCreditEntry
from ee.usage.models.retention_policy import (
    GatewayLogStorageModeChoices,
    OrganizationRetentionPolicy,
    RetentionDataTypeChoices,
)
from ee.usage.models.usage import OrganizationSubscription
from ee.usage.services import (
    managed_credits,
    tool_credit_settlement,
)
from ee.usage.services import (
    retention_policy as retention_svc,
)
from ee.usage.services import (
    scoped_credits as scoped_credits_svc,
)
from ee.usage.services.entitlements import Entitlements
from ee.usage.services.retention_policy import (
    PLAN_TO_RETENTION_TIER,
    RetentionPolicyError,
    apply_retention_change,
    clamp_org_retention_policies_to_plan,
    get_effective_retention_days,
    resolve_org_plan_config,
)
from ee.usage.views.retention_policy import (
    RetentionPolicyPreviewView,
    RetentionPolicyUpdateView,
    RetentionPolicyView,
)
from model_hub.views.mcp_tool_test import McpToolCallView, McpToolListView
from tfc.constants.levels import Level
from tfc.utils import outbound_destination


def _fake_org(name: str = "TestOrg", org_id: str | None = None):
    oid = org_id or str(uuid.uuid4())
    return SimpleNamespace(pk=oid, id=oid, name=name, display_name=name)


def _fake_user(
    email: str = "user@example.com",
    *,
    org=None,
    is_staff: bool = False,
    is_superuser: bool = False,
    perms: set[str] | None = None,
):
    uid = uuid.uuid4()
    granted = set(perms or ())
    return SimpleNamespace(
        pk=uid,
        id=uid,
        email=email,
        organization=org,
        organization_id=getattr(org, "pk", None),
        is_staff=is_staff,
        is_superuser=is_superuser,
        is_active=True,
        is_authenticated=True,
        has_perm=lambda p, obj=None: is_superuser or p in granted,
        has_module_perms=lambda app: is_superuser or any(x.startswith(f"{app}.") for x in granted),
    )


def _make_admin_request(user):
    rf = RequestFactory()
    req = rf.post("/admin/")
    req.user = user
    req.session = {}
    req._messages = FallbackStorage(req)
    return req


# ── P1-1: Platform-managed MCP tool calls billed & deduped across namespaces ──


class TestManagedMcpBillingP1_1:
    def test_fagi_server_without_byo_credential_marked_managed_and_units_extracted(self):
        org = Organization(id=uuid.uuid4(), name="ManagedMcpOrg", display_name="ManagedMcpOrg")

        # 1. Gateway event on fagi.* with unset billing_mode/credential_type MUST be stamped MANAGED
        row = mcp_tool_call_ingestion._row(
            "evt-1",
            org,
            {
                "event_id": "evt-1",
                "tool_call_id": "tc-1",
                "server_id": "fagi.web_search",
                "tool": "search",
                "outcome": "ok",
                "units": 3,
            },
        )
        assert row is not None
        assert row.billing_mode == AgentccToolCall.BillingMode.MANAGED
        assert row.credential_type == "managed"
        assert mcp_tool_call_ingestion._extract_reported_units(row) == Decimal("3")

        # 2. BYO credential on fagi.* MUST NOT be stamped managed
        byo_row = mcp_tool_call_ingestion._row(
            "evt-2",
            org,
            {
                "event_id": "evt-2",
                "tool_call_id": "tc-2",
                "server_id": "fagi.github",
                "tool": "list_repos",
                "credential_type": "byok",
                "outcome": "ok",
            },
        )
        assert byo_row is not None
        assert byo_row.billing_mode != AgentccToolCall.BillingMode.MANAGED

        # 3. _settle_managed_tool_calls passes units=3 and gateway_idempotency_key=tc-1
        with (
            patch.object(mcp_tool_call_ingestion.transaction, "atomic", return_value=nullcontext()),
            patch(
                "ee.usage.services.tool_credit_settlement.settle_managed_tool_call",
                return_value=SimpleNamespace(
                    charge_state="settled_wallet",
                    cost_source="none",
                    upstream_cost_micros=0,
                    billed_cost_micros=0,
                    markup_micros=0,
                    markup_bps=0,
                ),
            ) as mock_settle,
        ):
            mcp_tool_call_ingestion._settle_managed_tool_calls(org, [row, byo_row])

        mock_settle.assert_called_once()
        kwargs = mock_settle.call_args.kwargs
        assert kwargs["app_id"] == "fagi.web_search"
        assert kwargs["tool_name"] == "search"
        assert kwargs["units"] == Decimal("3")
        assert kwargs["gateway_idempotency_key"] == "tc-1"

    def test_settlement_dedupes_against_go_gateway_canonical_tool_key(self):
        from ee.usage.models.managed_credits import ManagedCreditAccount

        org = Organization(id=uuid.uuid4(), name="DedupeOrg", display_name="DedupeOrg")
        canonical_event_key = tool_credit_settlement._canonical_event_key("tc-gateway-99")
        assert canonical_event_key == "tc-gateway-99"
        gateway_ledger_key = f"tool:{org.pk}:tc-gateway-99"

        entry_id = uuid.uuid4()
        existing_entry = SimpleNamespace(
            idempotency_key=gateway_ledger_key,
            amount_micros=-12_000,
            id=entry_id,
            pk=entry_id,
        )
        fake_filter_qs = MagicMock()
        fake_filter_qs.first.return_value = existing_entry
        fake_entry_mgr = MagicMock()
        fake_entry_mgr.filter.return_value = fake_filter_qs

        fake_acct_mgr = MagicMock()
        fake_acct_mgr.select_for_update.return_value.filter.return_value.first.return_value = (
            SimpleNamespace(debt_micros=0)
        )

        fake_rate = MagicMock()
        fake_rate.markup_bps = 2000
        fake_rate.unit = "call"
        fake_rate.compute_call_costs.return_value = {
            "upstream_cost_micros": 10_000,
            "billed_cost_micros": 12_000,
            "markup_micros": 2_000,
            "markup_bps": 2000,
        }

        with (
            patch.object(tool_credit_settlement.transaction, "atomic", return_value=nullcontext()),
            patch.object(tool_credit_settlement, "resolve_managed_tool_rate", return_value=fake_rate),
            patch.object(ManagedCreditAccount, "objects", fake_acct_mgr),
            patch.object(ManagedCreditEntry, "objects", fake_entry_mgr),
            patch("ee.usage.services.scoped_credits.consume_scoped_credits") as mock_scoped,
            patch.object(managed_credits, "settle_spend") as mock_wallet,
        ):
            res = tool_credit_settlement.settle_managed_tool_call(
                org,
                event_id="evt-1",
                gateway_idempotency_key="tc-gateway-99",
                app_id="fagi.web_search",
                tool_name="search",
                credential_type="managed",
                succeeded=True,
                units=1,
            )

        assert res.idempotent_replay is True
        assert res.charge_state == "settled_wallet"
        mock_scoped.assert_not_called()
        mock_wallet.assert_not_called()


# ── P1-2: Retention route non-shadowing, clamping, PENDING_PAYMENT exclusion ─


class TestRetentionIntegrityP1_2:
    def test_zero_dollar_plans_map_to_developer_tier(self):
        for plan in ("free", "developer"):
            assert PLAN_TO_RETENTION_TIER[plan] == "developer"
        for plan in ("payg", "startup", "team"):
            assert PLAN_TO_RETENTION_TIER[plan] == "team"
        for plan in ("boost", "scale", "business"):
            assert PLAN_TO_RETENTION_TIER[plan] == "business"
        for plan in ("enterprise", "custom"):
            assert PLAN_TO_RETENTION_TIER[plan] == "enterprise"

    def test_resolve_org_plan_config_excludes_pending_payment_and_reads_real_observe_days(self):
        org = _fake_org("RetContractOrg")

        # 1. Only ACTIVE non-expired contracts match (PENDING_PAYMENT is NOT queried!)
        active_contract = SimpleNamespace(
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            contract_end_date=date(2099, 12, 31),
            observe_retention_days=730,
            extra_limits={},
        )
        captured_filter_kwargs = {}

        class _FakeContractQS:
            def __init__(self, row):
                self._row = row

            def filter(self, *args, **kwargs):
                captured_filter_kwargs.update(kwargs)
                return self

            def only(self, *fields):
                assert "custom_limits" not in fields
                assert "observe_retention_days" in fields
                return self

            def first(self):
                return self._row

        fake_mgr = MagicMock()
        fake_mgr.filter.side_effect = lambda **kw: (
            captured_filter_kwargs.update(kw) or _FakeContractQS(active_contract)
        )
        with patch.object(OrganizationBillingContract, "objects", fake_mgr):
            cfg = resolve_org_plan_config(org)

        assert captured_filter_kwargs.get("status") == ContractStatusChoices.ACTIVE
        assert "status__in" not in captured_filter_kwargs
        assert cfg.plan_key == "enterprise"
        assert cfg.included_days == 730

    def test_developer_rejects_paid_gateway_log_storage_and_downgrade_clamps_effective_days(self):
        org = _fake_org("RetClampOrg")
        current_plan = {"key": "team"}
        saved_rows = {}

        class _FakeRow:
            def __init__(self, **kw):
                self.organization = kw["organization"]
                self.organization_id = kw["organization"].pk
                self.data_type = kw["data_type"]
                self.retention_days = kw["retention_days"]
                self.gateway_log_storage_mode = kw.get(
                    "gateway_log_storage_mode", GatewayLogStorageModeChoices.OFF
                )
                self.pending_days = kw.get("pending_days")
                self.pending_effective_at = kw.get("pending_effective_at")
                self.custom_enterprise_override = kw.get("custom_enterprise_override", False)
                self.deleted = False

            def save(self):
                saved_rows[self.data_type] = self

        class _FakeQS:
            def __init__(self, items):
                self._items = items

            def filter(self, **kw):
                out = list(self._items)
                if "data_type" in kw:
                    out = [r for r in out if r.data_type == kw["data_type"]]
                return _FakeQS(out)

            def only(self, *_f):
                return self

            def first(self):
                return self._items[0] if self._items else None

            def __iter__(self):
                return iter(self._items)

        class _FakeMgr:
            def select_for_update(self):
                return self

            def filter(self, **kw):
                return _FakeQS(list(saved_rows.values())).filter(**kw)

            def create(self, **kw):
                r = _FakeRow(**kw)
                saved_rows[r.data_type] = r
                return r

        with (
            patch.object(OrganizationRetentionPolicy, "objects", _FakeMgr()),
            patch.object(
                retention_svc,
                "resolve_org_plan_config",
                side_effect=lambda _o: retention_svc.PLAN_RETENTION_CONFIGS[current_plan["key"]],
            ),
            patch.object(retention_svc, "_get_org_hard_spend_cap_usd", return_value=None),
            patch.object(retention_svc.transaction, "atomic", return_value=nullcontext()),
            patch.object(Entitlements, "invalidate_cache"),
        ):
            # 60d is not offered on Team (only 30d and 90d, matching billing.yaml)
            with pytest.raises(RetentionPolicyError):
                apply_retention_change(org, {"gateway_logs": 60}, stored_gb_map={})

            # Upgrade traces & gateway_logs to 90d & observe_100 on Team
            apply_retention_change(
                org,
                {"traces": 90, "gateway_logs": 90, "gateway_log_storage_mode": "observe_100"},
                stored_gb_map={},
            )
            assert get_effective_retention_days(str(org.pk), "traces") == 90

            # Downgrade org to developer -> get_effective_retention_days immediately clamps to 14d!
            current_plan["key"] = "developer"
            assert get_effective_retention_days(str(org.pk), "traces") == 14
            assert get_effective_retention_days(str(org.pk), "gateway_logs") == 14

            # clamp_org_retention_policies_to_plan persists the 14d clamp & turns log storage OFF
            changed = clamp_org_retention_policies_to_plan(org, target_plan="developer")
            assert changed == 2
            assert saved_rows[RetentionDataTypeChoices.TRACES].retention_days == 14
            assert (
                saved_rows[RetentionDataTypeChoices.GATEWAY_LOGS].gateway_log_storage_mode
                == GatewayLogStorageModeChoices.OFF
            )

            # On developer plan, enabling paid log storage raises upgrade_required (403)
            with pytest.raises(RetentionPolicyError) as exc:
                apply_retention_change(
                    org, {"gateway_log_storage_mode": "observe_100"}, stored_gb_map={}
                )
            assert exc.value.code == "upgrade_required"
            assert exc.value.status_code == 403

    def test_cloud_deployment_blocks_unbilled_fa_patch_delegates_v2_and_bypasses_local_rows(self):
        org = _fake_org("CloudRetOrg")
        admin_user = _fake_user("owner@cloudret.test", org=org)
        membership = SimpleNamespace(
            user=admin_user, organization=org, level=Level.OWNER, level_or_legacy=Level.OWNER
        )
        arf = APIRequestFactory()

        # 1. PATCH /usage/retention-policy/ on Cloud is refused with 403
        req_patch = arf.patch(
            "/usage/retention-policy/", {"data_type": "traces", "days": 90}, format="json"
        )
        force_authenticate(req_patch, user=admin_user)
        with (
            patch("ee.usage.views.retention_policy.apps.is_installed", return_value=True),
            patch("ee.usage.views.retention_policy.get_org_membership", return_value=membership),
        ):
            resp_patch = RetentionPolicyView.as_view()(req_patch)
        assert resp_patch.status_code == 403
        assert resp_patch.data["code"] == "cloud_billed_retention_required"

        # 2. RetentionPolicyUpdateView / PreviewView delegate to ee.cloud views on Cloud
        fake_cloud_resp = MagicMock(status_code=200)
        fake_cloud_view = MagicMock()
        fake_cloud_view.as_view.return_value = MagicMock(return_value=fake_cloud_resp)
        fake_bvv = SimpleNamespace(
            RetentionUpdateV2View=fake_cloud_view,
            RetentionPreviewV2View=fake_cloud_view,
            RetentionV2View=fake_cloud_view,
        )
        req_upd = arf.post("/usage/v2/retention/update/", {"data_type": "traces", "days": 90}, format="json")
        with (
            patch("ee.usage.views.retention_policy.apps.is_installed", return_value=True),
            patch.dict("sys.modules", {"ee.cloud.billing.billing_v2_views": fake_bvv}),
        ):
            # Also attach billing_v2_views onto ee.cloud.billing if present
            import sys
            import types

            ee_cloud = sys.modules.setdefault("ee.cloud", types.ModuleType("ee.cloud"))
            ee_cloud_billing = sys.modules.setdefault(
                "ee.cloud.billing", types.ModuleType("ee.cloud.billing")
            )
            ee_cloud_billing.billing_v2_views = fake_bvv
            ee_cloud.billing = ee_cloud_billing
            resp_upd = RetentionPolicyUpdateView.as_view()(req_upd)
            resp_prev = RetentionPolicyPreviewView.as_view()(req_upd)
        assert resp_upd is fake_cloud_resp
        assert resp_prev is fake_cloud_resp

        # 3. On Cloud, Entitlements.get_retention_days ignores unbilled local OrganizationRetentionPolicy rows
        with (
            patch("django.apps.apps.is_installed", return_value=True),
            patch(
                "ee.usage.services.retention_policy.get_effective_retention_days",
                return_value=365,
            ) as mock_local,
            patch.object(Entitlements, "get_limit", return_value=14),
        ):
            assert Entitlements.get_retention_days(str(org.pk), "traces") == 14
            mock_local.assert_not_called()


# ── P2-3: Multi-org farming caps, rate limit & global credit dedupe ──────────


class TestCreditFarmingDefensesP2_3:
    def test_global_idempotency_key_blocks_cross_org_duplicate_grant(self):
        org_a = _fake_org("FarmOrgA")
        org_b = _fake_org("FarmOrgB")
        global_key = f"grant:global:card_verified:fp:{uuid.uuid4().hex[:16]}"
        entries_by_key = {}

        def _fake_existing(key, org, kind):
            row = entries_by_key.get(key)
            if row is None:
                return None
            return managed_credits._verified(row, org, kind)

        def _fake_write(org, kind, amount, key, **kw):
            row = SimpleNamespace(
                pk=uuid.uuid4(),
                organization_id=org.pk,
                kind=kind,
                amount_micros=amount,
                idempotency_key=key,
            )
            entries_by_key[key] = row
            return row, True

        with (
            patch.object(managed_credits.transaction, "atomic", return_value=nullcontext()),
            patch.object(managed_credits, "_locked_account", return_value=SimpleNamespace(debt_micros=0)),
            patch.object(managed_credits, "_existing", side_effect=_fake_existing),
            patch.object(managed_credits, "freeze_reason_for", return_value=""),
            patch.object(managed_credits, "_write", side_effect=_fake_write),
        ):
            entry_a, created_a = managed_credits.grant(
                org_a,
                10_000_000,
                idempotency_key="pricing:one_time_credit:card_verified",
                global_idempotency_key=global_key,
                actor=None,
                note="Card verified",
                category="card_verify",
            )
            assert created_a is True
            assert entry_a.idempotency_key == global_key

            # Same-org replay is idempotent (created=False)
            replay_a, created_replay = managed_credits.grant(
                org_a,
                10_000_000,
                idempotency_key="pricing:one_time_credit:card_verified",
                global_idempotency_key=global_key,
                actor=None,
                note="Card verified",
                category="card_verify",
            )
            assert created_replay is False
            assert replay_a.pk == entry_a.pk

            # Second org claiming the SAME global key MUST raise IdempotencyConflict
            with pytest.raises(managed_credits.IdempotencyConflict):
                managed_credits.grant(
                    org_b,
                    10_000_000,
                    idempotency_key="pricing:one_time_credit:card_verified",
                    global_idempotency_key=global_key,
                    actor=None,
                    note="Card verified",
                    category="card_verify",
                )

    @override_settings(MAX_ORGANIZATIONS_PER_USER=2, ORG_CREATE_RATE_LIMIT_PER_HOUR=10)
    def test_additional_org_creation_enforces_cap_and_stamps_skip_signup_credit(self):
        primary_org = _fake_org("PrimaryOrg")
        user = _fake_user("farmer@example.com", org=primary_org)
        cache.delete(f"org_create_rate:{user.pk}")
        arf = APIRequestFactory()

        # Case 1: User already owns 2 orgs -> 403 cap exceeded
        req_cap = arf.post("/accounts/organizations/new/", {"name": "Third Org"}, format="json")
        force_authenticate(req_cap, user=user)
        fake_mem_mgr = MagicMock()
        fake_mem_mgr.filter.return_value.count.return_value = 2
        with (
            patch.object(organization_views, "lifecycle_lock", return_value=nullcontext()),
            patch.object(organization_views, "_exists"),
            patch.object(OrganizationMembership, "no_workspace_objects", fake_mem_mgr),
        ):
            resp_cap = CreateAdditionalOrganizationView.as_view()(req_cap)
        assert resp_cap.status_code == 403

        # Case 2: Under cap -> stamps _skip_signup_credit=True before save()
        saved_orgs = []

        def _capture_save(self_org, *a, **kw):
            saved_orgs.append(self_org)

        req_ok = arf.post("/accounts/organizations/new/", {"name": "Second Org"}, format="json")
        force_authenticate(req_ok, user=user)
        fake_mem_mgr.filter.return_value.count.return_value = 1
        fake_ws = SimpleNamespace(
            id=uuid.uuid4(), name="Default", display_name="Default", is_default=True
        )
        provision_sub = MagicMock()
        with (
            patch.object(organization_views, "lifecycle_lock", return_value=nullcontext()),
            patch.object(organization_views, "_exists"),
            patch.object(OrganizationMembership, "no_workspace_objects", fake_mem_mgr),
            patch.object(Organization, "save", _capture_save),
            patch.object(organization_views, "issue_membership", return_value=MagicMock()),
            patch.object(organization_views, "provision_default_workspace", return_value=fake_ws),
            patch.object(organization_views, "_provision_default_subscription", provision_sub),
        ):
            resp_ok = CreateAdditionalOrganizationView.as_view()(req_ok)
        assert resp_ok.status_code == 201
        assert len(saved_orgs) == 1
        assert getattr(saved_orgs[0], "_skip_signup_credit", False) is True
        assert getattr(saved_orgs[0], "_created_by_user_id", None) == str(user.pk)
        provision_sub.assert_called_once_with(saved_orgs[0])

    def test_additional_org_subscription_provisioned_with_zero_wallet_and_findable_for_upgrade(self):
        """Additional orgs receive a valid default OrganizationSubscription
        (deleted=False) with wallet_balance=0 so upgrade/add-card flows never
        fail with 400 'No subscription found' while preserving anti-farming.
        """
        from ee.usage.utils import usage_entries

        extra_org = _fake_org("Extra Org")
        extra_org._skip_signup_credit = True

        fake_tier = SimpleNamespace(name="Free", wallet_refill_amount=5)
        captured_defaults = {}
        created_sub = SimpleNamespace(
            organization=extra_org,
            subscription_tier=fake_tier,
            plan="free",
            deleted=False,
            wallet_balance=0,
        )

        def _fake_update_or_create(*, organization, defaults):
            captured_defaults["organization"] = organization
            captured_defaults["defaults"] = dict(defaults)
            return created_sub, True

        fake_sub_objects = MagicMock()
        fake_sub_objects.filter.return_value.first.return_value = None
        fake_sub_all_objects = MagicMock()
        fake_sub_all_objects.update_or_create.side_effect = _fake_update_or_create
        fake_tier_objects = MagicMock()
        fake_tier_objects.get_or_create.return_value = (fake_tier, False)

        with (
            patch.object(usage_entries.OrganizationSubscription, "objects", fake_sub_objects),
            patch.object(usage_entries.OrganizationSubscription, "all_objects", fake_sub_all_objects),
            patch.object(usage_entries.SubscriptionTier, "objects", fake_tier_objects),
        ):
            sub = usage_entries.create_organization_subscription_if_not_exists(extra_org)

        assert sub is created_sub
        assert captured_defaults["organization"] is extra_org
        assert captured_defaults["defaults"]["subscription_tier"] is fake_tier
        assert captured_defaults["defaults"]["wallet_balance"] == 0
        assert captured_defaults["defaults"]["deleted"] is False

        # Primary org (without _skip_signup_credit) still receives the tier's refill amount.
        primary_org = _fake_org("Primary Org")
        captured_defaults.clear()
        with (
            patch.object(usage_entries.OrganizationSubscription, "objects", fake_sub_objects),
            patch.object(usage_entries.OrganizationSubscription, "all_objects", fake_sub_all_objects),
            patch.object(usage_entries.SubscriptionTier, "objects", fake_tier_objects),
        ):
            usage_entries.create_organization_subscription_if_not_exists(primary_org)
        assert captured_defaults["defaults"]["wallet_balance"] == 5

    @override_settings(MAX_ORGANIZATIONS_PER_USER=10, ORG_CREATE_RATE_LIMIT_PER_HOUR=1)
    def test_additional_org_creation_enforces_rate_limit_429(self):
        user = _fake_user("burst@example.com")
        cache.set(f"org_create_rate:{user.pk}", 1, timeout=300)
        arf = APIRequestFactory()

        req = arf.post("/accounts/organizations/new/", {"name": "Burst Org"}, format="json")
        force_authenticate(req, user=user)
        resp = CreateAdditionalOrganizationView.as_view()(req)
        assert resp.status_code == 429


# ── P2-5: Django Admin money action permission gates ─────────────────────────


class TestAdminFinanceActionPermissionsP2_5:
    def test_view_only_staff_cannot_see_or_run_any_money_action_while_superuser_can(self):
        view_only_staff = _fake_user(
            "support-view@futureagi.com",
            is_staff=True,
            is_superuser=False,
            perms={
                "usage.view_organizationsubscription",
                "usage.view_organizationbillingcontract",
                "usage.view_scopedcreditgrant",
                "usage.view_customcontractinvoice",
            },
        )
        # Also test staff WITH change permission on model, STILL lacking usage.approve_payment!
        change_without_finance_staff = _fake_user(
            "support-edit@futureagi.com",
            is_staff=True,
            is_superuser=False,
            perms={
                "usage.view_customcontractinvoice",
                "usage.change_customcontractinvoice",
                "usage.change_organizationsubscription",
                "usage.change_organizationbillingcontract",
                "usage.change_scopedcreditgrant",
            },
        )
        superuser = _fake_user("founder@futureagi.com", is_staff=True, is_superuser=True)

        admin_actions = [
            (
                OrganizationSubscriptionAdmin(OrganizationSubscription, admin.site),
                ("action_grant_startup_plan",),
            ),
            (
                OrganizationBillingContractAdmin(OrganizationBillingContract, admin.site),
                (
                    "action_apply_startup_preset",
                    "action_refill_scoped_credits",
                    "action_pause_contracts",
                    "action_activate_contracts",
                ),
            ),
            (
                ScopedCreditGrantAdmin(ScopedCreditGrant, admin.site),
                ("action_refill_monthly_credits",),
            ),
            (
                CustomContractInvoiceAdmin(CustomContractInvoice, admin.site),
                ("action_mark_paid_and_activate",),
            ),
        ]

        empty_qs = MagicMock()
        for denied_user in (view_only_staff, change_without_finance_staff):
            req = _make_admin_request(denied_user)
            for model_admin, action_names in admin_actions:
                exposed = model_admin.get_actions(req)
                for action_name in action_names:
                    assert action_name not in exposed, f"{action_name} leaked to {denied_user.email}"
                    with pytest.raises(PermissionDenied):
                        getattr(model_admin, action_name)(req, empty_qs)

        # Superuser sees all actions
        req_su = _make_admin_request(superuser)
        for model_admin, action_names in admin_actions:
            exposed = model_admin.get_actions(req_su)
            for action_name in action_names:
                assert action_name in exposed


# ── P3-6: Custom contract defaults, zero migration conflict & expiry ─────────


class TestCustomContractDefaultsAndExpiryP3_6:
    def test_zero_migration_conflicts_and_custom_contract_defaults_locked(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        assert loader.detect_conflicts() == {}

        contract = OrganizationBillingContract(
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise Negotiated",
            status=ContractStatusChoices.ACTIVE,
        )
        assert contract.allow_plan_change is False
        assert contract.allow_self_serve_addons is False

    def test_expired_contract_reports_inactive_and_drops_custom_limits(self):
        org = _fake_org("ExpiredContractOrg")
        contract = OrganizationBillingContract(
            plan_key=ContractPlanKeyChoices.ENTERPRISE,
            plan_display_name="Enterprise 2026",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=date(2026, 1, 1),
            contract_end_date=date(2026, 6, 30),
            sandbox_concurrency_limit=200,
        )
        fake_invoices = MagicMock()
        fake_invoices.all.return_value.order_by.return_value = []

        fake_contract_mgr = MagicMock()
        fake_contract_mgr.filter.return_value.prefetch_related.return_value.first.return_value = contract
        fake_grant_mgr = MagicMock()
        fake_grant_mgr.filter.return_value.order_by.return_value = []

        with (
            patch.object(OrganizationBillingContract, "objects", fake_contract_mgr),
            patch.object(ScopedCreditGrant, "objects", fake_grant_mgr),
            patch.object(OrganizationBillingContract, "invoices", fake_invoices, create=True),
        ):
            active_summary = scoped_credits_svc.get_org_custom_billing_summary(
                org, now=datetime(2026, 6, 15, tzinfo=UTC)
            )
            expired_summary = scoped_credits_svc.get_org_custom_billing_summary(
                org, now=datetime(2026, 7, 1, tzinfo=UTC)
            )

        assert active_summary["custom_contract"]["active"] is True
        assert active_summary["custom_contract"]["expired"] is False
        assert active_summary["custom_contract"]["custom_limits"]["sandbox_concurrency_limit"] == 200
        assert active_summary["custom_contract"]["allow_plan_change"] is False

        assert expired_summary["custom_contract"]["active"] is False
        assert expired_summary["custom_contract"]["expired"] is True
        assert expired_summary["custom_contract"]["custom_limits"] == {}


# ── F1: r4/mcp/list-tools/ & r4/mcp/call/ (Streamable HTTP + SSRF-checked) ───


class TestR4McpStreamableHttpRoutesF1:
    def test_routes_resolve(self):
        assert resolve("/model-hub/r4/mcp/list-tools/").func.view_class is McpToolListView
        assert resolve("/model-hub/r4/mcp/call/").func.view_class is McpToolCallView

    def test_stdio_rejected_imds_blocked_and_streamable_http_succeeds(self):
        org = _fake_org("McpR4Org")
        ws = SimpleNamespace(id=uuid.uuid4(), pk=uuid.uuid4(), organization=org, is_active=True)
        user = _fake_user("dev@mcpr4.test", org=org)
        arf = APIRequestFactory()

        # 1. stdio transport MUST be rejected (400)
        req_stdio = arf.post(
            "/model-hub/r4/mcp/list-tools/",
            {"transport": "stdio", "command": "/bin/sh -c id"},
            format="json",
        )
        force_authenticate(req_stdio, user=user)
        req_stdio.organization = org
        req_stdio.workspace = ws
        resp_stdio = McpToolListView.as_view()(req_stdio)
        assert resp_stdio.status_code == 400
        assert "Streamable HTTP" in str(resp_stdio.data)

        # 2. Private / IMDS URL blocked via outbound_destination SSRF guard
        req_ssrf = arf.post(
            "/model-hub/r4/mcp/list-tools/",
            {"transport": "http", "url": "http://169.254.169.254/latest/meta-data/"},
            format="json",
        )
        force_authenticate(req_ssrf, user=user)
        req_ssrf.organization = org
        req_ssrf.workspace = ws
        with (
            patch("model_hub.views.mcp_tool_test._make_workspace_secret_resolver", return_value=lambda _n: ""),
            patch.object(
                outbound_destination,
                "request",
                side_effect=outbound_destination.DestinationError("address_class"),
            ),
        ):
            resp_ssrf = McpToolListView.as_view()(req_ssrf)
        assert resp_ssrf.status_code == 400
        assert "Private and local hosts" in str(resp_ssrf.data)

        # 3. Public Streamable HTTP tools/list succeeds
        list_payload = {
            "jsonrpc": "2.0",
            "id": "list-tools-1",
            "result": {
                "tools": [
                    {
                        "name": "lookup_order",
                        "description": "Look up an order",
                        "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}}},
                    }
                ]
            },
        }
        fake_list_resp = SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps(list_payload),
            json=lambda: list_payload,
        )
        req_list = arf.post(
            "/model-hub/r4/mcp/list-tools/",
            {"transport": "http", "url": "https://mcp.example.com/mcp", "name": "Orders"},
            format="json",
        )
        force_authenticate(req_list, user=user)
        req_list.organization = org
        req_list.workspace = ws
        with (
            patch("model_hub.views.mcp_tool_test._make_workspace_secret_resolver", return_value=lambda _n: ""),
            patch.object(outbound_destination, "request", return_value=fake_list_resp),
        ):
            resp_list = McpToolListView.as_view()(req_list)
        assert resp_list.status_code == 200
        assert resp_list.data["result"]["tools"][0]["name"] == "lookup_order"

        # 4. Public Streamable HTTP tools/call succeeds & redacts workspace secret
        call_payload = {
            "jsonrpc": "2.0",
            "id": "test-1",
            "result": {"content": [{"type": "text", "text": "Order #42 shipped (tok=super-secret-xyz)"}]},
        }
        fake_call_resp = SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "application/json"},
            text=json.dumps(call_payload),
            json=lambda: call_payload,
        )
        req_call = arf.post(
            "/model-hub/r4/mcp/call/",
            {
                "server": {
                    "transport": "http",
                    "url": "https://mcp.example.com/mcp",
                    "env_secret": "MCP_TOKEN",
                },
                "tool": "lookup_order",
                "arguments": {"order_id": {"kind": "constant", "value": "42"}},
            },
            format="json",
        )
        force_authenticate(req_call, user=user)
        req_call.organization = org
        req_call.workspace = ws
        with (
            patch(
                "model_hub.views.mcp_tool_test._make_workspace_secret_resolver",
                return_value=lambda _n: "super-secret-xyz",
            ),
            patch.object(outbound_destination, "request", return_value=fake_call_resp),
        ):
            resp_call = McpToolCallView.as_view()(req_call)
        assert resp_call.status_code == 200
        assert "Order #42 shipped" in resp_call.data["result"]["output"]
        assert "super-secret-xyz" not in str(resp_call.data)


# ── F5: PATCH /agentcc/connectors/apps/<app_id>/connection/ ──────────────────


class TestConnectorConnectionScopeRouteF5:
    def test_route_resolves_enforces_admin_rbac_and_persists_scope(self):
        assert (
            resolve("/agentcc/connectors/apps/slack/connection/").func.view_class
            is ConnectorConnectionScopeView
        )

        org = _fake_org("ConnScopeOrg")
        admin_user = _fake_user("admin@connscope.test", org=org)
        member_user = _fake_user("member@connscope.test", org=org)

        bundle = connector_catalog.load_bundle()
        app_id = next(iter(bundle.apps))
        entry = bundle.apps[app_id]
        provider_id = next(iter(entry.plans)) if entry.plans else "default"

        fake_config = SimpleNamespace(
            organization=org,
            version=1,
            mcp={
                "servers": {
                    f"conn-{app_id}": {
                        "url": "https://mcp.example.com/mcp",
                        "transport": "streamable_http",
                        "enabled": True,
                        "catalog_ref": f"{app_id}/{provider_id}@1",
                        "credential": {"mode": "shared", "kind": "oauth"},
                    }
                }
            },
        )
        arf = APIRequestFactory()

        # 1. Non-admin member MUST be refused with 403
        req_member = arf.patch(
            f"/agentcc/connectors/apps/{app_id}/connection/",
            {"connection_scope": "personal"},
            format="json",
        )
        force_authenticate(req_member, user=member_user)
        req_member.organization = org
        with patch("agentcc.permissions.may_change_gateway", return_value=False):
            resp_member = ConnectorConnectionScopeView.as_view()(req_member, app_id=app_id)
        assert resp_member.status_code == 403

        # 2. Admin flips workspace -> personal (per_user) & strips credential.kind
        req_admin = arf.patch(
            f"/agentcc/connectors/apps/{app_id}/connection/",
            {"connection_scope": "personal"},
            format="json",
        )
        force_authenticate(req_admin, user=admin_user)
        req_admin.organization = org

        def _fake_write(_org, updater, **_kw):
            updater(fake_config)
            fake_config.version += 1
            return fake_config, []

        with (
            patch("agentcc.permissions.may_change_gateway", return_value=True),
            patch("agentcc.mcp_release_gates.require_catalog_connect"),
            patch("agentcc.services.connector_catalog.mcp_features.app_visible", return_value=True),
            patch("agentcc.services.connector_catalog._active_mcp", return_value=fake_config.mcp),
            patch("agentcc.services.connector_catalog.write_config_version_with", side_effect=_fake_write),
        ):
            resp_admin = ConnectorConnectionScopeView.as_view()(req_admin, app_id=app_id)

        assert resp_admin.status_code == 200
        result = resp_admin.data["result"]
        assert result["connection_scope"] == "personal"
        assert result["credential_mode"] == "per_user"
        assert result["version"] == 2
        cred = fake_config.mcp["servers"][f"conn-{app_id}"]["credential"]
        assert cred["mode"] == "per_user"
        assert "kind" not in cred

        # 3. Unknown fields rejected (400)
        req_bad = arf.patch(
            f"/agentcc/connectors/apps/{app_id}/connection/",
            {"connection_scope": "workspace", "organization_id": "other-org"},
            format="json",
        )
        force_authenticate(req_bad, user=admin_user)
        req_bad.organization = org
        with patch("agentcc.permissions.may_change_gateway", return_value=True):
            resp_bad = ConnectorConnectionScopeView.as_view()(req_bad, app_id=app_id)
        assert resp_bad.status_code == 400
