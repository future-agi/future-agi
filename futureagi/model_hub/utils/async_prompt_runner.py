import asyncio
from contextlib import AsyncExitStack

import structlog
from channels.db import database_sync_to_async
from django.db import close_old_connections, transaction
from django.utils import timezone

from accounts.models import Organization
from agentic_eval.core_evals.run_prompt.litellm_models import (
    UnavailableModelError,
    unavailable_model_message,
)
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from evaluations.usage_step import single_run_event_id
from model_hub.models.openai_tools import openai_tool_envelope
from model_hub.models.run_prompt import PromptVersion
from model_hub.serializers.prompt_template import normalize_prompt_variable_names
from model_hub.services.derived_variable_service import (
    extract_derived_variables_from_output,
)
from model_hub.utils.column_utils import is_json_response_format
from model_hub.utils.prompt_config import resolve_prompt_template_format
from tfc.constants.api_calls import APICallTypeChoices
from tfc.utils.litellm_session import managed_litellm_async_session

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None

logger = structlog.get_logger(__name__)


def _save_execution_results(
    execution,
    responses,
    value_infos,
    *,
    rows,
    max_len,
    prepare_result_slots,
):
    """Save the results of a run on its version.

    ``rows`` lists the row numbers to save; the other saved rows keep their
    values. ``None`` saves every row.
    """
    if rows is not None and isinstance(execution, PromptVersion):
        with transaction.atomic():
            locked = PromptVersion.no_workspace_objects.select_for_update().get(
                pk=execution.pk
            )
            locked_output = prepare_result_slots(locked.output, max_len)
            locked_metadata = prepare_result_slots(locked.metadata, max_len)
            for row in rows:
                locked_output[row] = responses[row]
                locked_metadata[row] = value_infos[row]
            now = timezone.now()
            locked.output = locked_output
            locked.metadata = locked_metadata
            locked.is_draft = False
            locked.updated_at = now
            locked.save(update_fields=["output", "is_draft", "updated_at", "metadata"])
            execution.output = locked_output
            execution.metadata = locked_metadata
            execution.is_draft = False
            execution.updated_at = now
        return

    execution.output = responses
    execution.metadata = value_infos
    execution.is_draft = False
    execution.updated_at = timezone.now()
    execution.save(update_fields=["output", "is_draft", "updated_at", "metadata"])


def _save_derived_variables(execution, derived_vars, *, rows):
    if rows is not None and isinstance(execution, PromptVersion):
        with transaction.atomic():
            locked = PromptVersion.no_workspace_objects.select_for_update().get(
                pk=execution.pk
            )
            current_metadata = (
                list(locked.metadata)
                if isinstance(locked.metadata, list) and locked.metadata
                else [{}]
            )
            if not isinstance(current_metadata[0], dict):
                current_metadata[0] = {}
            else:
                current_metadata[0] = dict(current_metadata[0])
            current_metadata[0]["derived_variables"] = {"output": derived_vars}
            locked.metadata = current_metadata
            locked.save(update_fields=["metadata"])
            execution.metadata = current_metadata
        return

    current_metadata = execution.metadata or [{}]
    if current_metadata and isinstance(current_metadata, list):
        if not current_metadata[0]:
            current_metadata[0] = {}
        current_metadata[0]["derived_variables"] = {"output": derived_vars}
        execution.metadata = current_metadata
        execution.save(update_fields=["metadata"])


