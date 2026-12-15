"""Unit tests for canonical hosted sandbox pricing constants and helpers."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from agentcc.services.sandbox_pricing import (
    CPU_USD_PER_VCPU_HOUR,
    CPU_USD_PER_VCPU_SECOND,
    EGRESS_FREE_GB_PER_MONTH,
    EGRESS_USD_PER_GB,
    HOSTED_SANDBOX_FREE_PLAN,
    HOSTED_SANDBOX_PLANS,
    HOSTED_SANDBOX_PLANS_BY_ID,
    HOSTED_SANDBOX_RATES,
    HOSTED_SANDBOX_TEAM_PLAN,
    RAM_USD_PER_GIB_HOUR,
    RAM_USD_PER_GIB_SECOND,
    REFERENCE_CONTAINER_HOUR_USD,
    REFERENCE_CONTAINER_RAM_GIB,
    REFERENCE_CONTAINER_VCPUS,
    STORAGE_FREE_GB,
    STORAGE_USD_PER_GB_MONTH,
    calculate_compute_cost_usd,
    calculate_egress_cost_usd,
    calculate_hosted_sandbox_usage_cost_usd,
    calculate_storage_cost_usd,
    hosted_sandbox_pricing_payload,
)


def test_metered_rates_and_free_allowances():
    assert CPU_USD_PER_VCPU_HOUR == Decimal("0.048")
    assert CPU_USD_PER_VCPU_SECOND == Decimal("0.00001333")
    assert (CPU_USD_PER_VCPU_HOUR / Decimal("3600")).quantize(
        Decimal("0.00000001")
    ) == CPU_USD_PER_VCPU_SECOND

    assert RAM_USD_PER_GIB_HOUR == Decimal("0.015")
    assert RAM_USD_PER_GIB_SECOND == Decimal("0.00000417")
    assert (RAM_USD_PER_GIB_HOUR / Decimal("3600")).quantize(
        Decimal("0.00000001")
    ) == RAM_USD_PER_GIB_SECOND

    assert EGRESS_USD_PER_GB == Decimal("0.16")
    assert EGRESS_FREE_GB_PER_MONTH == Decimal("1")

    assert STORAGE_USD_PER_GB_MONTH == Decimal("0.13")
    assert STORAGE_FREE_GB == Decimal("5")

    assert (
        calculate_compute_cost_usd(
            REFERENCE_CONTAINER_VCPUS, REFERENCE_CONTAINER_RAM_GIB
        )
        == REFERENCE_CONTAINER_HOUR_USD
        == Decimal("0.156")
    )
    assert HOSTED_SANDBOX_RATES.cpu_usd_per_vcpu_hour == Decimal("0.048")
    assert HOSTED_SANDBOX_RATES.ram_usd_per_gib_hour == Decimal("0.015")


def test_free_and_team_plans():
    assert [p.id for p in HOSTED_SANDBOX_PLANS] == ["free", "team"]
    assert HOSTED_SANDBOX_PLANS_BY_ID["free"] is HOSTED_SANDBOX_FREE_PLAN
    assert HOSTED_SANDBOX_PLANS_BY_ID["team"] is HOSTED_SANDBOX_TEAM_PLAN

    assert HOSTED_SANDBOX_FREE_PLAN.monthly_fee_usd == Decimal("0")
    assert HOSTED_SANDBOX_FREE_PLAN.one_time_credit_usd == Decimal("100")
    assert HOSTED_SANDBOX_FREE_PLAN.monthly_credit_usd == Decimal("10")
    assert HOSTED_SANDBOX_FREE_PLAN.max_session_hours == 1
    assert HOSTED_SANDBOX_FREE_PLAN.max_session_seconds == 3600
    assert HOSTED_SANDBOX_FREE_PLAN.max_concurrent_sandboxes == 10

    assert HOSTED_SANDBOX_TEAM_PLAN.monthly_fee_usd == Decimal("99")
    assert HOSTED_SANDBOX_TEAM_PLAN.included_usage_usd == Decimal("99")
    assert HOSTED_SANDBOX_TEAM_PLAN.monthly_credit_usd == Decimal("99")
    assert HOSTED_SANDBOX_TEAM_PLAN.max_session_hours == 24
    assert HOSTED_SANDBOX_TEAM_PLAN.max_session_seconds == 86400
    assert HOSTED_SANDBOX_TEAM_PLAN.max_concurrent_sandboxes == 100


@pytest.mark.parametrize(
    ("egress_gb", "expected"),
    [
        (-5, Decimal("0")),
        (0, Decimal("0")),
        (1, Decimal("0")),
        (Decimal("1.0"), Decimal("0")),
        (Decimal("2.5"), Decimal("0.24")),
        (11, Decimal("1.60")),
    ],
)
def test_egress_free_allowance(egress_gb, expected):
    assert calculate_egress_cost_usd(egress_gb) == expected


@pytest.mark.parametrize(
    ("storage_gb", "expected"),
    [
        (-1, Decimal("0")),
        (0, Decimal("0")),
        (5, Decimal("0")),
        (Decimal("5.0"), Decimal("0")),
        (10, Decimal("0.65")),
        (25, Decimal("2.60")),
    ],
)
def test_storage_free_allowance(storage_gb, expected):
    assert calculate_storage_cost_usd(storage_gb) == expected


def test_usage_cost_reference_workload():
    breakdown = calculate_hosted_sandbox_usage_cost_usd(
        vcpu_hours=2,
        gib_hours=4,
        egress_gb=1,
        storage_gb_months=10,
    )
    assert breakdown.cpu_usd == Decimal("0.096")
    assert breakdown.ram_usd == Decimal("0.060")
    assert breakdown.egress_usd == Decimal("0")
    assert breakdown.storage_usd == Decimal("0.65")
    assert breakdown.total_usd == Decimal("0.806")


def test_payload_and_gateway_catalog_parity():
    payload = hosted_sandbox_pricing_payload()
    assert payload["currency"] == "USD"
    assert payload["rates"]["cpu_usd_per_vcpu_hour"] == "0.048"
    assert payload["rates"]["cpu_usd_per_vcpu_second"] == "0.00001333"
    assert payload["rates"]["ram_usd_per_gib_hour"] == "0.015"
    assert payload["rates"]["ram_usd_per_gib_second"] == "0.00000417"
    assert payload["rates"]["egress_usd_per_gb"] == "0.16"
    assert payload["rates"]["egress_free_gb_per_month"] == "1"
    assert payload["rates"]["storage_usd_per_gb_month"] == "0.13"
    assert payload["rates"]["storage_free_gb"] == "5"
    assert [p["id"] for p in payload["plans"]] == ["free", "team"]

    repo_root = Path(__file__).resolve().parents[3]
    catalog_card_path = (
        repo_root
        / "agentcc-gateway"
        / "catalog"
        / "tools"
        / "sandboxes"
        / "futureagi.json"
    )
    if catalog_card_path.is_file():
        card = json.loads(catalog_card_path.read_text(encoding="utf-8"))
        assert card.get("owner_price_pending", False) is False
        skus = {s["sku"]: Decimal(str(s["usd_per_unit"])) for s in card["skus"]}
        assert skus["futureagi.container_hour"] == REFERENCE_CONTAINER_HOUR_USD
        assert skus["futureagi.vcpu_second"] == CPU_USD_PER_VCPU_SECOND
        assert skus["futureagi.ram_gib_second"] == RAM_USD_PER_GIB_SECOND
        assert skus["futureagi.egress_gb"] == EGRESS_USD_PER_GB
