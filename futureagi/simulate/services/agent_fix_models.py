"""The improvement engine's model calls, through the platform.

The engine in its sandbox calls an OpenAI-compatible endpoint on its fix's own API with its
fix token. The platform forwards the call to the model gateway with its own key, which never
enters the sandbox, and adds what the call bills the organization (the gateway's cost at the
AI markup) to the fix's spend. Future AGI pays for these calls and bills them as AI credits;
the fix's limit stops them.
"""

import asyncio
import json
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any, TypeVar
from uuid import uuid4, uuid5

import httpx
import structlog
from channels.db import database_sync_to_async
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

_T = TypeVar("_T")

_GATEWAY_LIMITS = httpx.Limits(
    max_connections=500,
    max_keepalive_connections=100,
    keepalive_expiry=60.0,
)
_ASYNC_CLIENTS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, httpx.AsyncClient
] = weakref.WeakKeyDictionary()
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def _gateway_timeout() -> httpx.Timeout:
    return httpx.Timeout(
        connect=10.0,
        write=30.0,
        read=float(settings.AGENT_FIX_MODEL_TIMEOUT_SECONDS),
        pool=10.0,
    )


def _get_async_client() -> httpx.AsyncClient:
    """Return a shared async HTTP client bound to the running event loop."""
    loop = asyncio.get_running_loop()
    client = _ASYNC_CLIENTS.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            limits=_GATEWAY_LIMITS,
            timeout=_gateway_timeout(),
        )
        _ASYNC_CLIENTS[loop] = client
    return client


async def close_async_clients() -> None:
    """Close any cached gateway HTTP client bound to the running event loop."""
    loop = asyncio.get_running_loop()
    client = _ASYNC_CLIENTS.pop(loop, None)
    if client is not None and not client.is_closed:
        await client.aclose()


@dataclass(frozen=True)
class ModelReply:
    status_code: int
    body: bytes
    content_type: str


@dataclass(frozen=True)
class _ReservedCall:
    url: str
    key: str
    model: str
    payload: bytes
    receipt: str
    markup: Decimal


def _pinned_proposer(fix_run: AgentFixRun) -> str | None:
    """The engine model the Epoch was launched with, while it is still on the engine list."""
    chosen = (
        fix_run.request.get("proposer_model")
        if isinstance(fix_run.request, dict)
        else None
    )
    if not isinstance(chosen, str) or not chosen.strip():
        return None
    chosen = chosen.strip()
    return chosen if chosen in settings.AGENT_FIX_ENGINE_MODELS else None


def _reserve_call(fix_run: AgentFixRun, body: bytes) -> _ReservedCall:
    """Validate the request, resolve gateway config, and hold the budget slice."""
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
    if not isinstance(model, str) or model not in settings.AGENT_FIX_ENGINE_MODELS:
        raise HostedHarnessError(
            "fix_model_not_allowed",
            f"the improvement engine may not call {model!r}",
            status_code=403,
        )
    # The engine calls several models (planner, coder, reviewer, and a backup when one
    # loses a call). An Epoch launched with a proposer model sends every one of those
    # calls to that model instead, so the chosen model does all the engine's work and no
    # other provider sees the agent's code. Refusing the other models instead would fail
    # the Epoch. The proposer was checked against the engine list at launch; a list
    # changed since then falls back to the model the engine asked for.
    proposer = _pinned_proposer(fix_run)
    if proposer is not None and proposer != model:
        logger.info(
            "agent_fix_model_routed_to_proposer",
            fix_run=str(fix_run.id),
            requested=model,
            proposer=proposer,
        )
        request["model"] = proposer
        model = proposer
    if isinstance(request, dict) and request.get("stream"):
        raise HostedHarnessError(
            "fix_model_stream_unsupported",
            "the engine's model calls are not streamed",
            status_code=400,
        )
    _, key = platform_model_gateway()
    url = f"{resolve_gateway_internal_url().rstrip('/')}/v1/chat/completions"
    markup = billed_ai_usd(Decimal(1), fix_run.organization_id)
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
    return _ReservedCall(
        url=url,
        key=key,
        model=model,
        payload=payload,
        receipt=receipt,
        markup=markup,
    )


