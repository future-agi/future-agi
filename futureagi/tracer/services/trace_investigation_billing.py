"""Charge a completed Omega investigation through the existing usage emitter."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation

import structlog

from tracer.ee_boundary import (
    emit_trace_investigation_usage,
    price_trace_investigation_usage,
)
from tracer.models.trace_investigation import (
    TraceInvestigationGatewayCall,
    TraceInvestigationReport,
    TraceInvestigationSource,
)

logger = structlog.get_logger(__name__)
_TOTAL_TOLERANCE = Decimal("0.000000001")
_EVENT_PURPOSE = "trace-error-analysis-usage/v1"


def _cost(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def _never_ran(call: dict) -> bool:
    """The provider refused the call for its rate limit. It has no cost to name, and
    the worker's next try is a call of its own."""
    return call.get("cost") is None and call.get("http_status") == 429


def _validated_cost(result: object) -> tuple[Decimal, list[str]] | None:
    if not isinstance(result, dict):
        return None
    accounting = result.get("gateway_accounting")
    usage = result.get("usage")
    if not isinstance(accounting, list) or not isinstance(usage, dict):
        return None
    if isinstance(usage.get("model_calls"), bool) or usage.get("model_calls") != len(
        accounting
    ):
        return None
    costs = []
    models = set()
    refused = False
    for row in accounting:
        if not isinstance(row, dict):
            return None
        if _never_ran(row):
            refused = True
            continue
        cost = _cost(row.get("cost"))
        if cost is None:
            return None
        costs.append(cost)
        model = row.get("model_used")
        if isinstance(model, str) and model:
            models.add(model)
    total = sum(costs, Decimal("0"))
    if refused and usage.get("cost_usd") is None:
        # The worker names no total as soon as one call has no cost.
        return total, sorted(models)
    reported = _cost(usage.get("cost_usd"))
    if reported is None or abs(total - reported) > _TOTAL_TOLERANCE:
        return None
    return total, sorted(models)


def billed_cost(
    raw_cost: Decimal,
    calls: Iterable[TraceInvestigationGatewayCall],
    at: datetime | None = None,
) -> Decimal:
    """``raw_cost``, the gateway's own total for ``calls`` made at ``at`` (None
    is now), at the prices PLATFORM_AI_PRICES_AT keeps."""
    from agentic_eval.core_evals.run_prompt.model_pricing import platform_model_cost

    for call in calls:
        kept = Decimal(str(platform_model_cost(call.model_used, 1, at)))
        raw_cost -= (_cost(call.cost_usd) or Decimal("0")) * (1 - kept)
    return raw_cost


def charge_trace_investigation(report: TraceInvestigationReport) -> None:
    """Emit one tenant-scoped, idempotent usage event after report commit.

    ``traces_scanned`` is the quantity where Error Feed is priced per trace: 1 for a
    completed report that is the trace's report, whatever its cost. A failed attempt,
    and a read that a later attempt has replaced, are no analyzed trace.

    ``amount`` is the quantity on the plans that count AI credits: the cost of every
    attempt that reached the model, and 0 when that cost is not known.

    The shared emitter is fire-and-forget. A Redis failure is logged there, not
    retried here; this matches the existing scanner's billing behavior.
    """
    if report.source != TraceInvestigationSource.OMEGA:
        return
    traces = int(report.execution_status == "completed" and report.is_current)
    calls = list(report.gateway_calls.all())
    validated = _validated_cost(
        {
            "usage": {
                "model_calls": report.model_calls,
                "cost_usd": report.cost_usd,
            },
            "gateway_accounting": [
                {
                    "cost": call.cost_usd,
                    "model_used": call.model_used,
                    "http_status": call.http_status,
                }
                for call in calls
            ],
        }
    )
    if validated is None:
        logger.warning("trace_investigation_cost_unpriced", report_id=str(report.id))
    raw_cost, models = validated or (Decimal("0"), [])
    if raw_cost == 0 and not traces:
        return
    try:
        # The gateway reports today's price; PLATFORM_AI_PRICES_AT may hold ours.
        if raw_cost:
            raw_cost = billed_cost(raw_cost, calls)
        pricing = price_trace_investigation_usage(raw_cost)
        if not pricing.applicable or pricing.credit_amount is None:
            return
        # A cost of 0 is priced at one credit.
        credits = pricing.credit_amount if raw_cost else Decimal("0")
        if raw_cost and (credits <= 0 or not credits.is_finite()):
            logger.warning(
                "trace_investigation_invalid_credit_amount", report_id=str(report.id)
            )
            return
        event_id = uuid.uuid5(report.id, _EVENT_PURPOSE)
        emit_trace_investigation_usage(
            {
                "event_id": str(event_id),
                "org_id": str(report.organization_id),
                "event_type": "trace_error_analysis",
                "amount": float(credits),
                "properties": {
                    "source": "omega_trace_investigation",
                    "source_id": str(report.id),
                    "project_id": str(report.project_id),
                    "workspace_id": str(report.workspace_id or ""),
                    "traces_scanned": traces,
                    "raw_cost_usd": format(raw_cost, "f"),
                    "models_used": ",".join(models),
                },
            }
        )
    except Exception:
        logger.exception("trace_investigation_billing_failed", report_id=str(report.id))
