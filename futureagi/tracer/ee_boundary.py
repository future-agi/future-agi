"""Single EE boundary for tracer-layer scanner utilities.

OSS call sites import from HERE, never from ee.* directly.
Each function is a no-op / passthrough when ee is absent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from tfc.ee_gating import is_oss

if TYPE_CHECKING:
    from tracer.types.eval_cluster_types import ClusterableEvalResult, EvalClusterMeta
    from tracer.types.scan_types import ClusterableIssue

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TraceInvestigationUsagePricing:
    applicable: bool
    credit_amount: Decimal | None
    reason: str


_ee_available: bool
try:
    from ee.agenthub.trace_scanner.compress import (
        attribute_key_moments as _attribute_key_moments,
    )
    from ee.agenthub.trace_scanner.eval_cluster_title import (
        distill_failure_phrases as _distill_failure_phrases,
    )
    from ee.agenthub.trace_scanner.eval_cluster_title import (
        generate_eval_cluster_meta as _generate_eval_cluster_meta,
    )
    from ee.agenthub.trace_scanner.eval_cluster_title import (
        generate_scan_cluster_severity as _generate_scan_cluster_severity,
    )
    from ee.agenthub.trace_scanner.eval_cluster_title import (
        generate_scan_cluster_title as _generate_scan_cluster_title,
    )

    _ee_available = True
except ImportError:
    _ee_available = False


def generate_scan_cluster_severity(category: str, brief: str) -> str | None:
    """Classify user-impact severity for a new scanner cluster's seed issue.
    Returns None on OSS or LLM failure (caller defaults to medium)."""
    if not _ee_available:
        return None
    try:
        return _generate_scan_cluster_severity(category, brief)
    except Exception:
        logger.warning("scan_cluster_severity_llm_failed", exc_info=True)
        return None


def generate_eval_cluster_meta(
    eval_name: str,
    reasoning: str,
) -> EvalClusterMeta | None:
    """LLM-generated title + fix_layer + severity for an eval cluster.
    Returns None on OSS or LLM failure (caller falls back to deterministic title)."""
    if not _ee_available:
        return None
    try:
        return _generate_eval_cluster_meta(eval_name, reasoning)
    except Exception:
        logger.warning("eval_cluster_meta_llm_failed", exc_info=True)
        return None


def generate_scan_cluster_title(briefs: list) -> str | None:
    """One entity-free title describing what a scanner cluster's members share.

    Returns None on OSS, on LLM failure, or when the model declines / produces a
    title that still names a ticker or amount — the caller then keeps its
    deterministic medoid title.
    """
    if not _ee_available:
        return None
    try:
        return _generate_scan_cluster_title(briefs)
    except Exception:
        logger.warning("scan_cluster_title_llm_failed", exc_info=True)
        return None


def distill_eval_failure_phrases(
    results: list[ClusterableEvalResult],
) -> list[ClusterableEvalResult]:
    """Distill verbose eval explanations to canonical failure phrases.
    Mutates each result's .distilled in place. No-op on OSS."""
    if not _ee_available:
        return results
    try:
        phrases = _distill_failure_phrases(
            [(r.eval_name, r.explanation) for r in results]
        )
        for result, phrase in zip(results, phrases, strict=True):
            result.distilled = phrase
    except Exception:
        logger.warning("distill_failure_phrases_failed", exc_info=True)
    return results


def distill_scan_briefs(issues: list[ClusterableIssue]) -> list[ClusterableIssue]:
    """Distill scanner issue briefs to canonical failure phrases.
    Mutates each issue's .distilled in place. No-op on OSS."""
    if not _ee_available:
        return issues
    try:
        phrases = _distill_failure_phrases([(i.category, i.brief) for i in issues])
        for issue, phrase in zip(issues, phrases, strict=True):
            issue.distilled = phrase
    except Exception:
        logger.warning("distill_scan_briefs_failed", exc_info=True)
    return issues


