"""The improvement engine's model calls, through the platform.

The engine in its sandbox calls an OpenAI-compatible endpoint on its fix's own API with its
fix token. The platform forwards the call to the model gateway with its own key, which never
enters the sandbox, and adds what the call bills the organization (the gateway's cost at the
AI markup) to the fix's spend. Future AGI pays for these calls and bills them as AI credits;
the fix's limit stops them.
"""

import json
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from uuid import uuid4, uuid5

import httpx
import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from agentcc.services.gateway_client import resolve_gateway_internal_url
from simulate.models import AgentFixRun
from simulate.selectors.agent_fix import committed_usd, is_outside_attempt
from simulate.services.agent_fix_model_budget import ModelBudgetError, plan
from simulate.services.harness_usage import billed_ai_usd
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import platform_model_gateway
from tfc.ee_gating import is_oss

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ModelReply:
    status_code: int
    body: bytes
    content_type: str


def complete(fix_run: AgentFixRun, body: bytes) -> ModelReply:
    """Forward one chat completion for the fix's engine and meter what it cost."""
    # Checked first: an engine template from before verify mode calls a model here, and
    # must stop. A 401 or 403 would read as the platform stopping it, and relaunch it.
    if is_outside_attempt(fix_run):
        raise HostedHarnessError(
            "fix_verify_only_no_models",
            "this epoch verifies a submitted fix and calls no model",
            status_code=422,
        )
    try:
        request = json.loads(body)
    except ValueError as exc:
        raise HostedHarnessError(
            "fix_model_request_invalid", "the request is not JSON", status_code=400
        ) from exc
    model = request.get("model") if isinstance(request, dict) else None
    if model not in settings.AGENT_FIX_ENGINE_MODELS:
        raise HostedHarnessError(
            "fix_model_not_allowed",
            f"the improvement engine may not call {model!r}",
            status_code=403,
        )
    if request.get("stream"):
        raise HostedHarnessError(
            "fix_model_stream_unsupported",
            "the engine's model calls are not streamed",
            status_code=400,
        )
    _, key = platform_model_gateway()
    url = f"{resolve_gateway_internal_url().rstrip('/')}/v1/chat/completions"
    markup = billed_ai_usd(Decimal(1))
    # Check runs lock this same row when allocating budget. Commit the hold before
    # dispatch; never keep the database lock during the gateway round trip.
    with transaction.atomic():
        fresh = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        if fresh.state != AgentFixRun.State.RUNNING:
            raise HostedHarnessError(
                "fix_run_not_running", f"the fix is {fresh.state}", status_code=409
            )
        holds = _live_holds(fresh)
        available = Decimal(str(fresh.request["budget_usd"])) - committed_usd(
            fresh, model_held_usd=_held_total(holds)
        )
        try:
            bounded, hold = plan(request, available, markup)
        except ModelBudgetError as exc:
            raise HostedHarnessError(
                exc.code, str(exc), status_code=exc.status_code
            ) from exc
        payload = json.dumps(bounded).encode()
        receipt = str(uuid4())
        expiry = timezone.now() + timedelta(
            seconds=settings.AGENT_FIX_MODEL_TIMEOUT_SECONDS + 60
        )
        holds[receipt] = {"amount": str(hold), "expires_at": expiry.isoformat()}
        _set_holds(fresh, holds)
        fresh.save(update_fields=["engine_notes", "updated_at"])
    try:
        response = httpx.post(
            url,
            content=payload,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            timeout=settings.AGENT_FIX_MODEL_TIMEOUT_SECONDS,
        )
    except httpx.TransportError as exc:
        # No cost receipt: the platform does not charge the customer.
        _settle(fix_run, receipt, Decimal(0))
        logger.warning("agent_fix_model_gateway_unreachable", fix_run=str(fix_run.id))
        raise HostedHarnessError(
            "fix_model_gateway_unreachable",
            "the model gateway could not be reached",
            status_code=502,
            retryable=True,
        ) from exc
    _meter(fix_run, model, response.headers, receipt, markup)
    return ModelReply(
        status_code=response.status_code,
        body=response.content,
        content_type=response.headers.get("content-type", "application/json"),
    )