async def run_template_async(
    template,
    execution,
    organization_id,
    version_to_run,
    is_run,
    run_index,
    workspace,
    ws_manager,
):
    from model_hub.views import prompt_template
    from model_hub.views.prompt_template import (
        _ensure_prompt_model_available,
        _messages_have_media,
        _prepare_result_slots,
        remove_empty_text_from_messages,
    )

    await database_sync_to_async(close_old_connections)()

    try:
        organization = await database_sync_to_async(Organization.objects.get)(
            id=organization_id
        )
    except Organization.DoesNotExist:
        organization = None

    total_iterations = (
        1
        if run_index is not None
        else max(
            (
                len(values)
                for values in normalize_prompt_variable_names(
                    execution.variable_names
                ).values()
            ),
            default=1,
        )
    )

    # Extract output_format from config, default to "string"
    config = execution.prompt_config_snapshot
    output_format = config.get("configuration", {}).get("output_format", "string")

    await ws_manager.notify_process_started(
        template_id=str(template.id),
        version=version_to_run if version_to_run else execution.template_version,
        execution_id=str(execution.id) if execution else None,
        process_type="run_prompt" if is_run == "prompt" else "run_evaluation",
        total_iterations=total_iterations,
        output_format=output_format,
    )

    session_stack = AsyncExitStack()
    try:
        await session_stack.enter_async_context(managed_litellm_async_session())
        # A stored plain value is one row. Its characters are not: each row is billed.
        variable_names = normalize_prompt_variable_names(execution.variable_names)
        max_len = max((len(values) for values in variable_names.values()), default=1)

        if run_index is not None and (run_index < 0 or run_index >= max_len):
            raise ValueError(
                f"run_index {run_index} is out of bounds. Valid range: 0 to {max_len - 1}"
            )

        indices_to_process = [run_index] if run_index is not None else range(max_len)

        responses = _prepare_result_slots(execution.output, max_len)
        value_infos = _prepare_result_slots(execution.metadata, max_len)
        if run_index is None and max_len:
            # A run of all rows leaves no answer of an earlier, longer run behind.
            del responses[max_len:], value_infos[max_len:]

        run_version = version_to_run or execution.template_version
        finished_rows: list[int] = []
        stopped_row: int | None = None
        partial_response = ""

        for i in indices_to_process:
            variable_combination = {
                key: values[i] if i < len(values) else None
                for key, values in variable_names.items()
            }
            try:
                if ws_manager.stop_seen or await ws_manager.is_streaming_stopped(
                    str(template.id), run_version
                ):
                    stopped_row = i
                    break

                prompt_messages = config.get("messages", []).copy()
                model_name = config.get("configuration", {}).get("model")
                if is_run == "prompt" and _messages_have_media(prompt_messages):
                    await database_sync_to_async(_ensure_prompt_model_available)(
                        model_name,
                        organization_id=organization_id,
                        workspace_id=workspace.id if workspace else None,
                    )

                messages_with_replacement = await asyncio.to_thread(
                    prompt_template.replace_variables,
                    prompt_messages,
                    variable_combination,
                    model_name,
                    template_format=resolve_prompt_template_format(config),
                )
                messages_with_replacement = remove_empty_text_from_messages(
                    messages_with_replacement
                )

                tools_to_send = [
                    openai_tool_envelope(
                        tool.get("name"), tool.get("description"), tool.get("config")
                    )
                    for tool in config.get("configuration", {}).get("tools", [])
                    if tool.get("config")
                ]

                run_prompt = RunPrompt(
                    model=config.get("configuration", {}).get("model"),
                    organization_id=organization_id,
                    messages=messages_with_replacement,
                    temperature=config.get("configuration", {}).get("temperature"),
                    frequency_penalty=config.get("configuration", {}).get(
                        "frequency_penalty"
                    ),
                    presence_penalty=config.get("configuration", {}).get(
                        "presence_penalty"
                    ),
                    max_tokens=config.get("configuration", {}).get("max_tokens"),
                    top_p=config.get("configuration", {}).get("top_p"),
                    response_format=config.get("configuration", {}).get(
                        "response_format"
                    ),
                    tool_choice=config.get("configuration", {}).get("tool_choice"),
                    tools=tools_to_send,
                    output_format=output_format,
                    ws_manager=ws_manager,
                    workspace_id=workspace.id if workspace else None,
                    run_prompt_config=config.get("configuration", {}),
                )

                if is_run == "prompt":
                    response, value_info = await run_prompt.litellm_response_async(
                        streaming=True,
                        template_id=template.id,
                        version=run_version,
                        index=i,
                        max_index=max_len,
                        type="run_prompt",
                    )
                    if ws_manager.stop_seen:
                        # The stop cut this row short, so its text is partial.
                        # The model was called for it: its usage still counts.
                        stopped_row = i
                        partial_response = response
                    metadata = value_info.get("metadata", {})
                    token_config = metadata.get("usage", {})

                    # Wrap the synchronous DB call
                    if log_and_deduct_cost_for_api_request is not None:
                        await database_sync_to_async(
                            log_and_deduct_cost_for_api_request
                        )(
                            organization,
                            APICallTypeChoices.PROMPT_BENCH.value,
                            config=token_config,
                            source="run_prompt_gen",
                            workspace=workspace,
                        )

                    # Dual-write: emit usage event for new billing system
                    try:
                        try:
                            from ee.usage.schemas.events import UsageEvent
                        except ImportError:
                            UsageEvent = None
                        try:
                            from ee.usage.services.emitter import emit
                        except ImportError:
                            emit = None

                        if emit is not None and UsageEvent is not None:
                            emit(
                                UsageEvent(
                                    event_id=single_run_event_id(),
                                    org_id=str(organization.id),
                                    event_type=APICallTypeChoices.PROMPT_BENCH.value,
                                    properties={
                                        "source": "run_prompt_gen",
                                        "source_id": str(template.id),
                                        "workspace_id": str(
                                            getattr(workspace, "id", None) or ""
                                        ),
                                    },
                                )
                            )
                    except Exception:
                        pass  # Metering failure must not break the action

                    if stopped_row is not None:
                        break

                    responses[i] = response
                    value_infos[i] = value_info.get("metadata")

            except UnavailableModelError as exc:
                logger.warning("prompt_model_unavailable", result_index=i)
                responses[i] = unavailable_model_message(exc.model_name)
            except Exception as e:
                logger.exception(f"Error for index {i}: {e}")
                responses[i] = str(e)
            else:
                finished_rows.append(i)
                continue

            if ws_manager.stop_seen:
                stopped_row = i
                break

            finished_rows.append(i)
            await ws_manager.send_error_message(
                template_id=str(template.id),
                version=execution.template_version,
                error=responses[i],
                result_index=i,
                num_results=max_len,
                output_format=output_format,
            )

        # A stopped run saves only the rows it finished. With none finished, the
        # version stays as it was.
        rows: list[int] | None = None
        if stopped_row is not None:
            rows = finished_rows
        elif run_index is not None:
            rows = [run_index]
        has_results = stopped_row is None or bool(finished_rows)

        if has_results:
            await database_sync_to_async(_save_execution_results)(
                execution,
                responses,
                value_infos,
                rows=rows,
                max_len=max_len,
                prepare_result_slots=_prepare_result_slots,
            )

        # Extract derived variables from JSON outputs
        response_format = config.get("configuration", {}).get("response_format")

        if has_results and is_json_response_format(response_format):
            try:
                # Extract derived variables from the first output
                if execution.output and execution.output[0]:
                    derived_vars = await database_sync_to_async(
                        extract_derived_variables_from_output
                    )(execution.output[0], "output")

                    # Store derived variables in execution metadata
                    if derived_vars.get("is_json"):
                        await database_sync_to_async(_save_derived_variables)(
                            execution,
                            derived_vars,
                            rows=rows,
                        )
            except Exception as e:
                logger.warning(f"Failed to extract derived variables: {e}")

        # No row follows the last one to find a stop that arrived during its model
        # call, so read the flag again. The row finished and its result is saved.
        if stopped_row is None and await ws_manager.is_streaming_stopped(
            str(template.id), run_version
        ):
            stopped_row = finished_rows[-1] if finished_rows else 0

        if stopped_row is not None:
            logger.info(
                "prompt_run_stopped",
                template_id=str(template.id),
                version=run_version,
                finished_rows=len(finished_rows),
                total_rows=total_iterations,
            )
            # The last message of a stopped run, in place of all_completed.
            await ws_manager.cleanup_streaming_data(str(template.id), run_version)
            await ws_manager.send_stopped_message(
                template_id=str(template.id),
                version=run_version,
                partial_response=partial_response,
                result_index=stopped_row,
                num_results=max_len,
                output_format=output_format,
            )
            return

        await ws_manager.send_all_completed_message(
            template_id=str(template.id), version=execution.template_version
        )

    except Exception as e:
        logger.exception(f"Error in run_template_async: {e}")
        await ws_manager.send_error_message(
            template_id=str(template.id),
            version=version_to_run or execution.template_version,
            error=str(e),
            result_index=run_index or 0,
            num_results=1,
            output_format=output_format,
        )
    finally:
        await session_stack.aclose()
        await database_sync_to_async(close_old_connections)()