async def _shield_db(func: Callable[..., _T], *args: Any) -> _T:
    """Run a sync DB helper off the loop, protected from caller cancellation."""
    task: asyncio.Task[_T] = asyncio.create_task(
        database_sync_to_async(func, thread_sensitive=False)(*args)
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        _BACKGROUND_TASKS.add(task)

        def _consume_orphan(done: asyncio.Task[_T]) -> None:
            _BACKGROUND_TASKS.discard(done)
            if not done.cancelled() and (exc := done.exception()) is not None:
                logger.error(
                    "agent_fix_model_shielded_db_failed",
                    op=getattr(func, "__name__", repr(func)),
                    exc_info=exc,
                )

        task.add_done_callback(_consume_orphan)
        raise


async def _release_hold(fix_run: AgentFixRun, receipt: str) -> None:
    await _shield_db(_settle, fix_run, receipt, Decimal(0))


async def async_complete(fix_run: AgentFixRun, body: bytes) -> ModelReply:
    """Forward one chat completion for the fix's engine and meter what it cost."""
    reserve_task: asyncio.Task[_ReservedCall] = asyncio.create_task(
        database_sync_to_async(_reserve_call, thread_sensitive=False)(fix_run, body)
    )
    try:
        reserved = await asyncio.shield(reserve_task)
    except asyncio.CancelledError:
        _BACKGROUND_TASKS.add(reserve_task)

        def _cleanup_orphan_reserve(done: asyncio.Task[_ReservedCall]) -> None:
            _BACKGROUND_TASKS.discard(done)
            if done.cancelled():
                return
            if (exc := done.exception()) is not None:
                if isinstance(exc, HostedHarnessError) and 400 <= exc.status_code < 500:
                    return
                logger.warning(
                    "agent_fix_model_orphan_reserve_failed",
                    fix_run=str(fix_run.id),
                    exc_info=exc,
                )
                return
            orphan = done.result()
            release_task: asyncio.Task[Decimal] = asyncio.create_task(
                database_sync_to_async(_settle, thread_sensitive=False)(
                    fix_run, orphan.receipt, Decimal(0)
                )
            )
            _BACKGROUND_TASKS.add(release_task)

            def _finish_release(released: asyncio.Task[Decimal]) -> None:
                _BACKGROUND_TASKS.discard(released)
                if (
                    not released.cancelled()
                    and (rel_exc := released.exception()) is not None
                ):
                    logger.warning(
                        "agent_fix_model_orphan_release_failed",
                        fix_run=str(fix_run.id),
                        exc_info=rel_exc,
                    )

            release_task.add_done_callback(_finish_release)

        reserve_task.add_done_callback(_cleanup_orphan_reserve)
        raise
    started = time.monotonic()
    try:
        client = _get_async_client()
        response = await client.post(
            reserved.url,
            content=reserved.payload,
            headers={
                "Authorization": f"Bearer {reserved.key}",
                "Content-Type": "application/json",
            },
            timeout=_gateway_timeout(),
        )
    except httpx.TransportError as exc:
        # No cost receipt: the platform does not charge the customer.
        await _release_hold(fix_run, reserved.receipt)
        logger.warning("agent_fix_model_gateway_unreachable", fix_run=str(fix_run.id))
        raise HostedHarnessError(
            "fix_model_gateway_unreachable",
            "the model gateway could not be reached",
            status_code=502,
            retryable=True,
        ) from exc
    except asyncio.CancelledError:
        # Client (engine sandbox or proxy) disconnected mid-call. Closing httpx's
        # in-flight request aborts the upstream gateway context, so release the
        # hold immediately without billing an undelivered response.
        elapsed_ms = int((time.monotonic() - started) * 1000)
        logger.warning(
            "agent_fix_model_client_disconnected",
            fix_run=str(fix_run.id),
            model=reserved.model,
            elapsed_ms=elapsed_ms,
        )
        try:
            await _release_hold(fix_run, reserved.receipt)
        except Exception:
            logger.exception(
                "agent_fix_model_disconnect_release_failed",
                fix_run=str(fix_run.id),
            )
        raise
    except GeneratorExit:
        raise
    except BaseException:
        try:
            await _release_hold(fix_run, reserved.receipt)
        except Exception:
            logger.exception(
                "agent_fix_model_error_release_failed",
                fix_run=str(fix_run.id),
            )
        raise
    await _shield_db(
        _meter,
        fix_run,
        reserved.model,
        response.headers,
        reserved.receipt,
        reserved.markup,
    )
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
        # The event is at cost: the usage consumer adds the plan's markup, so it books
        # exactly the charge the budget counted, also when the hold capped it.
        at_cost = charge / markup
        _bill(fix_run, model, usd, at_cost, headers.get("x-agentcc-request-id"))


def _bill(
    fix_run: AgentFixRun,
    model: str,
    usd: Decimal,
    at_cost: Decimal,
    request_id: str | None,
) -> None:
    """Bill one engine call to the organization as AI credits: ``at_cost`` of its
    provider cost ``usd``. The call has already been made and paid for, so a billing
    failure is logged and never fails it: an error here would make the engine retry the
    call and pay for it twice."""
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
                amount=float(at_cost * 100),  # one credit is $0.01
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
