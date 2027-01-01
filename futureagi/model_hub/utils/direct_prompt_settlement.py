"""Unbound direct prompt jobs. The runner is the only terminal writer.

There is no deadline, Redis handoff or automatic replay in this mode. A lost
commit reply is not permission to emit usage, publish a prompt or rerun work.
"""

import asyncio
import json
from decimal import Decimal, InvalidOperation
from functools import partial
from uuid import UUID, uuid5

import structlog
from channels.db import database_sync_to_async
from django.db import transaction

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from model_hub.utils.prompt_generate_llm import PromptGenerateCredentialsError
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices

logger = structlog.get_logger(__name__)
_EVENT_NAMESPACE = UUID("46e9ea9d-1123-430b-840b-bc966066e075")
# The provider's own words can name an ARN, an account or an internal address.
PROVIDER_REFUSED_MESSAGE = (
    "The AI provider rejected the prompt request. "
    "Please check your provider configuration or try again."
)
_CALL_FIELDS = (
    "ordinal",
    "model",
    "actual_cost",
    "estimated",
    "input_tokens",
    "output_tokens",
    "input_rate",
    "output_rate",
)


def failure_reason(error):
    """The text a user may read about a failed run."""
    if isinstance(error, ProviderRequestRefusalError):
        return PROVIDER_REFUSED_MESSAGE
    return str(error)


def direct_job(manager):
    job = getattr(manager, "direct_job", None)
    return job if getattr(job, "kind", None) in ("generate", "improve") else None


def require_stage(job, text):
    if job is None:
        return
    if job.denied or job.stop_requested:
        raise asyncio.CancelledError
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Prompt stage returned no text")


def _job_uuid(job):
    return UUID(job.job_id.removeprefix(f"{job.kind}_"))


def _source(kind):
    return "run_prompt_gen" if kind == "generate" else "run_prompt_improve"


def _event_type(kind):
    from ee.usage.schemas.event_types import BillingEventType

    return (
        BillingEventType.AI_PROMPT_CREATION
        if kind == "generate"
        else BillingEventType.AI_PROMPT_IMPROVEMENT
    )


class _AdmissionRefused(Exception):
    pass


def _admit(job, organization_id, workspace, input_text):
    from accounts.models import Organization
    from ee.usage.services.metering import check_usage
    from ee.usage.utils.usage_entries import (
        count_text_tokens,
        log_and_deduct_cost_for_api_request,
    )

    check = check_usage(str(organization_id), _event_type(job.kind))
    if not check.allowed:
        raise _AdmissionRefused(check.reason or "Usage limit exceeded")
    organization = Organization.objects.get(pk=organization_id)
    # Insert and bind in the same transaction; a UUID collision rolls it all back.
    with transaction.atomic():
        row = log_and_deduct_cost_for_api_request(
            organization,
            APICallTypeChoices.PROMPT_BENCH.value,
            config={"input_tokens": count_text_tokens(input_text)},
            source=_source(job.kind),
            workspace=workspace,
        )
        if row is not None:
            row.log_id = _job_uuid(job)
            row.save(update_fields=["log_id"])
    if row is None or row.status != APICallStatusChoices.PROCESSING.value:
        raise _AdmissionRefused("Insufficient credits")
    return row


def _money(value):
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("Invalid cost evidence")
    return number


def _total(calls, *, allow_estimate):
    total = Decimal(0)
    try:
        for ordinal, call in enumerate(calls, 1):
            if call.get("ordinal") != ordinal:
                return None
            if call.get("actual_cost") is not None:
                total += _money(call["actual_cost"])
            elif (
                allow_estimate
                and ordinal == len(calls)
                and call.get("estimated") is True
            ):
                for direction in ("input", "output"):
                    tokens = call[f"{direction}_tokens"]
                    if type(tokens) is not int or tokens < 0:
                        return None
                    total += tokens * _money(call[f"{direction}_rate"])
            else:
                return None
    except (KeyError, InvalidOperation, ValueError):
        return None
    return total


def _alert(log_id, outcome):
    logger.error(
        "direct_prompt_billing_reconciliation", log_id=str(log_id), outcome=outcome
    )


def _emit(event):
    from ee.usage.services.emitter import emit

    emit(event)


def _settle(row_id, proposed, job, output_tokens, usage_properties):
    from ee.usage.models.usage import APICallLog
    from ee.usage.schemas.events import UsageEvent
    from ee.usage.services.config import BillingConfig
    from ee.usage.utils.usage_entries import refund_cost_for_api_call

    with transaction.atomic():
        row = APICallLog.objects.select_for_update().get(
            pk=row_id, log_id=_job_uuid(job)
        )
        config = row.config or {}
        if isinstance(config, str):
            config = json.loads(config)
        if row.status != APICallStatusChoices.PROCESSING.value:
            return config.get("outcome"), False

        calls = [{k: c.get(k) for k in _CALL_FIELDS} for c in job.calls]
        total = _total(calls, allow_estimate=proposed == "stopped")
        outcome = proposed
        unresolved_done = proposed == "done" and bool(calls) and total is None
        if proposed == "stopped" and total is None:
            outcome = "stopped_unresolved"
        elif unresolved_done:
            outcome = "failed"
        config.update(outcome=outcome, calls=calls)
        success = outcome == "done" or (outcome == "stopped" and bool(total))
        if outcome == "done":
            config["output_tokens"] = output_tokens
        if success and calls and total is not None:
            event = UsageEvent(
                event_id=str(uuid5(_EVENT_NAMESPACE, f"{job.kind}:{row.log_id}")),
                org_id=str(row.organization_id),
                event_type=_event_type(job.kind),
                amount=BillingConfig.get().calculate_ai_credits(total),
                properties={
                    **usage_properties,
                    "source": row.source,
                    "source_id": job.job_id,
                    "workspace_id": str(row.workspace_id or ""),
                    "raw_cost_usd": str(total),
                },
            )
            config["usage_event"] = event.model_dump(mode="json")
            transaction.on_commit(partial(_emit, event), robust=True)
        elif outcome in ("stopped_unresolved", "done") or unresolved_done:
            transaction.on_commit(
                partial(
                    _alert,
                    row.log_id,
                    "done_unresolved" if unresolved_done else outcome,
                )
            )
        if not success and row.deducted_cost > 0:
            if refund_cost_for_api_call(row) is None:
                raise RuntimeError("Direct prompt deduction was not refunded")
        row.config = json.dumps(config, default=str)
        row.status = (
            APICallStatusChoices.SUCCESS if success else APICallStatusChoices.ERROR
        ).value
        row.save(update_fields=["config", "status"])
    return outcome, True


