from typing import Any

import structlog
from channels.db import database_sync_to_async
from django.db import close_old_connections

from accounts.models import Organization
from evaluations.usage_step import single_run_event_id
from model_hub.utils.direct_prompt_settlement import (
    direct_job,
    failure_reason,
    run_direct,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.ee_stub import _ee_stub

try:
    from ee.agenthub.prompt_generate_agent.prompt_generate import PromptGenerator
except ImportError:
    PromptGenerator = _ee_stub("PromptGenerator")

logger = structlog.get_logger(__name__)

try:
    from ee.usage.utils.usage_entries import (
        count_text_tokens,
        log_and_deduct_cost_for_api_request,
    )
except ImportError:
    count_text_tokens = None
    log_and_deduct_cost_for_api_request = None


async def generate_prompt_async(
    description,
    generation_id,
    organization_id,
    user_id,
    uid,
    workspace,
    ws_manager,
):
    await database_sync_to_async(close_old_connections)()

    if direct_job(ws_manager) is not None:
        try:
            return await run_direct(
                ws_manager,
                PromptGenerator,
                workspace,
                description,
                description=description,
                generation_id=generation_id,
                organization_id=organization_id,
                user_id=user_id,
                uid=uid,
            )
        finally:
            await database_sync_to_async(close_old_connections)()

    try:
        organization = await database_sync_to_async(Organization.objects.get)(
            id=organization_id
        )
    except Organization.DoesNotExist:
        organization = None

    try:
        try:
            from ee.usage.schemas.event_types import BillingEventType
        except ImportError:
            BillingEventType = None
        try:
            from ee.usage.services.metering import check_usage
        except ImportError:
            check_usage = None

        if check_usage is not None and BillingEventType is not None:
            usage_check = await database_sync_to_async(check_usage)(
                str(organization_id), BillingEventType.AI_PROMPT_CREATION
            )
            if not usage_check.allowed:
                await ws_manager.send_generate_prompt_error_message(
                    generation_id=generation_id,
                    error=usage_check.reason or "Usage limit exceeded",
                )
                return

        from model_hub.utils.prompt_generate_llm import (
            PromptGenerateCredentialsError,
            configure_prompt_generator_llm,
        )

        prompt_generator = PromptGenerator()
        prompt_generator.organization_id = organization_id
        workspace_id = str(workspace.id) if workspace is not None else None
        try:
            await database_sync_to_async(configure_prompt_generator_llm)(
                prompt_generator,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
        except PromptGenerateCredentialsError as exc:
            await ws_manager.send_generate_prompt_error_message(
                generation_id=generation_id,
                error=str(exc),
            )
            return

        # Create a call_log_row for tracking
        call_log_row = None
        config = {
            "input_tokens": (count_text_tokens(description) if count_text_tokens else 0)
        }
        if log_and_deduct_cost_for_api_request is not None:
            call_log_row = await database_sync_to_async(
                log_and_deduct_cost_for_api_request
            )(
                organization,
                APICallTypeChoices.PROMPT_BENCH.value,
                config=config,
                source="run_prompt_gen",
                workspace=workspace,
            )

            if (
                call_log_row is None
                or call_log_row.status != APICallStatusChoices.PROCESSING.value
            ):
                await ws_manager.send_generate_prompt_error_message(
                    generation_id=generation_id,
                    error="Insufficient credits",
                )
                return

        # Run the generate_prompt process with WebSocket manager
        # Use async version when ws_manager is provided (WebSocket context)
        await prompt_generator._generate_prompt_async(
            description=description,
            generation_id=generation_id,
            organization_id=organization_id,
            user_id=user_id,
            uid=uid,
            call_log_row=call_log_row,
            ws_manager=ws_manager,
        )

        # Emit cost-based usage event after generation completes
        try:
            try:
                from ee.usage.schemas.event_types import BillingEventType
            except ImportError:
                BillingEventType = None
            try:
                from ee.usage.schemas.events import UsageEvent
            except ImportError:
                UsageEvent = None
            try:
                from ee.usage.services.config import BillingConfig
            except ImportError:
                BillingConfig = None
            try:
                from ee.usage.services.emitter import emit
            except ImportError:
                emit = None
            try:
                from ee.usage.utils.event_properties import llm_usage_properties
            except ImportError:

                def llm_usage_properties(obj: Any) -> dict[str, int]:
                    return {}

            actual_cost = 0
            if hasattr(prompt_generator, "llm") and prompt_generator.llm:
                actual_cost = getattr(prompt_generator.llm, "cost", {}).get(
                    "total_cost", 0
                )
            if BillingConfig is not None:
                credits = BillingConfig.get().calculate_ai_credits(actual_cost)

            if (
                emit is not None
                and UsageEvent is not None
                and BillingEventType is not None
            ):
                emit(
                    UsageEvent(
                        event_id=single_run_event_id(),
                        org_id=str(organization_id),
                        event_type=BillingEventType.AI_PROMPT_CREATION,
                        amount=credits,
                        properties={
                            "source": "run_prompt_gen",
                            "source_id": str(generation_id),
                            "workspace_id": str(workspace_id or ""),
                            "raw_cost_usd": str(actual_cost),
                            **llm_usage_properties(prompt_generator),
                        },
                    )
                )
        except Exception:
            pass

    except Exception as e:
        logger.exception(f"Error in generate_prompt_async: {e}")
        await ws_manager.send_generate_prompt_error_message(
            generation_id=generation_id, error=failure_reason(e)
        )
    finally:
        await database_sync_to_async(close_old_connections)()
