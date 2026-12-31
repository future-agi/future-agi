"""Comprehensive tests for Variable Retention Policy & Extension API, Service,
Incremental Pricing, Tier-Included Floors, 7-Day Shortening Grace, RBAC & Tenant Isolation.
"""

from __future__ import annotations

import json
import sys
import types
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db.migrations.loader import MigrationLoader
from django.urls import resolve, reverse
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.views import APIView

from ee.usage.models.retention_policy import (
    GatewayLogStorageModeChoices,
    OrganizationRetentionPolicy,
    RetentionDataTypeChoices,
    normalize_gateway_log_storage_mode,
    normalize_retention_data_type,
)
from ee.usage.services import retention_policy as svc
from ee.usage.services.entitlements import Entitlements
from ee.usage.services.retention_policy import (
    PLAN_RETENTION_CONFIGS,
    RetentionPolicyError,
    apply_retention_change,
    compute_incremental_retention_cost,
    get_effective_retention_days,
    get_org_retention_summary,
    preview_retention_change,
)
from ee.usage.views.retention_policy import (
    RetentionPolicyPreviewView,
    RetentionPolicyUpdateView,
    RetentionPolicyView,
)
from tfc.constants.levels import Level


class _FakePolicyRow:
    """In-memory stand-in for persisted OrganizationRetentionPolicy rows."""

    def __init__(
        self,
        *,
        organization,
        data_type: str,
        retention_days: int,
        gateway_log_storage_mode: str = GatewayLogStorageModeChoices.OFF,
        pending_days: int | None = None,
        pending_effective_at: datetime | None = None,
        custom_enterprise_override: bool = False,
        set_by=None,
        deleted: bool = False,
        days_saved_at: datetime | None = None,
    ):
        self.organization = organization
        self.organization_id = organization.pk
        self.data_type = data_type
        self.retention_days = retention_days
        self.gateway_log_storage_mode = gateway_log_storage_mode
        self.pending_days = pending_days
        self.pending_effective_at = pending_effective_at
        self.custom_enterprise_override = custom_enterprise_override
        self.set_by = set_by
        self.deleted = deleted
        self.days_saved_at = days_saved_at

    def save(self):
        return self


class _FakePolicyQuerySet:
    def __init__(self, rows: list[_FakePolicyRow]):
        self._rows = rows

    def filter(self, **kwargs):
        out = list(self._rows)
        for key, val in kwargs.items():
            if key == "organization":
                out = [r for r in out if str(r.organization_id) == str(val.pk)]
            elif key == "organization_id":
                out = [r for r in out if str(r.organization_id) == str(val)]
            elif key == "data_type":
                out = [r for r in out if r.data_type == val]
            elif key == "deleted":
                out = [r for r in out if r.deleted == val]
        return _FakePolicyQuerySet(out)

    def only(self, *_fields):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class _FakePolicyManager:
    def __init__(self):
        self.rows: list[_FakePolicyRow] = []

    def select_for_update(self):
        return self

    def filter(self, **kwargs):
        return _FakePolicyQuerySet(self.rows).filter(**kwargs)

    def create(self, **kwargs):
        row = _FakePolicyRow(**kwargs)
        self.rows.append(row)
        return row


def _make_org(org_id: str, name: str, plan_key: str = "team"):
    return SimpleNamespace(pk=org_id, id=org_id, name=name, _plan_key=plan_key)


def _make_user(user_id: str, email: str, org, level: int = Level.ADMIN):
    user = SimpleNamespace(
        pk=user_id,
        id=user_id,
        email=email,
        is_authenticated=True,
        organization=org,
    )
    membership = SimpleNamespace(
        user=user,
        organization=org,
        level=level,
        level_or_legacy=level,
    )
    return user, membership


