"""Preflight for an RL billing test lane.

Reports the facts an RL billing lane needs before it submits any episode:
the deployment mode, whether cloud billing is active, the supported hosted
models and whether the Simulate callback URL is usable. Each check reads the
same setting or helper that RL admission uses, so a blocker named here is the
one a run would hit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RLBillingPreflightReport:
    deployment_mode: str
    billing_active: bool
    supported_models: tuple[str, ...]
    callback_ready: bool
    callback_url: str
    blockers: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ready(self) -> bool:
        return not self.blockers

    def to_dict(self) -> dict[str, Any]:
        return {
            "deployment_mode": self.deployment_mode,
            "billing_active": self.billing_active,
            "supported_models": list(self.supported_models),
            "callback_ready": self.callback_ready,
            "callback_url": self.callback_url,
            "blockers": list(self.blockers),
            "ready": self.ready,
        }


class RLBillingPreflightError(RuntimeError):
    """Raised when a required RL billing lane prerequisite is missing."""

    def __init__(self, report: RLBillingPreflightReport):
        self.report = report
        super().__init__("RL billing preflight blocked: " + "; ".join(report.blockers))


def run_rl_billing_preflight(
    *, require_ready: bool = False
) -> RLBillingPreflightReport:
    """Inspect deployment mode, billing state, supported models and callback readiness."""
    from simulate.serializers.harness_job import HOSTED_AGENT_MODELS
    from simulate.services.harness_usage import is_cloud_billing_active
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_ingress import public_base_url
    from tfc.ee_gating import is_oss

    billing_active = bool(is_cloud_billing_active())
    if is_oss():
        deployment_mode = "oss"
    else:
        deployment_mode = "cloud" if billing_active else "self_hosted"
    blockers: list[str] = []
    if not billing_active:
        blockers.append(
            f"billing_inactive: cloud billing is off on this {deployment_mode} "
            "deployment, so no RL usage is charged"
        )

    callback_url = ""
    try:
        # The same resolver RL run and evaluation admission call.
        callback_url = public_base_url(None, error_status=503)
    except HostedHarnessError as exc:
        blockers.append(f"{exc.code}: {exc.message}")
    callback_ready = bool(callback_url)

    supported_models = tuple(HOSTED_AGENT_MODELS)
    if not supported_models:
        blockers.append("no_supported_models: no hosted RL model is configured")

    report = RLBillingPreflightReport(
        deployment_mode=deployment_mode,
        billing_active=billing_active,
        supported_models=supported_models,
        callback_ready=callback_ready,
        callback_url=callback_url,
        blockers=tuple(blockers),
    )
    if require_ready and not report.ready:
        raise RLBillingPreflightError(report)
    return report
