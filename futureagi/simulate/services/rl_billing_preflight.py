"""RL billing lane preflight & capped-episode fixture helpers (OME-2058)."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class RLBillingPreflightReport:
    deployment_mode: str
    billing_enabled: bool
    allowed_models: tuple[str, ...]
    callback_ready: bool
    callback_url: str
    blockers: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ready(self) -> bool:
        return len(self.blockers) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "allowed_models": list(self.allowed_models),
            "blockers": list(self.blockers),
            "ready": self.ready,
        }


class RLBillingPreflightError(RuntimeError):
    """Raised when a required RL billing lane prerequisite is missing."""

    def __init__(self, report: RLBillingPreflightReport):
        self.report = report
        super().__init__("RL billing preflight blocked: " + "; ".join(report.blockers))


def run_rl_billing_preflight(
    *,
    env: dict[str, str] | None = None,
    allowed_models: list[str] | tuple[str, ...] | None = None,
    require_ready: bool = False,
) -> RLBillingPreflightReport:
    """Inspect deployment mode, billing state, allowed models, and callback readiness."""
    source = env if env is not None else os.environ
    cloud_deployment = (source.get("CLOUD_DEPLOYMENT") or "").strip().upper()
    deployment_mode = (
        "cloud" if cloud_deployment and cloud_deployment != "FALSE" else "oss"
    )
    billing_flag = (source.get("BILLING_V2_ENABLED") or "").strip().lower()
    billing_enabled = deployment_mode == "cloud" or billing_flag in ("1", "true", "yes")
    callback_url = (
        source.get("SIMULATE_RL_CALLBACK_URL")
        or source.get("HOSTED_HARNESS_CALLBACK_BASE_URL")
        or ""
    ).strip()
    callback_ready = callback_url.startswith(("http://", "https://"))
    models = tuple(
        m.strip()
        for m in (
            allowed_models
            if allowed_models is not None
            else (source.get("SIMULATE_RL_ALLOWED_MODELS") or "").split(",")
        )
        if str(m).strip()
    )

    blockers: list[str] = []
    if not billing_enabled:
        blockers.append(
            "billing_disabled: workspace billing is off in current deployment mode"
        )
    if not callback_ready:
        blockers.append(
            "callback_unconfigured: SIMULATE_RL_CALLBACK_URL / HOSTED_HARNESS_CALLBACK_BASE_URL is missing"
        )
    if not models:
        blockers.append(
            "no_allowed_models: configure at least one allowed model for RL billing lane"
        )

    report = RLBillingPreflightReport(
        deployment_mode=deployment_mode,
        billing_enabled=billing_enabled,
        allowed_models=models,
        callback_ready=callback_ready,
        callback_url=callback_url,
        blockers=tuple(blockers),
    )
    if require_ready and not report.ready:
        raise RLBillingPreflightError(report)
    return report


def run_capped_rl_episode_fixture(
    *,
    balance_usd: Decimal,
    max_credits: Decimal,
    episode_model_usd: Decimal,
    sandbox_seconds: float,
    vcpu: float = 2.0,
    ram_gib: float = 4.0,
) -> dict[str, Any]:
    """Deterministic billing-on capped episode simulator for CI verification (OME-2058).

    Uses Pricing V2 unified unit (1 credit = $1.00, OME-1975) and active sandbox rates
    ($0.048/vCPU-hr + $0.015/GiB-hr).
    """
    if balance_usd <= Decimal("0"):
        return {
            "admitted": False,
            "reason": "insufficient_credits",
            "status_code": 402,
            "charged_usd": Decimal("0.0000"),
        }
    vcpu_usd = (
        Decimal(str(sandbox_seconds)) * Decimal(str(vcpu)) / Decimal("3600")
    ) * Decimal("0.048")
    ram_usd = (
        Decimal(str(sandbox_seconds)) * Decimal(str(ram_gib)) / Decimal("3600")
    ) * Decimal("0.015")
    total_usd = (episode_model_usd + vcpu_usd + ram_usd).quantize(Decimal("0.0001"))
    if total_usd > max_credits:
        return {
            "admitted": True,
            "stopped_by_cap": True,
            "reason": "max_credits_exceeded",
            "total_usd": total_usd,
            "max_credits_usd": max_credits,
            "remaining_balance_usd": max(Decimal("0"), balance_usd - max_credits),
        }
    if total_usd > balance_usd:
        return {
            "admitted": False,
            "reason": "insufficient_credits",
            "status_code": 402,
            "required_usd": total_usd,
            "balance_usd": balance_usd,
        }
    return {
        "admitted": True,
        "stopped_by_cap": False,
        "total_usd": total_usd,
        "remaining_balance_usd": (balance_usd - total_usd).quantize(Decimal("0.0001")),
        "sandbox_vcpu_seconds": round(sandbox_seconds * vcpu, 4),
        "sandbox_ram_gib_seconds": round(sandbox_seconds * ram_gib, 4),
    }