@pytest.fixture
def retention_env():
    """Patch ORM persistence, plan resolution, Redis cache, and atomic txn cleanly."""
    manager = _FakePolicyManager()
    memberships: dict[str, SimpleNamespace] = {}
    hard_caps: dict[str, Decimal | None] = {}
    invalidated_orgs: list[str] = []

    def _resolve_plan(org):
        return PLAN_RETENTION_CONFIGS[getattr(org, "_plan_key", "team")]

    def _get_membership(user):
        return memberships.get(str(getattr(user, "pk", "")))

    def _get_cap(org):
        return hard_caps.get(str(org.pk))

    def _invalidate(org_id, feature=None):
        invalidated_orgs.append(str(org_id))

    with (
        patch.object(OrganizationRetentionPolicy, "objects", manager),
        patch.object(svc, "resolve_org_plan_config", side_effect=_resolve_plan),
        patch.object(svc, "_get_org_hard_spend_cap_usd", side_effect=_get_cap),
        patch.object(svc.transaction, "atomic", return_value=nullcontext()),
        patch(
            "ee.usage.views.retention_policy.get_org_membership",
            side_effect=_get_membership,
        ),
        patch.object(svc, "_retention_deletion_worker_available", return_value=True),
        patch.object(Entitlements, "invalidate_cache", side_effect=_invalidate),
    ):
        yield SimpleNamespace(
            manager=manager,
            memberships=memberships,
            hard_caps=hard_caps,
            invalidated_orgs=invalidated_orgs,
        )