def _live_holds(locked: AgentFixRun) -> dict[str, dict[str, str]]:
    # All expiries are serialized in UTC by admission.
    now = timezone.now().isoformat()
    return {
        receipt: entry
        for receipt, entry in (locked.engine_notes or {}).get("model_holds", {}).items()
        if entry["expires_at"] > now
    }


def _held_total(holds: dict[str, dict[str, str]]) -> Decimal:
    return sum((Decimal(entry["amount"]) for entry in holds.values()), Decimal(0))


def _set_holds(locked: AgentFixRun, holds: dict[str, dict[str, str]]) -> None:
    notes = dict(locked.engine_notes or {})
    if holds:
        notes["model_holds"] = holds
        notes["model_held_usd"] = str(_held_total(holds))
        notes["model_hold_latest_expiry"] = max(
            entry["expires_at"] for entry in holds.values()
        )
    else:
        for key in ("model_holds", "model_held_usd", "model_hold_latest_expiry"):
            notes.pop(key, None)
    locked.engine_notes = notes or None


def _settle(fix_run: AgentFixRun, receipt: str, requested: Decimal) -> Decimal:
    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        holds = _live_holds(locked)
        entry = holds.pop(receipt, None)
        _set_holds(locked, holds)
        if entry is None:
            locked.save(update_fields=["engine_notes", "updated_at"])
            return Decimal(0)
        charge = min(requested, Decimal(entry["amount"]))
        # Round the cumulative bill up to the column's precision, not each call.
        # Otherwise many small calls either create phantom room or exhaust the
        # customer's limit early. The carry is never itself billed.
        notes = dict(locked.engine_notes or {})
        exact = (
            locked.spent_usd - Decimal(notes.pop("model_rounding_usd", "0")) + charge
        )
        locked.spent_usd = exact.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)
        if carry := locked.spent_usd - exact:
            notes["model_rounding_usd"] = str(carry)
        locked.engine_notes = notes or None
        locked.save(update_fields=["spent_usd", "engine_notes", "updated_at"])
        return charge


def _meter(
    fix_run: AgentFixRun,
    model: str,
    headers: httpx.Headers,
    receipt: str,
    markup: Decimal,
) -> None:
    try:
        usd = Decimal(headers.get("x-agentcc-cost") or "0")
        if not usd.is_finite() or usd < 0:
            raise InvalidOperation
    except InvalidOperation:
        logger.warning("agent_fix_model_cost_unreadable", fix_run=str(fix_run.id))
        usd = Decimal(0)
    # Gateway prices (including vendor-reported costs) can change. The platform
    # absorbs any excess rather than billing beyond the authorized amount.
    requested = usd * markup
    charge = _settle(fix_run, receipt, requested)
    if requested > charge:
        logger.warning(
            "agent_fix_model_cost_above_hold", fix_run=str(fix_run.id), model=model
        )
    if charge:
        _bill(fix_run, model, usd, charge, headers.get("x-agentcc-request-id"))


def _bill(
    fix_run: AgentFixRun,
    model: str,
    usd: Decimal,
    charge: Decimal,
    request_id: str | None,
) -> None:
    """Bill one engine call to the organization as AI credits. The call has already been
    made and paid for, so a billing failure is logged and never fails it: an error here
    would make the engine retry the call and pay for it twice."""
    if is_oss():
        return
    try:
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.emitter import emit

        # One event per gateway call, however often it is emitted.
        identity = (
            {"event_id": str(uuid5(fix_run.id, request_id))} if request_id else {}
        )
        emit(
            UsageEvent(
                **identity,
                org_id=str(fix_run.organization_id),
                event_type=BillingEventType.AGENT_FIX,
                amount=float(charge * 100),  # one credit is $0.01 billed
                properties={
                    "source": "agent_fix",
                    "source_id": str(fix_run.id),
                    "fix_run_id": str(fix_run.id),
                    "environment_id": str(fix_run.environment_id),
                    "workspace_id": str(fix_run.workspace_id or ""),
                    "model": model,
                    "raw_cost_usd": str(usd),
                    "gateway_request_id": request_id,
                },
            )
        )
    except Exception:
        logger.exception("agent_fix_billing_emit_failed", fix_run=str(fix_run.id))
