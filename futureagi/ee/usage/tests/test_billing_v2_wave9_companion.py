"""Behavioral companion tests for Wave-9 Pricing V2 & EE Billing integration legs.

Covers:
- OME-1608: Django admin bulk contract activate/pause/mark-paid sync with
  ``ee.cloud.billing.entitlements_v2`` (and safe self-hosted fallback).
- OME-1591: Temporal ``register_temporal_schedules`` loading
  ``ee.cloud.temporal.get_schedules()`` + self-hosted ``BILLING_SCHEDULES`` and
  Celery Beat scheduling for scoped-credit refills.
- OME-1586: ``usage_ingest.ingest_events`` strict ``in_process_system=``
  keyword-only signature matching ``ee#320``.
- OME-1594: ``ManagedCreditAccount`` bucket fields and ``managed_credits``
  ``grant`` / ``debit_usage`` contract parity with ``ee#320``.
- OME-1595: ``metering.check_usage`` Cloud V2 admission delegation +
  ``get_free_allowance_or_none`` explicit 0 vs unconfigured handling.
"""

from __future__ import annotations

import builtins
import inspect
import sys
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory

from ee.usage.admin import CustomContractInvoiceAdmin, OrganizationBillingContractAdmin
from ee.usage.models.custom_billing import (
    ContractStatusChoices,
    CustomContractInvoice,
    OrganizationBillingContract,
)
from ee.usage.models.managed_credits import ManagedCreditAccount
from ee.usage.schemas.billing_config import (
    ApiCallTypeConfig,
    BillingConfigSchema,
    DimensionConfig,
    PlanConfig,
)
from ee.usage.services import managed_credits, metering, usage_ingest
from ee.usage.services.config import BillingConfig


def _install_fake_cloud_module(
    monkeypatch: pytest.MonkeyPatch,
    dotted_path: str,
    attrs: dict,
) -> ModuleType:
    parts = dotted_path.split(".")
    parent: ModuleType | None = None
    for idx in range(len(parts)):
        mod_name = ".".join(parts[: idx + 1])
        mod = sys.modules.get(mod_name)
        if mod is None or idx == len(parts) - 1:
            mod = ModuleType(mod_name)
            monkeypatch.setitem(sys.modules, mod_name, mod)
        if parent is not None:
            monkeypatch.setattr(parent, parts[idx], mod, raising=False)
        parent = mod
    assert parent is not None
    for k, v in attrs.items():
        monkeypatch.setattr(parent, k, v, raising=False)
    return parent


def _block_ee_cloud_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    for mod_name in list(sys.modules):
        if mod_name == "ee.cloud" or mod_name.startswith("ee.cloud."):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)
    real_import = builtins.__import__

    def _guarded_import(name, *args, **kwargs):
        if name == "ee.cloud" or name.startswith("ee.cloud."):
            raise ModuleNotFoundError(f"No module named {name!r}", name="ee.cloud")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _guarded_import)


def _admin_request():
    req = RequestFactory().post("/admin/")
    req.user = SimpleNamespace(
        pk="staff-1",
        id="staff-1",
        email="finance@futureagi.test",
        is_authenticated=True,
        is_active=True,
        is_staff=True,
        is_superuser=True,
        has_perm=lambda _p: True,
    )
    req.session = {}
    req._messages = FallbackStorage(req)
    return req


class _FakeContractQuerySet:
    def __init__(self, rows: list[SimpleNamespace]):
        self._rows = rows
        self.updated_kwargs: list[dict] = []

    def __iter__(self):
        return iter(self._rows)

    def select_related(self, *fields: str):
        return self

    def values_list(self, field_name: str, flat: bool = False):
        vals = [getattr(r, field_name) for r in self._rows]
        return SimpleNamespace(distinct=lambda: list(dict.fromkeys(vals)))

    def update(self, **kwargs):
        self.updated_kwargs.append(kwargs)
        for row in self._rows:
            for k, v in kwargs.items():
                setattr(row, k, v)
        return len(self._rows)