class TestMigrationAndUrlWiring:
    def test_zero_migration_leaf_conflicts(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        assert loader.detect_conflicts() == {}

    def test_url_routes_mounted_and_resolved(self):
        assert reverse("retention-policy") == "/usage/retention-policy/"
        assert reverse("v2-retention") == "/usage/v2/retention/"
        assert reverse("v2-retention-preview") == "/usage/v2/retention/preview/"
        assert reverse("v2-retention-update") == "/usage/v2/retention/update/"
        assert (
            resolve("/usage/retention-policy/").func.view_class is RetentionPolicyView
        )
        assert resolve("/usage/v2/retention/").func.view_class is RetentionPolicyView
        assert (
            resolve("/usage/v2/retention/preview/").func.view_class
            is RetentionPolicyPreviewView
        )
        assert (
            resolve("/usage/v2/retention/update/").func.view_class
            is RetentionPolicyUpdateView
        )

    def test_model_clean_rejects_invalid_pending_shortening(self):
        row = OrganizationRetentionPolicy(
            data_type=RetentionDataTypeChoices.TRACES,
            retention_days=90,
            pending_days=180,
            pending_effective_at=datetime(2026, 12, 17, tzinfo=UTC),
        )
        with pytest.raises(ValidationError):
            row.clean()

    def test_alias_normalizers(self):
        assert (
            normalize_retention_data_type("sim_recordings") == "simulation_recordings"
        )
        assert normalize_retention_data_type("TRACES") == "traces"
        assert normalize_gateway_log_storage_mode("raw") == "raw_050"
        assert normalize_gateway_log_storage_mode("indexed") == "observe_100"
        assert normalize_gateway_log_storage_mode("zdr") == "off"

    def test_fresh_org_defaults_gateway_log_storage_mode_to_off_and_honors_zdr_off(
        self, retention_env
    ):
        field = OrganizationRetentionPolicy._meta.get_field("gateway_log_storage_mode")
        assert field.default == GatewayLogStorageModeChoices.RAW_050

        org = _make_org("org-fresh-gw-logs", "Fresh Org", plan_key="team")
        admin_user, _ = _make_user(
            "u-fresh-admin", "fresh-admin@example.com", org, level=Level.ADMIN
        )

        # A Cloud org with no gateway_logs row stores nothing until it turns
        # storage on (stored logs are billed per GB).
        summary = get_org_retention_summary(org, stored_gb_map={})
        assert summary["gateway_log_storage_mode"] == GatewayLogStorageModeChoices.OFF

        # Explicit ZDR opt-out still turns storage OFF
        updated_off = apply_retention_change(
            org,
            {"gateway_log_storage_mode": "off"},
            actor=admin_user,
            stored_gb_map={},
        )
        assert (
            updated_off["gateway_log_storage_mode"] == GatewayLogStorageModeChoices.OFF
        )


class TestIncrementalPricingCalculation:
    def test_included_window_costs_zero(self):
        result = compute_incremental_retention_cost(
            target_days=30,
            included_days=30,
            stored_gb_30d=Decimal("120.00"),
            rate_usd_per_gb_month=Decimal("0.20"),
        )
        assert result["extra_days"] == 0
        assert result["extra_gb_month"] == Decimal("0.00")
        assert result["monthly_usd"] == Decimal("0.00")
        assert result["per_day_usd"] == Decimal("0.0000")

    def test_team_extension_30_to_90_days_transparent_pricing(self):
        # 60 GB over 30 days -> 2 GB/day avg. +60 extra days -> 120 GB-mo * $0.20 = $24.00/mo
        result = compute_incremental_retention_cost(
            target_days=90,
            included_days=30,
            stored_gb_30d=Decimal("60.00"),
            rate_usd_per_gb_month=Decimal("0.20"),
        )
        assert result["extra_days"] == 60
        assert result["extra_gb_month"] == Decimal("120.00")
        assert result["extra_gb_days"] == Decimal("3600.00")
        assert result["monthly_usd"] == Decimal("24.00")
        assert result["per_day_usd"] == Decimal("0.4000")

    def test_business_extension_90_to_365_days_at_010_rate(self):
        # 30 GB over 30 days -> 1 GB/day avg. +275 extra days -> 275 GB-mo * $0.10 = $27.50/mo
        result = compute_incremental_retention_cost(
            target_days=365,
            included_days=90,
            stored_gb_30d=Decimal("30.00"),
            rate_usd_per_gb_month=Decimal("0.10"),
        )
        assert result["extra_days"] == 275
        assert result["extra_gb_month"] == Decimal("275.00")
        assert result["monthly_usd"] == Decimal("27.50")


class TestRetentionPolicyUpgradesAndFloors:
    def test_independent_stream_upgrades_team_plan_and_entitlements_sync(
        self, retention_env
    ):
        org = _make_org("org-team-1", "Team Org", plan_key="team")
        admin_user, _ = _make_user(
            "u-admin", "team-admin@example.com", org, level=Level.ADMIN
        )

        summary = get_org_retention_summary(org, stored_gb_map={})
        assert summary["plan"] == "team"
        assert summary["included_days"] == 30
        assert summary["options"] == [30, 90]
        assert summary["retention_days"] == {
            "traces": 30,
            "gateway_logs": 30,
            "eval_results": 30,
            "simulation_recordings": 30,
        }

        # Independently upgrade traces to 90d, gateway_logs to 90d + raw_050; eval_results stays 30d.
        # Logs expire by the plan's 30 days here, so 90 only keeps them longer.
        with patch.object(svc, "plan_windows_enforced", return_value=True):
            updated = apply_retention_change(
                org,
                {
                    "traces": 90,
                    "gateway_logs": 90,
                    "gateway_log_storage_mode": "raw_050",
                },
                actor=admin_user,
                stored_gb_map={"traces": 60, "gateway_logs": 30, "eval_results": 10},
            )
        assert updated["retention_days"]["traces"] == 90
        assert updated["retention_days"]["gateway_logs"] == 90
        assert updated["retention_days"]["eval_results"] == 30
        assert updated["gateway_log_storage_mode"] == "raw_050"
        # traces: 60/30*60*0.20 = 24.00; gateway_logs: 30/30*60*0.20 = 12.00 => 36.00 extra retention
        assert updated["extra_retention_monthly_usd"] == 36.0
        # gateway log storage ingest: 30 GB * $0.50 = $15.00
        assert updated["gateway_log_monthly_cost_usd"] == 15.0
        assert updated["total_monthly_cost_usd"] == 51.0

        # Entitlements.get_retention_days reads OrganizationRetentionPolicy first + cache invalidated
        assert "org-team-1" in retention_env.invalidated_orgs
        assert get_effective_retention_days("org-team-1", "traces") == 90
        assert get_effective_retention_days("org-team-1", "gateway_logs") == 90
        assert Entitlements.get_retention_days("org-team-1", "traces") == 90
        assert Entitlements.get_retention_days("org-team-1", "gateway_logs") == 90

    def test_tier_included_floor_and_plan_ceiling_enforced(self, retention_env):
        dev_org = _make_org("org-dev", "Dev Org", plan_key="developer")
        with pytest.raises(RetentionPolicyError) as exc_dev:
            apply_retention_change(
                dev_org, {"data_type": "traces", "days": 30}, stored_gb_map={}
            )
        assert exc_dev.value.code == "window_not_allowed_for_plan"

        with pytest.raises(RetentionPolicyError) as exc_floor:
            apply_retention_change(
                dev_org, {"data_type": "traces", "days": 7}, stored_gb_map={}
            )
        assert exc_floor.value.code == "below_tier_included_floor"

        team_org = _make_org("org-team-floor", "Team Floor Org", plan_key="team")
        with pytest.raises(RetentionPolicyError) as exc_team_floor:
            apply_retention_change(
                team_org, {"data_type": "traces", "days": 14}, stored_gb_map={}
            )
        assert exc_team_floor.value.code == "below_tier_included_floor"

        with pytest.raises(RetentionPolicyError) as exc_team_ceil:
            apply_retention_change(
                team_org, {"data_type": "traces", "days": 365}, stored_gb_map={}
            )
        assert exc_team_ceil.value.code == "window_not_allowed_for_plan"

        biz_org = _make_org("org-biz", "Business Org", plan_key="business")
        with pytest.raises(RetentionPolicyError) as exc_biz_floor:
            apply_retention_change(
                biz_org, {"data_type": "eval_results", "days": 30}, stored_gb_map={}
            )
        assert exc_biz_floor.value.code == "below_tier_included_floor"

        # Business can extend eval_results to 365d independently (from the plan's 90)
        with patch.object(svc, "plan_windows_enforced", return_value=True):
            res = apply_retention_change(
                biz_org, {"data_type": "eval_results", "days": 365}, stored_gb_map={}
            )
        assert res["retention_days"]["eval_results"] == 365
        assert res["retention_days"]["traces"] == 90
        assert res["included_days"] == 90

    def test_enterprise_custom_days_supported(self, retention_env):
        ent_org = _make_org("org-ent", "Enterprise Org", plan_key="enterprise")
        res = apply_retention_change(
            ent_org, {"data_type": "traces", "days": 540}, stored_gb_map={}
        )
        assert res["retention_days"]["traces"] == 540
        assert res["policies"]["traces"]["custom_enterprise_override"] is True

    def test_shortening_requires_confirmation_and_sets_7day_grace_window(
        self, retention_env
    ):
        biz_org = _make_org("org-grace", "Grace Org", plan_key="business")
        apply_retention_change(
            biz_org, {"data_type": "traces", "days": 365}, stored_gb_map={}
        )

        fixed_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
        preview = preview_retention_change(
            biz_org,
            {"data_type": "traces", "days": 90},
            stored_gb_map={"traces": 60},
            now=fixed_now,
        )
        assert preview["is_shortening"] is True
        assert preview["retention"]["shortening"] is True
        assert preview["retention"]["requires_confirmation"] is True
        assert preview["retention"]["grace_days"] == 7
        assert preview["retention"]["deletes_on"] == "2026-12-17"

        # Unconfirmed shortening MUST fail
        with pytest.raises(RetentionPolicyError) as exc_unconf:
            apply_retention_change(
                biz_org,
                {"data_type": "traces", "days": 90},
                stored_gb_map={"traces": 60},
                now=fixed_now,
            )
        assert exc_unconf.value.code == "shortening_confirmation_required"

        # Confirmed shortening preserves active retention_days during 7-day grace window
        updated = apply_retention_change(
            biz_org,
            {"data_type": "traces", "days": 90, "confirm_days": 90},
            stored_gb_map={"traces": 60},
            now=fixed_now,
        )
        traces_row = updated["policies"]["traces"]
        assert traces_row["days"] == 365
        assert traces_row["pending_change"]["days"] == 90
        assert traces_row["pending_change"]["effective_on"] == "2026-12-17"

        # Extending back cancels pending shortening
        cancelled = apply_retention_change(
            biz_org,
            {"data_type": "traces", "days": 365},
            stored_gb_map={"traces": 60},
            now=fixed_now + timedelta(days=1),
        )
        assert cancelled["policies"]["traces"]["pending_change"] is None

    def test_preview_computes_spend_cap_headroom(self, retention_env):
        biz_org = _make_org("org-cap", "Cap Org", plan_key="business")
        retention_env.hard_caps["org-cap"] = Decimal("450.00")
        preview = preview_retention_change(
            biz_org,
            {"data_type": "traces", "days": 365},
            stored_gb_map={"traces": 60},
        )
        # 60/30 * 275 = 550 GB-mo * $0.20 = $110.00/mo -> headroom = $450 - $110 = $340.00
        assert preview["retention"]["monthly_usd"] == 110.0
        assert preview["retention"]["hard_cap_usd"] == 450.0
        assert preview["retention"]["cap_headroom_usd"] == 340.0


class TestRetentionPolicyAPIAndTenantIsolation:
    def test_rbac_member_can_read_only_admin_can_mutate(self, retention_env):
        org = _make_org("org-rbac", "RBAC Org", plan_key="team")
        member, member_m = _make_user(
            "u-member", "member@rbac.test", org, level=Level.MEMBER
        )
        admin_user, admin_m = _make_user(
            "u-admin", "admin@rbac.test", org, level=Level.ADMIN
        )
        retention_env.memberships["u-member"] = member_m
        retention_env.memberships["u-admin"] = admin_m
        factory = APIRequestFactory()

        # Member can GET with read_only=True
        req_get = factory.get("/usage/retention-policy/")
        force_authenticate(req_get, user=member)
        resp_get = RetentionPolicyView.as_view()(req_get)
        assert resp_get.status_code == 200
        assert resp_get.data["status"] is True
        assert resp_get.data["result"]["read_only"] is True

        # Member gets 403 on PATCH /usage/retention-policy/ and POST /usage/v2/retention/update/
        req_patch = factory.patch(
            "/usage/retention-policy/",
            {"data_type": "traces", "days": 90},
            format="json",
        )
        force_authenticate(req_patch, user=member)
        resp_patch = RetentionPolicyView.as_view()(req_patch)
        assert resp_patch.status_code == 403

        req_update = factory.post(
            "/usage/v2/retention/update/",
            {"data_type": "traces", "days": 90},
            format="json",
        )
        force_authenticate(req_update, user=member)
        resp_update = RetentionPolicyUpdateView.as_view()(req_update)
        assert resp_update.status_code == 403

        # Admin succeeds on preview, PATCH /usage/retention-policy/, and POST /usage/v2/retention/update/
        req_prev = factory.post(
            "/usage/v2/retention/preview/",
            {"data_type": "traces", "days": 90},
            format="json",
        )
        force_authenticate(req_prev, user=admin_user)
        resp_prev = RetentionPolicyPreviewView.as_view()(req_prev)
        assert resp_prev.status_code == 200
        assert resp_prev.data["result"]["retention"]["days"] == 90

        req_admin_patch = factory.patch(
            "/usage/retention-policy/",
            {"data_type": "traces", "days": 90},
            format="json",
        )
        force_authenticate(req_admin_patch, user=admin_user)
        resp_admin_patch = RetentionPolicyView.as_view()(req_admin_patch)
        assert resp_admin_patch.status_code == 200
        assert resp_admin_patch.data["result"]["retention_days"]["traces"] == 90

        # Non-member gets 403
        outsider = SimpleNamespace(pk="u-outsider", is_authenticated=True)
        req_out = factory.get("/usage/v2/retention/")
        force_authenticate(req_out, user=outsider)
        resp_out = RetentionPolicyView.as_view()(req_out)
        assert resp_out.status_code == 403

    def test_cross_tenant_idor_blocked(self, retention_env):
        org_a = _make_org("org-alpha", "Tenant Alpha", plan_key="team")
        org_b = _make_org("org-beta", "Tenant Beta", plan_key="team")
        admin_a, mem_a = _make_user(
            "u-alpha", "admin@alpha.test", org_a, level=Level.ADMIN
        )
        admin_b, mem_b = _make_user(
            "u-beta", "admin@beta.test", org_b, level=Level.ADMIN
        )
        retention_env.memberships["u-alpha"] = mem_a
        retention_env.memberships["u-beta"] = mem_b
        factory = APIRequestFactory()

        # Admin A attempts to mutate Tenant B by injecting organization_id in body, query & header
        req_attack = factory.patch(
            "/usage/retention-policy/?organization_id=org-beta",
            {
                "organization_id": "org-beta",
                "org_id": "org-beta",
                "data_type": "traces",
                "days": 90,
            },
            format="json",
            HTTP_X_ORGANIZATION_ID="org-beta",
        )
        force_authenticate(req_attack, user=admin_a)
        resp = RetentionPolicyView.as_view()(req_attack)
        assert resp.status_code == 200

        # Mutation MUST have applied strictly to org_a, leaving org_b untouched at 30d!
        assert get_effective_retention_days("org-alpha", "traces") == 90
        assert get_effective_retention_days("org-beta", "traces") is None

        # Admin B injecting org_a in query/headers STILL sees only org_b's 30d policy
        req_b_get = factory.get(
            "/usage/v2/retention/?organization_id=org-alpha",
            HTTP_X_ORGANIZATION_ID="org-alpha",
        )
        force_authenticate(req_b_get, user=admin_b)
        resp_b = RetentionPolicyView.as_view()(req_b_get)
        assert resp_b.status_code == 200
        assert resp_b.data["result"]["retention_days"]["traces"] == 30

    def test_self_hosted_developer_org_can_toggle_gateway_logs_off_and_back_on(
        self, retention_env
    ):
        org = _make_org("org-standalone", "Standalone Org", plan_key="developer")
        admin, mem = _make_user(
            "u-standalone", "owner@standalone.test", org, level=Level.OWNER
        )
        retention_env.memberships["u-standalone"] = mem
        factory = APIRequestFactory()

        # Step 1: Turn gateway logs OFF -> 200
        req_off = factory.post(
            "/usage/v2/retention/update/",
            {"gateway_log_storage_mode": "off"},
            format="json",
        )
        force_authenticate(req_off, user=admin)
        resp_off = RetentionPolicyUpdateView.as_view()(req_off)
        assert resp_off.status_code == 200
        assert resp_off.data["result"]["gateway_log_storage_mode"] == "off"

        # Step 2: Re-enable gateway logging with raw_050 on Standalone -> 200 (never 403 upgrade_required)
        req_on = factory.post(
            "/usage/v2/retention/update/",
            {"gateway_log_storage_mode": "raw_050"},
            format="json",
        )
        force_authenticate(req_on, user=admin)
        resp_on = RetentionPolicyUpdateView.as_view()(req_on)
        assert resp_on.status_code == 200
        assert resp_on.data["result"]["gateway_log_storage_mode"] == "raw_050"
        assert resp_on.data["result"]["gateway_log_storage"]["usd_per_gb"] == 0.0

        # Step 3: Preview off and switch to the store alias -> 200 on Standalone
        req_prev = factory.post(
            "/usage/v2/retention/preview/",
            {"gateway_log_storage_mode": "off"},
            format="json",
        )
        force_authenticate(req_prev, user=admin)
        resp_prev = RetentionPolicyPreviewView.as_view()(req_prev)
        assert resp_prev.status_code == 200
        assert (
            resp_prev.data["result"]["gateway_log_storage"]["gateway_log_storage_mode"]
            == "off"
        )

        req_store = factory.post(
            "/usage/v2/retention/update/",
            {"gateway_log_storage_mode": "store"},
            format="json",
        )
        force_authenticate(req_store, user=admin)
        resp_store = RetentionPolicyUpdateView.as_view()(req_store)
        assert resp_store.status_code == 200
        assert resp_store.data["result"]["gateway_log_storage_mode"] == "raw_050"

    @pytest.mark.parametrize(
        ("view", "path"),
        [
            (RetentionPolicyPreviewView, "/usage/v2/retention/preview/"),
            (RetentionPolicyUpdateView, "/usage/v2/retention/update/"),
        ],
    )
    def test_a_mode_that_does_nothing_more_is_kept_but_no_new_choice(
        self, retention_env, view, path
    ):
        org = _make_org("org-mode", "Mode Org", plan_key="team")
        admin, mem = _make_user("u-mode", "owner@mode.test", org, level=Level.OWNER)
        retention_env.memberships["u-mode"] = mem

        def send(**payload):
            request = APIRequestFactory().post(path, payload, format="json")
            force_authenticate(request, user=admin)
            return view.as_view()(request)

        applied = "agentcc.services.config_push.resolve_org_log_storage_mode"
        with patch(applied, return_value="raw_050"):
            for name in ("observe_100", "indexed"):
                refused = send(gateway_log_storage_mode=name)
                assert refused.status_code == 400
                assert refused.data["code"] == "mode_not_offered"
                assert "Raw gateway logs" in refused.data["result"]
                assert "Nothing was changed." in refused.data["result"]
        assert retention_env.manager.rows == []

        # Nor is it refused where only the gateway runs with it.
        with patch(applied, return_value="observe_100"):
            assert send(gateway_log_storage_mode="observe_100").status_code == 200
        retention_env.manager.rows.clear()

        # Who has it keeps it, also when a form sends it along with other days.
        row = retention_env.manager.create(
            organization=org,
            data_type="gateway_logs",
            retention_days=30,
            gateway_log_storage_mode="observe_100",
        )
        for payload in ({}, {"data_type": "gateway_logs", "days": 90}):
            kept = send(gateway_log_storage_mode="observe_100", **payload)
            assert kept.status_code == 200, kept.data
            assert row.gateway_log_storage_mode == "observe_100"
        assert (
            get_org_retention_summary(org)["gateway_log_storage_mode"] == "observe_100"
        )

    def test_self_hosted_without_deletion_worker_refuses_all_retention_window_mutations(
        self, retention_env
    ):
        org = _make_org("org-no-worker", "No Worker Org", plan_key="team")
        admin, mem = _make_user(
            "u-no-worker", "admin@noworker.test", org, level=Level.ADMIN
        )
        retention_env.memberships["u-no-worker"] = mem
        factory = APIRequestFactory()

        with patch.object(
            svc, "_retention_deletion_worker_available", return_value=False
        ):
            # GET honestly reports enforcement_available=False and read_only rows
            req_get = factory.get("/usage/retention-policy/")
            force_authenticate(req_get, user=admin)
            resp_get = RetentionPolicyView.as_view()(req_get)
            assert resp_get.status_code == 200
            assert resp_get.data["result"]["enforcement_available"] is False
            assert resp_get.data["result"]["policies"]["traces"]["read_only"] is True

            # PATCH /usage/retention-policy/ refuses even an extension with 409
            req_patch = factory.patch(
                "/usage/retention-policy/",
                {"data_type": "traces", "days": 90},
                format="json",
            )
            force_authenticate(req_patch, user=admin)
            resp_patch = RetentionPolicyView.as_view()(req_patch)
            assert resp_patch.status_code == 409
            assert resp_patch.data["code"] == "retention_enforcement_unavailable"

            # POST /usage/v2/retention/update/ refuses both extend and shorten with 409
            req_update = factory.post(
                "/usage/v2/retention/update/",
                {"data_type": "traces", "days": 90},
                format="json",
            )
            force_authenticate(req_update, user=admin)
            resp_update = RetentionPolicyUpdateView.as_view()(req_update)
            assert resp_update.status_code == 409
            assert resp_update.data["code"] == "retention_enforcement_unavailable"

    def test_unauthenticated_requests_render_401_or_403_when_cloud_retention_active(
        self,
    ):
        factory = APIRequestFactory()

        with (
            patch(
                "ee.usage.views.retention_policy._cloud_retention_active",
                return_value=True,
            ),
            patch(
                "ee.usage.views.retention_policy._dispatch_to_cloud_view"
            ) as mock_cloud,
        ):
            for req, view_cls in [
                (factory.get("/usage/retention-policy/"), RetentionPolicyView),
                (
                    factory.post("/usage/v2/retention/preview/", {}, format="json"),
                    RetentionPolicyPreviewView,
                ),
                (
                    factory.post("/usage/v2/retention/update/", {}, format="json"),
                    RetentionPolicyUpdateView,
                ),
            ]:
                resp = view_cls.as_view()(req)
                if hasattr(resp, "render"):
                    resp.render()
                assert resp.status_code in (401, 403)

        mock_cloud.assert_not_called()

    def test_authenticated_cloud_unavailable_fallback_renders_clean_503(
        self, retention_env
    ):
        org = _make_org("org-cloud-503", "Cloud 503 Org", plan_key="team")
        admin, mem = _make_user(
            "u-cloud-503", "admin@cloud503.test", org, level=Level.ADMIN
        )
        retention_env.memberships["u-cloud-503"] = mem
        factory = APIRequestFactory()

        with (
            patch(
                "ee.usage.views.retention_policy._cloud_retention_active",
                return_value=True,
            ),
            patch.dict(
                sys.modules,
                {
                    "ee.cloud.billing": None,
                    "ee.cloud.billing.billing_v2_views": None,
                },
            ),
        ):
            for req, view_cls in [
                (factory.get("/usage/retention-policy/"), RetentionPolicyView),
                (
                    factory.post("/usage/v2/retention/preview/", {}, format="json"),
                    RetentionPolicyPreviewView,
                ),
                (
                    factory.post("/usage/v2/retention/update/", {}, format="json"),
                    RetentionPolicyUpdateView,
                ),
            ]:
                force_authenticate(req, user=admin)
                resp = view_cls.as_view()(req)
                if hasattr(resp, "render"):
                    resp.render()
                assert resp.status_code == 503
                assert json.loads(resp.content)["code"] == "cloud_retention_unavailable"

    def test_authenticated_cloud_delegation_forwards_raw_http_request(
        self, retention_env
    ):
        org = _make_org("org-cloud-ok", "Cloud OK Org", plan_key="team")
        member, mem = _make_user(
            "u-cloud-ok", "member@cloudok.test", org, level=Level.MEMBER
        )
        retention_env.memberships["u-cloud-ok"] = mem
        factory = APIRequestFactory()

        class _StubRetentionV2View(APIView):
            def get(self, request):
                return Response({"status": True, "source": "cloud"}, status=200)

        fake_mod = types.ModuleType("ee.cloud.billing.billing_v2_views")
        fake_mod.RetentionV2View = _StubRetentionV2View  # type: ignore[attr-defined]
        fake_pkg = types.ModuleType("ee.cloud.billing")
        fake_pkg.billing_v2_views = fake_mod  # type: ignore[attr-defined]

        with (
            patch(
                "ee.usage.views.retention_policy._cloud_retention_active",
                return_value=True,
            ),
            patch.dict(
                sys.modules,
                {
                    "ee.cloud.billing": fake_pkg,
                    "ee.cloud.billing.billing_v2_views": fake_mod,
                },
            ),
        ):
            req = factory.get("/usage/retention-policy/")
            force_authenticate(req, user=member)
            resp = RetentionPolicyView.as_view()(req)
            if hasattr(resp, "render"):
                resp.render()

        assert resp.status_code == 200
        assert json.loads(resp.content) == {"status": True, "source": "cloud"}
