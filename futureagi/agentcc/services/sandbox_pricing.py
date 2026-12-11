"""Canonical pricing constants and cost helpers for hosted sandboxes.

Compute is billed per allocated vCPU-second and GiB-second. Egress and
persistent storage carry monthly free allowances before metered billing.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

# Metered USD rates and free allowances
CPU_USD_PER_VCPU_HOUR = Decimal("0.048")
CPU_USD_PER_VCPU_SECOND = Decimal("0.00001333")
RAM_USD_PER_GIB_HOUR = Decimal("0.015")
RAM_USD_PER_GIB_SECOND = Decimal("0.00000417")
EGRESS_USD_PER_GB = Decimal("0.16")
EGRESS_FREE_GB_PER_MONTH = Decimal("1")
STORAGE_USD_PER_GB_MONTH = Decimal("0.13")
STORAGE_FREE_GB = Decimal("5")

# Reference 2 vCPU / 4 GiB container-hour compute rate (2 * 0.048 + 4 * 0.015)
REFERENCE_CONTAINER_VCPUS = Decimal("2")
REFERENCE_CONTAINER_RAM_GIB = Decimal("4")
REFERENCE_CONTAINER_HOUR_USD = Decimal("0.156")


@dataclass(frozen=True)
class HostedSandboxRates:
    """Published metered rates and free allowances for hosted sandboxes."""

    cpu_usd_per_vcpu_hour: Decimal = CPU_USD_PER_VCPU_HOUR
    cpu_usd_per_vcpu_second: Decimal = CPU_USD_PER_VCPU_SECOND
    ram_usd_per_gib_hour: Decimal = RAM_USD_PER_GIB_HOUR
    ram_usd_per_gib_second: Decimal = RAM_USD_PER_GIB_SECOND
    egress_usd_per_gb: Decimal = EGRESS_USD_PER_GB
    egress_free_gb_per_month: Decimal = EGRESS_FREE_GB_PER_MONTH
    storage_usd_per_gb_month: Decimal = STORAGE_USD_PER_GB_MONTH
    storage_free_gb: Decimal = STORAGE_FREE_GB
    reference_container_vcpus: Decimal = REFERENCE_CONTAINER_VCPUS
    reference_container_ram_gib: Decimal = REFERENCE_CONTAINER_RAM_GIB
    reference_container_hour_usd: Decimal = REFERENCE_CONTAINER_HOUR_USD


@dataclass(frozen=True)
class HostedSandboxPlan:
    """Published plan tier for hosted sandboxes."""

    id: str
    display_name: str
    monthly_fee_usd: Decimal
    one_time_credit_usd: Decimal
    monthly_credit_usd: Decimal
    included_usage_usd: Decimal
    max_session_hours: int
    max_session_seconds: int
    max_concurrent_sandboxes: int


@dataclass(frozen=True)
class HostedSandboxCostBreakdown:
    """Per-dimension and total metered USD cost after free allowances."""

    cpu_usd: Decimal
    ram_usd: Decimal
    egress_usd: Decimal
    storage_usd: Decimal
    total_usd: Decimal


HOSTED_SANDBOX_RATES = HostedSandboxRates()

HOSTED_SANDBOX_FREE_PLAN = HostedSandboxPlan(
    id="free",
    display_name="Free",
    monthly_fee_usd=Decimal("0"),
    one_time_credit_usd=Decimal("100"),
    monthly_credit_usd=Decimal("10"),
    included_usage_usd=Decimal("0"),
    max_session_hours=1,
    max_session_seconds=3600,
    max_concurrent_sandboxes=10,
)

HOSTED_SANDBOX_TEAM_PLAN = HostedSandboxPlan(
    id="team",
    display_name="Team",
    monthly_fee_usd=Decimal("99"),
    one_time_credit_usd=Decimal("0"),
    monthly_credit_usd=Decimal("99"),
    included_usage_usd=Decimal("99"),
    max_session_hours=24,
    max_session_seconds=86400,
    max_concurrent_sandboxes=100,
)

HOSTED_SANDBOX_PLANS: tuple[HostedSandboxPlan, ...] = (
    HOSTED_SANDBOX_FREE_PLAN,
    HOSTED_SANDBOX_TEAM_PLAN,
)

HOSTED_SANDBOX_PLANS_BY_ID: dict[str, HostedSandboxPlan] = {
    plan.id: plan for plan in HOSTED_SANDBOX_PLANS
}


def _non_negative_decimal(value: Decimal | int | float | str) -> Decimal:
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if not dec.is_finite() or dec <= 0:
        return Decimal("0")
    return dec


def calculate_compute_cost_usd(
    vcpu_hours: Decimal | int | float | str,
    gib_hours: Decimal | int | float | str,
) -> Decimal:
    """Return metered CPU + RAM cost in USD."""
    cpu = _non_negative_decimal(vcpu_hours) * CPU_USD_PER_VCPU_HOUR
    ram = _non_negative_decimal(gib_hours) * RAM_USD_PER_GIB_HOUR
    return cpu + ram


def calculate_egress_cost_usd(egress_gb: Decimal | int | float | str) -> Decimal:
    """Return metered egress cost in USD after the first 1 GB/month free."""
    billable = _non_negative_decimal(egress_gb) - EGRESS_FREE_GB_PER_MONTH
    if billable <= 0:
        return Decimal("0")
    return billable * EGRESS_USD_PER_GB


def calculate_storage_cost_usd(
    storage_gb_months: Decimal | int | float | str,
) -> Decimal:
    """Return metered persistent storage cost in USD after the first 5 GB free."""
    billable = _non_negative_decimal(storage_gb_months) - STORAGE_FREE_GB
    if billable <= 0:
        return Decimal("0")
    return billable * STORAGE_USD_PER_GB_MONTH


def calculate_hosted_sandbox_usage_cost_usd(
    *,
    vcpu_hours: Decimal | int | float | str = 0,
    gib_hours: Decimal | int | float | str = 0,
    egress_gb: Decimal | int | float | str = 0,
    storage_gb_months: Decimal | int | float | str = 0,
) -> HostedSandboxCostBreakdown:
    """Calculate per-dimension and total hosted sandbox usage cost after allowances."""
    cpu_usd = _non_negative_decimal(vcpu_hours) * CPU_USD_PER_VCPU_HOUR
    ram_usd = _non_negative_decimal(gib_hours) * RAM_USD_PER_GIB_HOUR
    egress_usd = calculate_egress_cost_usd(egress_gb)
    storage_usd = calculate_storage_cost_usd(storage_gb_months)
    return HostedSandboxCostBreakdown(
        cpu_usd=cpu_usd,
        ram_usd=ram_usd,
        egress_usd=egress_usd,
        storage_usd=storage_usd,
        total_usd=cpu_usd + ram_usd + egress_usd + storage_usd,
    )


def hosted_sandbox_pricing_payload() -> dict[str, Any]:
    """Return a JSON-serializable view of published hosted sandbox pricing."""
    return {
        "currency": "USD",
        "rates": {
            "cpu_usd_per_vcpu_hour": str(HOSTED_SANDBOX_RATES.cpu_usd_per_vcpu_hour),
            "cpu_usd_per_vcpu_second": str(
                HOSTED_SANDBOX_RATES.cpu_usd_per_vcpu_second
            ),
            "ram_usd_per_gib_hour": str(HOSTED_SANDBOX_RATES.ram_usd_per_gib_hour),
            "ram_usd_per_gib_second": str(HOSTED_SANDBOX_RATES.ram_usd_per_gib_second),
            "egress_usd_per_gb": str(HOSTED_SANDBOX_RATES.egress_usd_per_gb),
            "egress_free_gb_per_month": str(
                HOSTED_SANDBOX_RATES.egress_free_gb_per_month
            ),
            "storage_usd_per_gb_month": str(
                HOSTED_SANDBOX_RATES.storage_usd_per_gb_month
            ),
            "storage_free_gb": str(HOSTED_SANDBOX_RATES.storage_free_gb),
            "reference_container_hour_usd": str(
                HOSTED_SANDBOX_RATES.reference_container_hour_usd
            ),
        },
        "plans": [
            {
                "id": plan.id,
                "display_name": plan.display_name,
                "monthly_fee_usd": str(plan.monthly_fee_usd),
                "one_time_credit_usd": str(plan.one_time_credit_usd),
                "monthly_credit_usd": str(plan.monthly_credit_usd),
                "included_usage_usd": str(plan.included_usage_usd),
                "max_session_hours": plan.max_session_hours,
                "max_session_seconds": plan.max_session_seconds,
                "max_concurrent_sandboxes": plan.max_concurrent_sandboxes,
            }
            for plan in HOSTED_SANDBOX_PLANS
        ],
    }