# ---------------------------------------------------------------------------
# OME-1608: Django admin bulk activate/pause/mark-paid entitlement sync
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestOME1608AdminBulkContractSync:
    def test_bulk_activate_and_pause_delegate_to_cloud_sync_and_update_retention_ttl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        synced_ttls: dict[str, int] = {"org-1": 14}
        calls: list[tuple[list[str], dict]] = []

        def fake_bulk_update_contracts_and_sync(queryset, **update_fields):
            rows = list(queryset)
            queryset.update(**update_fields)
            calls.append(([r.organization_id for r in rows], dict(update_fields)))
            for row in rows:
                synced_ttls[row.organization_id] = (
                    row.observe_retention_days
                    if update_fields.get("status") == ContractStatusChoices.ACTIVE
                    else 14
                )
            return {
                "updated": len(rows),
                "synced": len(rows),
                "errors": 0,
                "org_count": len(rows),
            }

        _install_fake_cloud_module(
            monkeypatch,
            "ee.cloud.billing.entitlements_v2",
            {"bulk_update_contracts_and_sync": fake_bulk_update_contracts_and_sync},
        )
        _install_fake_cloud_module(
            monkeypatch,
            "ee.cloud.billing.existing_companies",
            {"count_contract": None, "contract_is_undecided": lambda org_id: False},
        )

        contract = SimpleNamespace(
            pk="c-1",
            organization_id="org-1",
            organization=SimpleNamespace(pk="org-1", name="One"),
            status=ContractStatusChoices.PENDING_PAYMENT,
            observe_retention_days=365,
        )
        qs = _FakeContractQuerySet([contract])
        contract_admin = OrganizationBillingContractAdmin(
            OrganizationBillingContract, admin.site
        )
        req = _admin_request()

        # Activate -> calls bulk_update_contracts_and_sync AND updates retention TTL to 365d
        contract_admin.action_activate_contracts(req, qs)
        assert contract.status == ContractStatusChoices.ACTIVE
        assert synced_ttls["org-1"] == 365
        assert len(calls) == 1
        assert calls[0][1]["status"] == ContractStatusChoices.ACTIVE

        # Pause -> calls bulk_update_contracts_and_sync AND restores base 14d TTL
        contract_admin.action_pause_contracts(req, qs)
        assert contract.status == ContractStatusChoices.PAUSED
        assert synced_ttls["org-1"] == 14
        assert len(calls) == 2
        assert calls[1][1]["status"] == ContractStatusChoices.PAUSED

    def test_bulk_activate_and_pause_fallback_safely_without_ee_cloud(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block_ee_cloud_imports(monkeypatch)
        invalidated: list[str] = []
        monkeypatch.setattr(
            "ee.usage.services.entitlements.Entitlements.invalidate_cache",
            lambda org_id, feature=None: invalidated.append(str(org_id)),
        )

        c1 = SimpleNamespace(
            pk="c-1",
            organization_id="org-a",
            organization=SimpleNamespace(pk="org-a", name="A"),
            status=ContractStatusChoices.PENDING_PAYMENT,
        )
        c2 = SimpleNamespace(
            pk="c-2",
            organization_id="org-b",
            organization=SimpleNamespace(pk="org-b", name="B"),
            status=ContractStatusChoices.PENDING_PAYMENT,
        )
        qs = _FakeContractQuerySet([c1, c2])
        contract_admin = OrganizationBillingContractAdmin(
            OrganizationBillingContract, admin.site
        )
        req = _admin_request()

        contract_admin.action_activate_contracts(req, qs)
        assert c1.status == ContractStatusChoices.ACTIVE
        assert c2.status == ContractStatusChoices.ACTIVE
        assert invalidated == ["org-a", "org-b"]

        invalidated.clear()
        contract_admin.action_pause_contracts(req, qs)
        assert c1.status == ContractStatusChoices.PAUSED
        assert c2.status == ContractStatusChoices.PAUSED
        assert invalidated == ["org-a", "org-b"]

    def test_mark_paid_and_activate_syncs_entitlements_bulk(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        synced_orgs: list[str] = []

        def fake_sync_bulk(items):
            for item in items:
                synced_orgs.append(str(item.organization_id))
            return {"synced": len(items), "errors": 0, "org_count": len(items)}

        _install_fake_cloud_module(
            monkeypatch,
            "ee.cloud.billing.entitlements_v2",
            {"sync_contract_entitlements_bulk": fake_sync_bulk},
        )
        monkeypatch.setattr(
            "ee.usage.services.scoped_credits.mark_contract_invoice_paid",
            lambda inv, actor=None, **_payment: {
                "paid": True,
                "contract": inv.contract,
                "contract_activated": True,
            },
        )

        contract = SimpleNamespace(pk="c-paid", organization_id="org-paid")
        inv = SimpleNamespace(
            pk="inv-1", contract=contract, organization=SimpleNamespace(pk="org-paid")
        )
        qs = MagicMock()
        qs.select_related.return_value = [inv]

        inv_admin = CustomContractInvoiceAdmin(CustomContractInvoice, admin.site)
        inv_admin.action_mark_paid_and_activate(_admin_request(), qs)
        assert synced_orgs == ["org-paid"]


# ---------------------------------------------------------------------------
# OME-1591: Temporal schedule wiring + self-hosted billing & Celery schedules
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestOME1591TemporalAndCeleryBillingSchedules:
    def test_get_ee_cloud_schedules_converts_cloud_definitions_and_registers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _FakeScopedRefillWorkflow:
            async def run(self):
                return None

        class _FakeContractInvoicingWorkflow:
            async def run(self):
                return None

        _install_fake_cloud_module(
            monkeypatch,
            "ee.cloud.temporal",
            {
                "get_schedules": lambda: [
                    {
                        "schedule_id": "ee-cloud-scoped-credit-refill-hourly",
                        "workflow": _FakeScopedRefillWorkflow,
                        "workflow_id": "ee-cloud-scoped-credit-refill",
                        "interval_seconds": 3600,
                    },
                    {
                        "schedule_id": "ee-cloud-contract-invoicing-daily",
                        "workflow": _FakeContractInvoicingWorkflow,
                        "workflow_id": "ee-cloud-contract-invoicing",
                        "interval_seconds": 86400,
                    },
                ]
            },
        )

        from tfc.management.commands import (
            register_temporal_schedules as cmd_mod,
        )
        from tfc.temporal.schedules.billing import get_ee_cloud_schedules

        cloud_schedules = get_ee_cloud_schedules()
        ids = [s.schedule_id for s in cloud_schedules]
        assert ids == [
            "ee-cloud-scoped-credit-refill-hourly",
            "ee-cloud-contract-invoicing-daily",
        ]
        assert cloud_schedules[0].workflow_class is _FakeScopedRefillWorkflow
        assert cloud_schedules[0].interval_seconds == 3600
        assert cloud_schedules[1].workflow_class is _FakeContractInvoicingWorkflow
        assert cloud_schedules[1].interval_seconds == 86400

        registered_capture: list = []

        async def _capture_register(_client, schedules, cleanup_orphans=False):
            registered_capture.extend(schedules)

        monkeypatch.setattr(cmd_mod, "get_client", AsyncMock(return_value=object()))
        monkeypatch.setattr(cmd_mod, "a_register_schedules", _capture_register)
        monkeypatch.setattr(
            cmd_mod,
            "a_reconcile_stale_task_runner_schedules",
            AsyncMock(return_value={"paused": [], "unpaused": []}),
        )

        cmd = cmd_mod.Command()
        import asyncio

        asyncio.run(
            cmd._handle_async(
                {
                    "list": False,
                    "delete_all": False,
                    "model_hub_only": False,
                    "cleanup_orphans": False,
                    "pause": None,
                    "unpause": None,
                    "trigger": None,
                    "describe": None,
                }
            )
        )
        registered_ids = {s.schedule_id for s in registered_capture}
        assert "ee-cloud-scoped-credit-refill-hourly" in registered_ids
        assert "ee-cloud-contract-invoicing-daily" in registered_ids
        assert "scoped-credit-refill-hourly" in registered_ids

    def test_get_ee_cloud_schedules_empty_when_ee_cloud_absent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block_ee_cloud_imports(monkeypatch)
        from tfc.temporal.schedules.billing import get_ee_cloud_schedules

        assert get_ee_cloud_schedules() == []

    def test_self_hosted_billing_schedule_and_celery_beat_wired(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tfc.celery import celery_app
        from tfc.temporal.schedules.billing import (
            BILLING_SCHEDULES,
            refill_monthly_scoped_credits_activity,
        )

        by_id = {cfg.schedule_id: cfg for cfg in BILLING_SCHEDULES}
        assert "scoped-credit-refill-hourly" in by_id
        cfg = by_id["scoped-credit-refill-hourly"]
        assert cfg.activity_name == "refill_monthly_scoped_credits_activity"
        assert cfg.interval_seconds == 3600

        called = {}

        def _fake_refill():
            called["ran"] = True
            return {"checked": 2, "refilled": 1, "skipped": 1, "errors": 0}

        monkeypatch.setattr(
            "ee.usage.tasks.scoped_credits.run_monthly_scoped_credit_refills",
            _fake_refill,
        )
        res = refill_monthly_scoped_credits_activity._original_func()
        assert called["ran"] is True
        assert res["refilled"] == 1

        beat = celery_app.conf.beat_schedule
        assert "refill_monthly_scoped_credits" in beat
        assert (
            beat["refill_monthly_scoped_credits"]["task"]
            == "ee.usage.tasks.scoped_credits.refill_monthly_scoped_credits_task"
        )
        assert beat["refill_monthly_scoped_credits"]["schedule"] == 3600


# ---------------------------------------------------------------------------
# OME-1586: usage_ingest.ingest_events strict in_process_system= signature
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestOME1586UsageIngestSignatureContract:
    def test_ingest_events_matches_ee320_keyword_only_signature(self) -> None:
        sig = inspect.signature(usage_ingest.ingest_events)
        params = sig.parameters
        assert "credential" in params
        assert params["credential"].kind is inspect.Parameter.KEYWORD_ONLY
        assert "in_process_system" in params
        assert params["in_process_system"].kind is inspect.Parameter.KEYWORD_ONLY
        assert "system_in_process" not in params

        # Passing the broken legacy keyword raises TypeError
        with pytest.raises(TypeError, match="system_in_process"):
            usage_ingest.ingest_events(
                [{"event_id": "invalid"}],
                credential=None,
                system_in_process="fa_platform",  # type: ignore[call-arg]
            )

        # Passing both None raises ValueError (XOR contract)
        with pytest.raises(ValueError, match="exactly one"):
            usage_ingest.ingest_events(
                [{"event_id": "invalid"}],
                credential=None,
                in_process_system=None,
            )

    def test_ingest_events_accepts_ee320_call_shape(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict = {}

        def _fake_check(item, *, credential, system_in_process, received_at):
            captured["credential"] = credential
            captured["system_in_process"] = system_in_process
            return {"event_id": "11111111-1111-5111-8111-111111111111"}

        monkeypatch.setattr(usage_ingest, "_check", _fake_check)
        monkeypatch.setattr(usage_ingest, "_store", lambda _item, _ok, _ts: "accepted")

        results = usage_ingest.ingest_events(
            [{"source": {"system": "fa_platform"}}],
            credential=None,
            in_process_system="fa_platform",
        )
        assert len(results) == 1
        assert results[0].status == "accepted"
        assert captured == {"credential": None, "system_in_process": "fa_platform"}


# ---------------------------------------------------------------------------
# OME-1594: managed_credits & ManagedCreditAccount parity with ee#320
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestOME1594ManagedCreditsEEContract:
    def test_managed_credit_account_fields_and_service_signatures_match_ee320(
        self,
    ) -> None:
        field_names = {f.name for f in ManagedCreditAccount._meta.concrete_fields}
        for required in (
            "promo_balance_micros",
            "commit_balance_micros",
            "purchased_balance_micros",
            "debt_micros",
            "platform_spend_micros",
        ):
            assert required in field_names

        grant_params = inspect.signature(managed_credits.grant).parameters
        for required in (
            "idempotency_key",
            "actor",
            "note",
            "bucket",
            "category",
            "global_idempotency_key",
        ):
            assert required in grant_params

        debit_params = inspect.signature(managed_credits.debit_usage).parameters
        for required in (
            "dimension",
            "product",
            "unit",
            "quantity",
            "amount_micros",
            "period",
            "seq",
            "funding_source",
            "occurred_at",
            "price_catalog_version",
        ):
            assert required in debit_params


# ---------------------------------------------------------------------------
# OME-1595: Developer V2 admission + explicit 0 vs unconfigured allowance
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestOME1595MeteringV2AdmissionAndZeroAllowance:
    def _build_billing_config(self, entitlements: dict) -> BillingConfig:
        schema = BillingConfigSchema(
            plans={
                "free": PlanConfig(
                    display_name="Developer",
                    platform_fee=Decimal("0"),
                    usage_caps="hard",
                ),
            },
            dimensions={
                "ai_credits": DimensionConfig(
                    display_name="AI Credits",
                    native_unit="credits",
                    display_unit="credits",
                    native_to_display_divisor=1,
                    aggregation="sum",
                ),
                "eval_judge_runs": DimensionConfig(
                    display_name="Eval Judge Runs",
                    native_unit="runs",
                    display_unit="runs",
                    native_to_display_divisor=1,
                    aggregation="sum",
                ),
            },
            pricing_tiers={},
            entitlements=entitlements,
            api_call_types={
                "turing_large_evaluator": ApiCallTypeConfig(
                    dimension="ai_credits", per_call=1
                ),
                "eval_judge_run": ApiCallTypeConfig(
                    dimension="eval_judge_runs", per_call=1
                ),
            },
            ee_bands={},
            ai_credit_models={},
        )
        return BillingConfig(schema)

    def test_get_free_allowance_or_none_distinguishes_zero_from_unconfigured(
        self,
    ) -> None:
        cfg = self._build_billing_config({"free_ai_credits": {"free": 0}})
        assert cfg.get_free_allowance_or_none("ai_credits", "free") == Decimal("0")
        assert cfg.get_free_allowance("ai_credits", "free") == Decimal("0")
        assert cfg.get_free_allowance_or_none("eval_judge_runs", "free") is None
        assert cfg.get_free_allowance("eval_judge_runs", "free") == Decimal("0")

    def test_check_usage_delegates_to_cloud_v2_admission_when_installed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = self._build_billing_config({"free_ai_credits": {"free": 0}})
        v2_calls: list[dict] = []

        def _fake_v2_admission(org, dimension, amount=1, *, period=None, **_kwargs):
            v2_calls.append(
                {
                    "org_id": str(getattr(org, "id", "")),
                    "dimension": dimension,
                    "amount": amount,
                    "period": period,
                }
            )
            if amount > 5:
                return {
                    "allowed": False,
                    "error_code": "FREE_TIER_LIMIT",
                    "reason": "Developer wallet exhausted ($0.00 available).",
                    "current_usage": 0,
                    "free_allowance": 0,
                }
            return {"allowed": True, "dimension": dimension, "funded_by": "wallet"}

        _install_fake_cloud_module(
            monkeypatch,
            "ee.cloud.billing.entitlements_v2",
            {"check_v2_usage_admission": _fake_v2_admission},
        )
        fake_redis = MagicMock()
        fake_redis.get.return_value = None

        with (
            patch.object(metering.BillingConfig, "get", return_value=cfg),
            patch.object(metering, "get_redis", return_value=fake_redis),
            patch.object(metering, "get_cached_plan", return_value="free"),
            patch.object(metering, "_get_cached_billing_status", return_value="active"),
            patch(
                "ee.usage.services.balance_cache.admission_refusal", return_value=None
            ),
        ):
            allowed = metering.check_usage(
                "org-dev", "turing_large_evaluator", amount=1
            )
            denied = metering.check_usage(
                "org-dev", "turing_large_evaluator", amount=10
            )

        assert allowed.allowed is True
        assert denied.allowed is False
        assert denied.error_code == "FREE_TIER_LIMIT"
        assert "wallet" in (denied.reason or "").lower()
        assert len(v2_calls) == 2
        assert v2_calls[0]["org_id"] == "org-dev"
        assert v2_calls[0]["dimension"] == "ai_credits"

    def test_self_hosted_explicit_zero_allowance_blocks_while_unconfigured_allows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _block_ee_cloud_imports(monkeypatch)
        cfg = self._build_billing_config({"free_ai_credits": {"free": 0}})

        fake_redis = MagicMock()
        fake_redis.get.return_value = None
        eval_calls: list[tuple[str, float, float]] = []

        def _fake_eval(usage_key: str, limit: float, amount: float):
            eval_calls.append((usage_key, limit, amount))
            if limit < 0:
                return 0
            return -1 if amount > limit else 0

        with (
            patch.object(metering.BillingConfig, "get", return_value=cfg),
            patch.object(metering, "get_redis", return_value=fake_redis),
            patch.object(metering, "get_cached_plan", return_value="free"),
            patch.object(metering, "_get_cached_billing_status", return_value="active"),
            patch.object(metering, "_eval_check_quota", side_effect=_fake_eval),
            patch(
                "ee.usage.services.balance_cache.admission_refusal", return_value=None
            ),
        ):
            # Explicit 0 free_ai_credits -> enforced (NOT skipped as unlimited!) -> blocked
            blocked = metering.check_usage(
                "org-zero", "turing_large_evaluator", amount=1
            )
            assert blocked.allowed is False
            assert blocked.error_code == "FREE_TIER_LIMIT"
            assert blocked.limit == 0.0
            assert len(eval_calls) == 1
            assert eval_calls[0][1] == 0.0

            # Unconfigured eval_judge_runs -> None -> allowed without blocking
            unconfigured = metering.check_usage("org-zero", "eval_judge_run", amount=1)
            assert unconfigured.allowed is True
            assert len(eval_calls) == 1

    def test_publish_quotas_for_org_distinguishes_zero_from_unconfigured(self) -> None:
        cfg = self._build_billing_config({"free_ai_credits": {"free": 0}})
        published: dict[str, float] = {}

        with (
            patch.object(metering.BillingConfig, "get", return_value=cfg),
            patch.object(metering, "get_cached_plan", return_value="free"),
            patch.object(metering, "_get_cached_billing_status", return_value="active"),
            patch.object(
                metering,
                "publish_quota",
                side_effect=lambda _org, dim, lim: published.__setitem__(dim, lim),
            ),
        ):
            metering.publish_quotas_for_org("org-zero")

        assert published["ai_credits"] == 0.0
        assert published["eval_judge_runs"] == -1.0

    @pytest.mark.parametrize(
        ("status", "limit"), [("active", -1.0), ("past_due", -1.0), ("unpaid", 0.0)]
    )
    def test_publish_quotas_for_org_sends_no_limit_for_included_usage(
        self, monkeypatch: pytest.MonkeyPatch, status: str, limit: float
    ) -> None:
        cfg = self._build_billing_config(
            {"free_ai_credits": {"free": 0}, "free_eval_judge_runs": {"free": 0}}
        )
        _install_fake_cloud_module(
            monkeypatch,
            "ee.cloud.billing.pricing_v2",
            {"V2_INFORMATIONAL_DIMENSIONS": frozenset({"eval_judge_runs"})},
        )
        published: dict[str, float] = {}

        with (
            patch.object(metering.BillingConfig, "get", return_value=cfg),
            patch.object(metering, "get_cached_plan", return_value="free"),
            patch.object(metering, "_get_cached_billing_status", return_value=status),
            patch.object(
                metering,
                "publish_quota",
                side_effect=lambda _org, dim, lim: published.__setitem__(dim, lim),
            ),
        ):
            metering.publish_quotas_for_org("org-free")

        assert published == {"ai_credits": 0.0, "eval_judge_runs": limit}

    def test_check_quota_lua_enforces_zero_cap_and_allows_negative_unlimited(
        self,
    ) -> None:
        import os
        import uuid

        import redis

        redis_url = os.environ.get("REDIS_URL", "redis://localhost:16379/0")
        try:
            client = redis.Redis.from_url(redis_url, decode_responses=True)
            client.ping()
        except Exception as exc:
            pytest.skip(f"Redis unavailable: {exc}")

        with patch.object(metering, "get_redis", return_value=client):
            metering._lua_sha = None
            usage_key = f"usage:test-zero-{uuid.uuid4().hex}:ai_credits:2026-12"
            try:
                assert float(metering._eval_check_quota(usage_key, 0.0, 1.0)) == -1.0
                assert float(metering._eval_check_quota(usage_key, -1.0, 1.0)) == 0.0
            finally:
                client.delete(usage_key)
