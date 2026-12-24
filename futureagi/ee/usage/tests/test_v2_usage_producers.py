"""Ledger route gating, lifetime counter keys across month rollover, and the legacy PAYG plan hint."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps
from django.test import override_settings
from django.urls import Resolver404, URLResolver, clear_url_caches
from django.urls.resolvers import RegexPattern

import ee.usage.urls as usage_urls
from ee.usage.services import metering, usage_ingest
from ee.usage.services.metering import (
    LIFETIME_PERIOD,
    is_v2_first_plan_hint,
    lifetime_usage_key,
    monthly_usage_key,
    resolve_usage_key,
)
from ee.usage.tests.ledger_support import CATALOG_DIR, v1_event, with_catalog


def test_ledger_v1_routes_hidden_without_catalog_and_exposed_with_catalog(tmp_path):
    real_is_installed = apps.is_installed

    def _no_cloud(app_name: str) -> bool:
        if app_name == "ee.cloud.control_plane":
            return False
        return real_is_installed(app_name)

    try:
        with (
            patch.object(apps, "is_installed", side_effect=_no_cloud),
            override_settings(BILLING_PRICE_CATALOG_DIR=str(tmp_path)),
        ):
            mod = importlib.reload(usage_urls)
            resolver = URLResolver(RegexPattern(r"^/"), mod.urlpatterns)
            for route in ("/ledger/v1/events/", "/ledger/v1/balance/"):
                try:
                    resolver.resolve(route)
                except Resolver404:
                    pass
                else:
                    raise AssertionError(
                        f"{route} should be hidden when no catalog exists"
                    )

        with (
            patch.object(apps, "is_installed", side_effect=_no_cloud),
            override_settings(BILLING_PRICE_CATALOG_DIR=str(CATALOG_DIR)),
        ):
            mod = importlib.reload(usage_urls)
            resolver = URLResolver(RegexPattern(r"^/"), mod.urlpatterns)
            assert resolver.resolve("/ledger/v1/events/").url_name == "ledger-v1-events"
            assert (
                resolver.resolve("/ledger/v1/balance/").url_name == "ledger-v1-balance"
            )
    finally:
        importlib.reload(usage_urls)
        clear_url_caches()


def test_lifetime_usage_key_does_not_rotate_by_month_and_legacy_payg_not_v2_first():
    k = lifetime_usage_key("org-dev", "gateway_requests")
    assert k == "usage:org-dev:gateway_requests:lifetime"
    assert "2026-" not in k

    assert is_v2_first_plan_hint("payg") is False
    assert is_v2_first_plan_hint("legacy_payg") is False
    assert is_v2_first_plan_hint("free") is False
    assert is_v2_first_plan_hint("developer") is True
    assert is_v2_first_plan_hint("team") is True
    assert is_v2_first_plan_hint("business") is True


class _MemoryRedis:
    """Minimal in-memory Redis double for period-key parity tests."""

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.data: dict[str, str] = dict(initial or {})

    def get(self, name: str) -> str | None:
        return self.data.get(name)


def test_resolve_usage_key_matches_monthly_and_lifetime_parity():
    period = "2026-12"
    monthly = monthly_usage_key("org-dev", "tracing_events", period)
    lifetime = lifetime_usage_key("org-dev", "tracing_events")
    assert monthly == "usage:org-dev:tracing_events:2026-12"
    assert lifetime == "usage:org-dev:tracing_events:lifetime"

    # Without a lifetime key, resolve_usage_key reads the monthly key (matching fi-collector).
    empty_redis = _MemoryRedis({monthly: "1200"})
    assert (
        resolve_usage_key(
            "org-dev",
            "tracing_events",
            period=period,
            redis_client=empty_redis,
        )
        == monthly
    )

    # Explicit period="lifetime" or a present lifetime key selects the lifetime key.
    assert (
        resolve_usage_key(
            "org-dev",
            "tracing_events",
            period=LIFETIME_PERIOD,
            redis_client=empty_redis,
        )
        == lifetime
    )
    both_redis = _MemoryRedis({monthly: "1200", lifetime: "2500"})
    assert (
        resolve_usage_key(
            "org-dev",
            "tracing_events",
            period=period,
            redis_client=both_redis,
        )
        == lifetime
    )


def test_check_usage_developer_enforces_monthly_key_without_double_counting(
    monkeypatch,
):
    period = "2026-12"
    monthly = monthly_usage_key("org-dev", "tracing_events", period)
    lifetime = lifetime_usage_key("org-dev", "tracing_events")
    redis_store = _MemoryRedis({monthly: "49999"})

    fake_cfg = SimpleNamespace(
        get_call_type=lambda ev: SimpleNamespace(
            dimension="tracing_events", per_call=1
        ),
        get_plan=lambda p: SimpleNamespace(usage_caps="hard"),
        get_dimension=lambda d: SimpleNamespace(
            display_name="Tracing Events",
            native_unit="events",
            native_to_display_divisor=Decimal(1),
        ),
        get_free_allowance=lambda d, p: Decimal(50000),
    )

    def _fake_eval(usage_key: str, limit: float, amount: float) -> float:
        current = float(redis_store.get(usage_key) or 0)
        return -1.0 if (current + amount) > limit else current

    monkeypatch.setattr(
        metering.BillingConfig, "get", classmethod(lambda cls: fake_cfg)
    )
    monkeypatch.setattr(metering, "get_redis", lambda: redis_store)
    monkeypatch.setattr(metering, "_get_cached_billing_status", lambda org_id: "active")
    monkeypatch.setattr(metering, "get_cached_plan", lambda org_id: "developer")
    monkeypatch.setattr(metering, "_get_current_period", lambda: period)
    monkeypatch.setattr(
        metering, "_check_cloud_v2_usage_admission", lambda *a, **k: None
    )
    monkeypatch.setattr(metering, "_eval_check_quota", _fake_eval)
    monkeypatch.setattr(
        "ee.usage.services.balance_cache.admission_refusal",
        lambda org_id, event_type: None,
    )

    # Developer org with only monthly counter present enforces the monthly cap
    # and never mutates Redis during pre-check.
    ok = metering.check_usage("org-dev", "tracing_event", amount=1)
    assert ok.allowed is True
    denied = metering.check_usage("org-dev", "tracing_event", amount=2)
    assert denied.allowed is False
    assert denied.error_code == "FREE_TIER_LIMIT"
    assert denied.current_usage == 49999.0
    assert redis_store.data == {monthly: "49999"}

    # When both monthly and lifetime keys hold 25,000, pre-check reads lifetime
    # once (25,000, not 50,000) so a request is never double-counted across keys.
    redis_store.data[monthly] = "25000"
    redis_store.data[lifetime] = "25000"
    allowed_once = metering.check_usage("org-dev", "tracing_event", amount=25000)
    assert allowed_once.allowed is True


@pytest.mark.django_db
def test_usage_ingest_counts_one_request_once_per_period(organization):
    from ee.usage.models.billing_ledger import UsageEventRecord
    from ee.usage.models.usage import UsageEventLog

    received_at = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    event = v1_event(
        organization.pk,
        f"fa:usage:v1:evals:{organization.pk}:error_localizer:period-once:1",
        dimension="ai_credits",
        event_type="error_localizer",
        product="evals",
        unit="credits",
        quantity="5",
        occurred_at="2026-11-30T11:30:00Z",
    )

    with with_catalog():
        (first,) = usage_ingest.ingest_events(
            [event],
            in_process_system="fa_platform",
            received_at=received_at,
        )
        (duplicate,) = usage_ingest.ingest_events(
            [dict(event)],
            in_process_system="fa_platform",
            received_at=received_at,
        )

    assert first.status == "accepted"
    assert duplicate.status == "duplicate"
    stored_id = usage_ingest.storage_event_id_for_event(event)
    logs = list(UsageEventLog.objects.filter(event_id=stored_id))
    records = list(UsageEventRecord.objects.filter(event_uuid=stored_id))
    assert len(logs) == 1
    assert len(records) == 1
    assert logs[0].period == "2026-11"
    assert records[0].period == "2026-11"
    assert logs[0].amount_raw == Decimal("5")


# ── Pricing V2 Producer Unit & Catalog Contract Tests ───────────────────────────


def _assert_uuidv5(value: str) -> None:
    import uuid

    parsed = uuid.UUID(value)
    assert parsed.version == 5
    assert parsed.variant == uuid.RFC_4122
    assert value == str(parsed)


def _cloud_catalog_v1_path():
    import os
    from pathlib import Path

    from django.conf import settings as django_settings

    futureagi_root = Path(__file__).resolve().parents[3]
    candidates = []
    configured = getattr(
        django_settings, "BILLING_PRICE_CATALOG_DIR", None
    ) or os.environ.get("BILLING_PRICE_CATALOG_DIR")
    if configured:
        candidates.append(Path(configured) / "price-catalog.v1.json")
    candidates.append(
        futureagi_root / "ee" / "cloud" / "catalog" / "price-catalog.v1.json"
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def test_v2_producer_specs_cover_every_v2_event_type_with_unique_prefixes():
    from ee.usage.schemas.event_types import V2BillingEventType
    from ee.usage.services.v2_producers import V2_PRODUCER_SPECS

    assert set(V2_PRODUCER_SPECS.keys()) == set(V2BillingEventType)
    prefixes = [spec.idempotency_prefix for spec in V2_PRODUCER_SPECS.values()]
    assert len(prefixes) == len(set(prefixes)), "idempotency prefixes must be unique"
    for ev_type, spec in V2_PRODUCER_SPECS.items():
        assert spec.event_type is ev_type
        assert spec.dimension
        assert spec.product
        assert spec.native_unit
        assert spec.divisor > 0


@pytest.mark.parametrize(
    (
        "fn_name",
        "kwargs",
        "expected_event_type",
        "expected_dimension",
        "expected_unit",
        "expected_amount",
    ),
    [
        (
            "emit_memory_storage_gb_month",
            {"org_id": "org-1", "gb_months": 2.3456789, "window_id": "2026-12-18T00"},
            "memory_storage_gb_month",
            "memory_storage_gb_month",
            "gb_month",
            2.345679,
        ),
        (
            "emit_memory_extraction_tokens",
            {"org_id": "org-1", "tokens": 12500, "request_id": "req-mem-1"},
            "memory_extraction_tokens",
            "memory_extraction_tokens",
            "token",
            12500,
        ),
        (
            "emit_memory_vault_tokens",
            {"org_id": "org-1", "tokens": 8400, "request_id": "req-vault-1"},
            "memory_vault_tokens",
            "memory_vault_tokens",
            "token",
            8400,
        ),
        (
            "emit_memory_dreaming_tokens",
            {"org_id": "org-1", "tokens": 42000, "run_id": "dream-run-1"},
            "memory_dreaming_tokens",
            "memory_dreaming_tokens",
            "token",
            42000,
        ),
        (
            "emit_kept_files_gb_month",
            {"org_id": "org-1", "gb_months": 1.75, "window_id": "2026-12-18T00"},
            "kept_files_gb_month",
            "kept_files_gb_month",
            "gb_month",
            1.75,
        ),
        (
            "emit_object_storage_gb_month",
            {
                "org_id": "org-1",
                "gb_months": 4.5,
                "window_id": "2026-12-18T00",
                "scope": "artifacts",
            },
            "object_storage_gb_month",
            "object_storage_gb_month",
            "gb_month",
            4.5,
        ),
        (
            "emit_setup_helper_run",
            {"org_id": "org-1", "run_id": "helper-1", "count": 2},
            "setup_helper_runs",
            "setup_helper_runs",
            "run",
            2,
        ),
        (
            "emit_deployment_edge_requests",
            {
                "org_id": "org-1",
                "requests": 1500,
                "window_id": "2026-12-18T01",
                "deployment_id": "dep-1",
            },
            "deployment_edge_requests",
            "deployment_edge_requests",
            "request",
            1500,
        ),
        (
            "emit_deployment_vcpu_hours",
            {
                "org_id": "org-1",
                "vcpu_hours": 3.25,
                "window_id": "2026-12-18T01",
                "deployment_id": "dep-1",
            },
            "deployment_vcpu_hours",
            "deployment_vcpu_hours",
            "vcpu_hour",
            3.25,
        ),
        (
            "emit_deployment_ram_gib_hours",
            {
                "org_id": "org-1",
                "ram_gib_hours": 6.5,
                "window_id": "2026-12-18T01",
                "deployment_id": "dep-1",
            },
            "deployment_ram_gib_hours",
            "deployment_ram_gib_hours",
            "gib_hour",
            6.5,
        ),
        (
            "emit_postgres_cu_hours",
            {
                "org_id": "org-1",
                "cu_hours": 1.5,
                "window_id": "2026-12-18T01",
                "database_id": "db-1",
            },
            "postgres_cu_hours",
            "postgres_cu_hours",
            "cu_hour",
            1.5,
        ),
        (
            "emit_postgres_storage_gb_month",
            {
                "org_id": "org-1",
                "gb_months": 12.0,
                "window_id": "2026-12-18T01",
                "database_id": "db-1",
            },
            "postgres_storage_gb_month",
            "postgres_storage_gb_month",
            "gb_month",
            12.0,
        ),
        (
            "emit_kv_commands",
            {
                "org_id": "org-1",
                "commands": 25000,
                "window_id": "2026-12-18T01",
                "store_id": "kv-1",
            },
            "kv_commands",
            "kv_commands",
            "command",
            25000,
        ),
        (
            "emit_kv_storage_gb_month",
            {
                "org_id": "org-1",
                "gb_months": 0.5,
                "window_id": "2026-12-18T01",
                "store_id": "kv-1",
            },
            "kv_storage_gb_month",
            "kv_storage_gb_month",
            "gb_month",
            0.5,
        ),
        (
            "emit_sandbox_volume_gb_month",
            {
                "org_id": "org-1",
                "gb_months": 8.25,
                "window_id": "2026-12-18T01",
                "volume_id": "vol-1",
            },
            "sandbox_volume_gb_month",
            "sandbox_volume_gb_month",
            "gb_month",
            8.25,
        ),
        (
            "emit_sandbox_snapshot_gb_month",
            {
                "org_id": "org-1",
                "gb_months": 2.1,
                "window_id": "2026-12-18T01",
                "snapshot_id": "snap-1",
            },
            "sandbox_snapshot_gb_month",
            "sandbox_snapshot_gb_month",
            "gb_month",
            2.1,
        ),
        (
            "emit_sandbox_egress_gb",
            {
                "org_id": "org-1",
                "egress_gb": 1.25,
                "window_id": "2026-12-18T01",
                "sandbox_id": "sbx-1",
            },
            "sandbox_egress_gb",
            "sandbox_egress_gb",
            "gb",
            1.25,
        ),
        (
            "emit_sandbox_egress_bytes",
            {
                "org_id": "org-1",
                "egress_bytes": 500_000_000,
                "window_id": "2026-12-18T01",
                "sandbox_id": "sbx-1",
            },
            "sandbox_egress_bytes",
            "sandbox_egress_gb",
            "bytes",
            500_000_000,
        ),
        (
            "emit_trigger_events",
            {
                "org_id": "org-1",
                "events": 7,
                "event_key": "trig-batch-1",
                "trigger_id": "trig-1",
            },
            "trigger_events",
            "trigger_events",
            "event",
            7,
        ),
        (
            "emit_model_passthrough_usd",
            {
                "org_id": "org-1",
                "usd": 0.0425,
                "request_id": "req-pt-1",
                "provider": "example-provider",
                "model": "example-model",
            },
            "model_passthrough_usd",
            "model_passthrough_usd",
            "usd",
            0.0425,
        ),
        (
            "emit_paid_tool_upstream_usd",
            {
                "org_id": "org-1",
                "usd": 0.15,
                "tool_call_id": "tc-1",
                "server_id": "srv-1",
                "tool": "search",
            },
            "paid_tool_upstream_usd",
            "paid_tool_upstream_usd",
            "usd",
            0.15,
        ),
        (
            "emit_real_call_scoring_minutes",
            {"org_id": "org-1", "minutes": 4.75, "call_id": "call-99"},
            "real_call_scoring_minutes",
            "real_call_scoring_minutes",
            "minute",
            4.75,
        ),
    ],
)
def test_v2_producer_helpers_emit_canonical_events(
    monkeypatch,
    fn_name,
    kwargs,
    expected_event_type,
    expected_dimension,
    expected_unit,
    expected_amount,
):
    from ee.usage.services import v2_producers

    emitted: list[object] = []
    monkeypatch.setattr(v2_producers.usage_emitter, "emit", emitted.append)

    fn = getattr(v2_producers, fn_name)
    ev = fn(**kwargs)
    assert ev is not None
    assert len(emitted) == 1
    assert emitted[0] == ev
    assert ev.org_id == "org-1"
    assert ev.event_type == expected_event_type
    assert ev.amount == expected_amount
    assert ev.properties["dimension"] == expected_dimension
    assert ev.properties["unit"] == expected_unit
    _assert_uuidv5(ev.event_id)

    # Replaying identical inputs produces the exact same deterministic UUIDv5.
    replay = fn(**kwargs)
    assert replay is not None
    assert replay.event_id == ev.event_id


def test_v2_producers_gpu_tiers_and_active_only_invariant(monkeypatch):
    from ee.usage.services import v2_producers

    emitted: list[object] = []
    monkeypatch.setattr(v2_producers.usage_emitter, "emit", emitted.append)

    tier_expectations = [
        ("t4", "sandbox_gpu_t4_seconds", "sandbox_gpu_t4_hours"),
        ("l4", "sandbox_gpu_l4_seconds", "sandbox_gpu_l4_hours"),
        ("a10g", "sandbox_gpu_a10g_seconds", "sandbox_gpu_a10g_hours"),
        ("l40s", "sandbox_gpu_l40s_seconds", "sandbox_gpu_l40s_hours"),
        ("a100_40", "sandbox_gpu_a100_40_seconds", "sandbox_gpu_a100_40_hours"),
        ("a100-40gb", "sandbox_gpu_a100_40_seconds", "sandbox_gpu_a100_40_hours"),
        ("a100_80", "sandbox_gpu_a100_80_seconds", "sandbox_gpu_a100_80_hours"),
        ("a100", "sandbox_gpu_a100_80_seconds", "sandbox_gpu_a100_80_hours"),
        ("h100", "sandbox_gpu_h100_seconds", "sandbox_gpu_h100_hours"),
        ("h200", "sandbox_gpu_h200_seconds", "sandbox_gpu_h200_hours"),
        ("b200", "sandbox_gpu_b200_seconds", "sandbox_gpu_b200_hours"),
    ]
    for tier, expected_ev, expected_dim in tier_expectations:
        ev = v2_producers.emit_sandbox_gpu_seconds(
            org_id="org-gpu",
            gpu_tier=tier,
            gpu_seconds=900.0,
            window_id="2026-12-18T02",
            sandbox_id="sbx-gpu-1",
        )
        assert ev is not None
        assert ev.event_type == expected_ev
        assert ev.properties["dimension"] == expected_dim
        assert ev.properties["unit"] == "gpu_second"
        _assert_uuidv5(ev.event_id)

    count_before_guards = len(emitted)
    assert (
        v2_producers.emit_sandbox_gpu_seconds(
            org_id="org-gpu",
            gpu_tier="unknown-gpu",
            gpu_seconds=60.0,
            window_id="2026-12-18T02",
        )
        is None
    )
    for state in v2_producers.NON_BILLABLE_SANDBOX_STATES:
        assert (
            v2_producers.emit_sandbox_gpu_seconds(
                org_id="org-gpu",
                gpu_tier="h100",
                gpu_seconds=600.0,
                window_id="2026-12-18T02",
                status=state,
            )
            is None
        )
    assert len(emitted) == count_before_guards


def test_v2_producers_fail_safe_guards_org_isolation_and_error_containment(monkeypatch):
    from ee.usage.services import v2_producers

    emitted: list[object] = []
    monkeypatch.setattr(v2_producers.usage_emitter, "emit", emitted.append)

    # Empty identifiers, zero/negative/non-finite/bool/fractional-int values never emit.
    assert (
        v2_producers.emit_memory_storage_gb_month(
            org_id="", gb_months=1.0, window_id="w1"
        )
        is None
    )
    assert (
        v2_producers.emit_memory_storage_gb_month(
            org_id="org-1", gb_months=1.0, window_id=""
        )
        is None
    )
    assert (
        v2_producers.emit_memory_storage_gb_month(
            org_id="org-1", gb_months=0.0, window_id="w1"
        )
        is None
    )
    assert (
        v2_producers.emit_memory_storage_gb_month(
            org_id="org-1", gb_months=-1.0, window_id="w1"
        )
        is None
    )
    assert (
        v2_producers.emit_memory_storage_gb_month(
            org_id="org-1", gb_months=float("nan"), window_id="w1"
        )
        is None
    )
    assert (
        v2_producers.emit_memory_storage_gb_month(
            org_id="org-1", gb_months=float("inf"), window_id="w1"
        )
        is None
    )
    assert (
        v2_producers.emit_memory_storage_gb_month(
            org_id="org-1", gb_months=True, window_id="w1"
        )
        is None
    )
    assert (
        v2_producers.emit_trigger_events(org_id="org-1", events=1.5, event_key="k1")
        is None
    )  # type: ignore[arg-type]
    assert (
        v2_producers.emit_setup_helper_run(org_id="org-1", run_id="r1", count=False)
        is None
    )
    assert emitted == []

    # Org isolation & canonical property protection.
    ev_a = v2_producers.emit_memory_storage_gb_month(
        org_id="org-a",
        gb_months=1.0,
        window_id="w1",
        workspace_id="ws-123",
        extra_properties={
            "dimension": "spoofed",
            "unit": "spoofed",
            "product": "spoofed",
            "region": "us",
        },
    )
    ev_b = v2_producers.emit_memory_storage_gb_month(
        org_id="org-b", gb_months=1.0, window_id="w1"
    )
    assert ev_a is not None and ev_b is not None
    assert ev_a.event_id != ev_b.event_id
    assert ev_a.properties["dimension"] == "memory_storage_gb_month"
    assert ev_a.properties["unit"] == "gb_month"
    assert ev_a.properties["product"] == "memory"
    assert ev_a.properties["region"] == "us"
    assert ev_a.properties["workspace_id"] == "ws-123"

    # Emitter exception is contained and never crashes caller.
    def _boom(_event):
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(v2_producers.usage_emitter, "emit", _boom)
    assert (
        v2_producers.emit_kept_files_gb_month(
            org_id="org-a", gb_months=2.0, window_id="w-boom"
        )
        is None
    )


@pytest.mark.django_db
def test_build_v1_ledger_event_ingests_and_deduplicates_once(organization, tmp_path):
    import json

    from ee.usage.models.billing_ledger import UsageEventRecord
    from ee.usage.models.usage import UsageEventLog
    from ee.usage.schemas.event_types import V2BillingEventType
    from ee.usage.services.v2_producers import build_v1_ledger_event

    # Minimal price-free structural catalog fixture covering kept_files + GPU hours.
    catalog_doc = {
        "contract": "price-catalog-v1",
        "catalog_id": "price-catalog.v0",
        "version": 0,
        "status": "unconfirmed",
        "effective_at": None,
        "dimensions": [
            {
                "id": "kept_files_gb_month",
                "product": "platform",
                "native_unit": "gb_month",
                "native_to_display_divisor": 1,
                "settlement_class": {"value": "wallet_then_invoice"},
            },
            {
                "id": "sandbox_gpu_h100_hours",
                "product": "sandboxes",
                "native_unit": "gpu_hour",
                "native_to_display_divisor": 1,
                "settlement_class": {"value": "wallet_then_invoice"},
            },
        ],
        "event_types": [
            {"event_type": "kept_files_gb_month", "dimension": "kept_files_gb_month"},
            {
                "event_type": "sandbox_gpu_h100_seconds",
                "dimension": "sandbox_gpu_h100_hours",
            },
        ],
        "model_pricing": {"markup_bps": {"value": 0}},
    }
    (tmp_path / "price-catalog.v0.json").write_text(
        json.dumps(catalog_doc), encoding="utf-8"
    )

    now = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)
    kept_ev = build_v1_ledger_event(
        event_type=V2BillingEventType.KEPT_FILES_GB_MONTH,
        org_id=str(organization.pk),
        amount=1.25,
        dedup_key="ws-1:2026-12-18T08",
        source_ref="kept-files:ws-1:2026-12-18T08",
        occurred_at=now,
        attributes={"Window-ID": "2026-12-18T08"},
    )
    gpu_ev = build_v1_ledger_event(
        event_type=V2BillingEventType.SANDBOX_GPU_H100_SECONDS,
        org_id=str(organization.pk),
        amount=1800,
        dedup_key="sbx-1:2026-12-18T08",
        source_ref="sandbox:sbx-1:2026-12-18T08",
        occurred_at=now,
    )
    assert kept_ev is not None and gpu_ev is not None
    assert kept_ev["quantity"] == "1.25"
    assert kept_ev["unit"] == "gb_month"
    assert kept_ev["attributes"] == {"window_id": "2026-12-18T08"}
    assert gpu_ev["quantity"] == "0.5"
    assert gpu_ev["unit"] == "gpu_hour"
    _assert_uuidv5(kept_ev["event_id"])
    _assert_uuidv5(gpu_ev["event_id"])

    with with_catalog(directory=tmp_path):
        first_batch = usage_ingest.ingest_events(
            [kept_ev, gpu_ev], in_process_system="fa_platform", received_at=now
        )
        replay_batch = usage_ingest.ingest_events(
            [dict(kept_ev), dict(gpu_ev)],
            in_process_system="fa_platform",
            received_at=now,
        )

    assert [r.status for r in first_batch] == ["accepted", "accepted"]
    assert [r.status for r in replay_batch] == ["duplicate", "duplicate"]
    assert (
        UsageEventLog.objects.filter(
            event_id=usage_ingest.storage_event_id_for_event(kept_ev)
        ).count()
        == 1
    )
    assert (
        UsageEventRecord.objects.filter(
            event_uuid=usage_ingest.storage_event_id_for_event(gpu_ev)
        ).count()
        == 1
    )


@pytest.mark.skipif(
    _cloud_catalog_v1_path() is None,
    reason="price-catalog.v1.json ships only with the private cloud overlay",
)
def test_v2_producer_specs_match_cloud_price_catalog_v1():
    import json

    from ee.usage.services.v2_producers import V2_PRODUCER_SPECS

    catalog_path = _cloud_catalog_v1_path()
    assert catalog_path is not None
    doc = json.loads(catalog_path.read_text(encoding="utf-8"))
    dims_by_id = {d["id"]: d for d in doc["dimensions"]}
    evs_by_type = {e["event_type"]: e for e in doc["event_types"]}

    for ev_type, spec in V2_PRODUCER_SPECS.items():
        assert ev_type.value in evs_by_type, (
            f"{ev_type.value} missing from price-catalog.v1.json"
        )
        cat_ev = evs_by_type[ev_type.value]
        cat_dim = dims_by_id[cat_ev["dimension"]]
        assert spec.dimension == cat_ev["dimension"]
        assert spec.product == cat_dim["product"]
        assert spec.native_unit == cat_ev["native_unit"]
        assert spec.divisor == float(cat_ev["divisor"])

    # Every non-informational dimension in price-catalog.v1.json must be covered
    # by either V2_PRODUCER_SPECS or an existing BillingEventType producer.
    legacy_covered_dimensions = {
        "ai_feature_usd",
        "gateway_cache_hits",
        "simulate_text_tokens",
    }
    covered_dimensions = {
        spec.dimension for spec in V2_PRODUCER_SPECS.values()
    } | legacy_covered_dimensions
    billable_dimensions = {
        d["id"] for d in doc["dimensions"] if d.get("meter") != "informational"
    }
    uncovered = sorted(billable_dimensions - covered_dimensions)
    assert not uncovered, f"Uncovered billable Pricing V2 dimensions: {uncovered}"