def attribute_key_moments(
    key_moments: list[dict], trace_id: str, project_id: str
) -> list[dict]:
    """Reconstruct span attribution for old scans whose stored key_moments
    predate role attribution. No-op on OSS or when spans are unavailable.

    ``project_id`` scopes the span read to the trace's tenant so the ClickHouse
    primary-key prefix prunes the scan."""
    if not _ee_available:
        return key_moments
    try:
        from tracer.queries.trace_scanner import fetch_trace_data

        traces = fetch_trace_data([trace_id], project_id)
        if not traces:
            return key_moments
        trace_dict = traces[0].to_dict()
        quotes = [
            (km.get("kevinified") or km.get("verbatim") or "") for km in key_moments
        ]
        attribution = _attribute_key_moments(quotes, trace_dict)
        return [
            {**km, **attr} if not km.get("role") else km
            for km, attr in zip(key_moments, attribution, strict=False)
        ]
    except Exception:
        logger.warning("attribute_key_moments_failed", exc_info=True)
        return key_moments


def price_trace_investigation_usage(
    raw_cost_usd: Decimal,
) -> TraceInvestigationUsagePricing:
    """Resolve cloud AI credits without exposing billing internals to tracer."""
    if is_oss():
        return TraceInvestigationUsagePricing(False, None, "billing_unavailable")
    try:
        from ee.usage.deployment import DeploymentMode
        from ee.usage.services.config import BillingConfig
    except ImportError:
        return TraceInvestigationUsagePricing(False, None, "billing_unavailable")

    if not DeploymentMode.is_cloud():
        return TraceInvestigationUsagePricing(False, None, "non_cloud_deployment")
    amount = Decimal(str(BillingConfig.get().calculate_ai_credits(raw_cost_usd)))
    if not amount.is_finite() or amount < 0:
        raise ValueError("billing configuration produced an invalid credit amount")
    return TraceInvestigationUsagePricing(True, amount, "")


def plan_credit_amount(
    org_id: object, credits: Decimal, raw_cost_usd: Decimal
) -> Decimal:
    """What ``org_id``'s plan is billed for an investigation whose usage event
    names ``credits``: a plan from before Pricing V2 pays a markup on top."""
    try:
        from ee.usage.services.plan_credits import billed_credits
    except ImportError:
        return credits
    return Decimal(
        str(
            billed_credits(
                org_id,
                float(credits),
                "trace_error_analysis",
                {"raw_cost_usd": raw_cost_usd},
            )
        )
    )


@dataclass(frozen=True)
class UsageCheck:
    """Billing's answer to a usage check where nothing is billed: allowed."""

    allowed: bool = True
    error_code: str = ""
    reason: str = ""


NOT_BILLED = UsageCheck()


def jev_credits_per_answer(org=None) -> float | None:
    """What one Jev answer costs ``org``'s plan (an organization or its id), in
    credits, or None where its answers aren't billed: without ee's billing, or
    off Cloud. A plan from before Pricing V2 pays its markup on top. On Cloud a
    billing config that fails to load raises, so the caller refuses rather
    than run unchecked."""
    try:
        from ee.jev.metering import credits_per_answer
        from ee.usage.deployment import DeploymentMode
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.services.plan_credits import billed_credits
    except ImportError:
        return None
    if not DeploymentMode.is_cloud():
        return None
    # A few OSS integrations and tests still expose the historical zero-arg
    # helper. Prefer the organization-aware quote, while retaining that API's
    # compatibility when the installed metering helper has not been upgraded.
    try:
        amount = credits_per_answer(org)
    except TypeError:
        amount = credits_per_answer()
    return float(
        billed_credits(
            getattr(org, "id", org), amount, BillingEventType.JEV_EVALUATOR.value
        )
    )


def jev_key_messages() -> frozenset[str]:
    """What a failed Jev answer says when the organization's TypeSafe key is
    missing or TypeSafe rejected it; empty without ee."""
    try:
        from ee.jev.errors import key_messages
    except ImportError:
        return frozenset()
    return key_messages()


def resolve_jev_route(model: str, organization_id: object, workspace_id: object = None):
    """Resolve a native Jev model to BYOK or gateway-managed route.

    On OSS (without ``ee.jev.routing``), falls back directly to the BYOK
    TypeSafe key lookup.
    """
    from types import SimpleNamespace

    try:
        from ee.jev.routing import resolve_jev_route as _resolve
    except ImportError:
        from evaluations.engine.instance import _get_typesafe_api_key

        api_key = _get_typesafe_api_key(
            str(organization_id) if organization_id is not None else None,
            str(workspace_id) if workspace_id is not None else None,
        )
        return SimpleNamespace(
            mode="byok",
            payer="own_provider_key",
            api_key=api_key,
            managed_route=None,
            is_managed=False,
            is_byok=True,
        )
    return _resolve(model, organization_id, workspace_id)