def _track_completion(kind, user_id, uid, cost):
    # Preserve direct Generate/Improve analytics, but not as a terminal writer.
    from accounts.models import User
    from analytics.utils import (
        MixpanelEvents,
        get_mixpanel_properties,
        track_mixpanel_event,
    )

    user = User.objects.filter(pk=user_id).first() if user_id else None
    properties = get_mixpanel_properties(user=user, uid=uid, cost=float(cost or 0))
    event = (
        MixpanelEvents.SDK_PROMPT_GENERATED
        if kind == "generate"
        else MixpanelEvents.SDK_PROMPT_IMPROVED
    )
    track_mixpanel_event(event.value, properties)


async def _report_error(manager, job, error):
    """Give the manager the reason it shows in the single failed frame.

    Never raises: the caller still has to settle the run and refund it.
    """
    sender = getattr(manager, f"send_{job.kind}_prompt_error_message")
    key = "generation_id" if job.kind == "generate" else "improve_id"
    try:
        await sender(**{key: job.job_id, "error": error})
    except asyncio.CancelledError:
        # A concurrent denial/stop still goes through the same decision.
        pass
    except Exception as send_error:  # noqa: BLE001
        logger.warning(
            "direct_prompt_error_report_failed",
            job_id=job.job_id,
            error_type=type(send_error).__name__,
        )


async def run_direct(manager, generator_factory, workspace, input_text, **kwargs):
    job = manager.direct_job
    if job.outcome is not None or getattr(job, "runner_started", False):
        return
    job.runner_started = True
    row = generator = prompt = None
    output_tokens = None
    proposed = "failed"
    properties = {}
    try:
        from ee.usage.utils.event_properties import llm_usage_properties
        from ee.usage.utils.usage_entries import count_text_tokens

        row = await database_sync_to_async(_admit)(
            job, kwargs["organization_id"], workspace, input_text
        )
        if not (job.denied or job.stop_requested):
            await manager.announce_started()
        if not (job.denied or job.stop_requested):
            generator = generator_factory()
            generator.organization_id = kwargs["organization_id"]
            if hasattr(generator, "_config") and hasattr(generator, "llm"):
                from model_hub.utils.prompt_generate_llm import (
                    configure_prompt_generator_llm,
                )

                workspace_id = str(workspace.id) if workspace is not None else None
                await database_sync_to_async(configure_prompt_generator_llm)(
                    generator,
                    organization_id=kwargs["organization_id"],
                    workspace_id=workspace_id,
                )
            stage = getattr(generator, f"_{job.kind}_prompt_async")
            prompt = await stage(call_log_row=row, ws_manager=manager, **kwargs)
            require_stage(job, prompt)
            if not await job.ensure_live(force=True):
                raise asyncio.CancelledError
            output_tokens = count_text_tokens(prompt)
            properties = llm_usage_properties(generator)
            proposed = "done"
    except (_AdmissionRefused, PromptGenerateCredentialsError) as exc:
        await _report_error(manager, job, str(exc))
    except ProviderRequestRefusalError as exc:
        logger.warning(
            "direct_prompt_provider_refused",
            job_id=job.job_id,
            status_code=exc.status_code,
        )
        await _report_error(manager, job, failure_reason(exc))
    except asyncio.CancelledError:
        # The provider unwinds (and snapshots the interrupted call) first.
        pass
    except Exception:
        logger.exception("direct_prompt_run_failed", job_id=job.job_id)

    # runner_started admits one terminal writer; stops only mark intent.
    # No await between observing the connection flags and reserving this result.
    # A stop accepted before this point wins, even after the last provider chunk.
    proposed = "stopped" if job.stop_requested else "denied" if job.denied else proposed
    job.outcome = "settling"  # Internal reservation, never a wire outcome.
    try:
        outcome, fresh = (
            (proposed, True)
            if row is None
            else await database_sync_to_async(_settle)(
                row.pk,
                proposed,
                job,
                output_tokens,
                properties,
            )
        )
    except Exception:
        job.outcome = "settlement_unknown"
        logger.exception("direct_prompt_settlement_unknown", log_id=str(_job_uuid(job)))
        await manager.notify_outcome_unavailable()
        return
    job.outcome = outcome
    if not fresh:
        return
    text = (
        prompt
        if outcome == "done"
        else getattr(job, "partial_text", None)
        if outcome == "stopped"
        else None
    )
    await manager.publish_terminal(outcome, prompt=text)
    if outcome == "done" and kwargs.get("uid") and row is not None:
        try:
            await database_sync_to_async(_track_completion)(
                job.kind,
                kwargs.get("user_id"),
                kwargs["uid"],
                row.cost,
            )
        except Exception:
            logger.exception("direct_prompt_analytics_failed", job_id=job.job_id)