def inspect_jev_route(
    organization_id: object, workspace_id: object = None, *, model: str = "jev-latest"
) -> dict[str, str | None]:
    """Non-raising inspection returning ``{"credential_mode", "payer"}``."""
    try:
        from ee.jev.routing import inspect_jev_route as _inspect
    except ImportError:
        from agentic_eval.core_evals.run_prompt.litellm_models import (
            MissingProviderKeyError,
        )
        from evaluations.engine.instance import _get_typesafe_api_key

        if not organization_id:
            return {"credential_mode": "unavailable", "payer": None}
        try:
            _get_typesafe_api_key(
                str(organization_id),
                str(workspace_id) if workspace_id is not None else None,
            )
            return {"credential_mode": "byok", "payer": "own_provider_key"}
        except (MissingProviderKeyError, Exception):  # noqa: BLE001
            return {"credential_mode": "unavailable", "payer": None}
    route = _inspect(organization_id, workspace_id, model=model)
    return {"credential_mode": route.mode, "payer": route.payer}


def check_managed_jev_wallet(organization_id: object):
    """Cloud preflight wallet check for managed Jev runs, or None off Cloud/OSS."""
    try:
        from ee.jev.routing import check_managed_jev_wallet as _check
    except ImportError:
        return None
    return _check(organization_id)


def check_usage(org_id: str, event_type: str, amount: float):
    """Billing's cap for ``amount`` of ``event_type``, the organization's
    pause budgets included: its CheckResult, or NOT_BILLED where this
    deployment has no billing module. A billing error (its Redis, database
    or config down) raises."""
    try:
        from ee.usage.services.budgets import with_pause_budgets
        from ee.usage.services.metering import check_usage as _check_usage
    except ImportError:
        return NOT_BILLED
    result = _check_usage(org_id, event_type, amount=amount)
    return with_pause_budgets(org_id, result, amount, event_type=event_type)


def check_ingestion_rate(org_id: str):
    """Take one unit of the organization's ingestion rate limit: the
    RateLimitResult, or None where this deployment has no rate limiter.
    Errors from the limiter propagate to the caller."""
    try:
        from ee.usage.services.rate_limiter import RateLimiter
    except ImportError:
        return None
    return RateLimiter.check(org_id, "ingestion")


def emit_trace_investigation_usage(event_payload: dict) -> None:
    """Emit a feed-specific credit event through the existing billing path."""
    if is_oss():
        raise RuntimeError("cloud usage emitter is unavailable")
    try:
        from ee.usage.deployment import DeploymentMode
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.emitter import emit
    except ImportError as error:
        raise RuntimeError("cloud usage emitter is unavailable") from error
    if not DeploymentMode.is_cloud():
        raise RuntimeError("cloud usage emission is not applicable")
    emit(UsageEvent.model_validate(event_payload))


def insights_builtin_engine_version() -> str | None:
    """The version of Insights' built-in engine, or None without ee."""
    try:
        from ee.agenthub.insights.agent import BUILTIN_ENGINE_VERSION
    except ImportError:
        return None
    return BUILTIN_ENGINE_VERSION


def insights_spend_type() -> type | None:
    """Insights' spend tally, the class a step's model cost is added to, or
    None without ee."""
    try:
        from ee.agenthub.insights.llm import Spend
    except ImportError:
        return None
    return Spend


def insights_setup_refusal() -> dict | None:
    """Why no Insights report can run on this install until an administrator
    changes its setup, as a run's first step would fail with it: ``{code,
    message}`` (Future AGI's managed models with no license key), or None
    when a run can start or ee is absent. The agent engine reads on its own
    models, so only the built-in engine's are asked about. Never asks the
    managed service."""
    try:
        from ee.agenthub.insights import agent
        from ee.agenthub.insights.llm import setup_refusal
    except ImportError:
        return None
    if agent.enabled():
        return None
    refused = setup_refusal()
    if refused is None:
        return None
    return {"code": refused.code, "message": str(refused)}
