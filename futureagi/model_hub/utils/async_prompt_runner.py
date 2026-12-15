import structlog
from channels.db import database_sync_to_async
from django.db import close_old_connections
from django.utils import timezone

from accounts.models import Organization
from agentic_eval.core_evals.run_prompt.litellm_models import (
    UnavailableModelError,
    unavailable_model_message,
)
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from model_hub._compat import billing_noop as credit_ledger
from model_hub.models.openai_tools import openai_tool_envelope
from model_hub.services.derived_variable_service import (
    extract_derived_variables_from_output,
)
from model_hub.utils.column_utils import is_json_response_format
from tfc.constants.api_calls import APICallTypeChoices

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_api_request
except ImportError:
    log_and_deduct_cost_for_api_request = None

logger = structlog.get_logger(__name__)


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
    from model_hub.views.prompt_template import (
        remove_empty_text_from_messages,
        replace_variables,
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
            (len(values) for values in (execution.variable_names or {}).values()),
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

    try:
        variable_names = execution.variable_names or {}
        max_len = max((len(values) for values in variable_names.values()), default=1)

        if run_index is not None and (run_index < 0 or run_index >= max_len):
            raise ValueError(
                f"run_index {run_index} is out of bounds. Valid range: 0 to {max_len - 1}"
            )

        indices_to_process = [run_index] if run_index is not None else range(max_len)

        responses = (
            list(execution.output)
            if isinstance(execution.output, list)
            else ([execution.output] if execution.output else [])
        )
        value_infos = (
            list(execution.metadata)
            if isinstance(execution.metadata, list)
            else ([execution.metadata] if execution.metadata else [])
        )
        while len(responses) < max_len:
            responses.append(None)
        while len(value_infos) < max_len:
            value_infos.append(None)

        for i in indices_to_process:
            variable_combination = {
                key: values[i] if i < len(values) else None
                for key, values in variable_names.items()
            }
            try:
                prompt_messages = config.get("messages", []).copy()

                # A Jinja part the sandbox does not allow stops this row with
                # a plain message before the model is called; it is not left
                # out silently.
                messages_with_replacement = replace_variables(
                    prompt_messages,
                    variable_combination,
                    config.get("configuration", {}).get("model"),
                    template_format=config.get("configuration", {}).get(
                        "template_format"
                    ),
                    refuse_unsafe=True,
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
                    # One key (OK-E): a managed call is held before dispatch,
                    # settled once when the managed transport claimed it, and
                    # backs off per Retry-After on the contract's retryable
                    # refusals; BYOK gets an inert meter and runs exactly once.
                    meter = await database_sync_to_async(credit_ledger.call_meter)(
                        organization=organization,
                        workspace=workspace,
                        model_name=config.get("configuration", {}).get("model"),
                        purpose=credit_ledger.PURPOSE_PROMPT_PLAYGROUND,
                        source="run_prompt_gen",
                        source_id=template.id,
                        row_id=execution.id if execution else None,
                        call_ref=i,
                    )
                    credit_ledger.require_single_billing_path(
                        meter, log_and_deduct_cost_for_api_request
                    )
                    (
                        (response, value_info),
                        managed_call,
                    ) = await credit_ledger.arun_metered(
                        meter,
                        lambda: run_prompt.litellm_response_async(  # noqa: B023
                            streaming=True,
                            template_id=template.id,
                            version=version_to_run or execution.template_version,
                            index=i,  # noqa: B023
                            max_index=max_len,
                            type="run_prompt",
                        ),
                        messages=messages_with_replacement,
                        max_tokens=config.get("configuration", {}).get("max_tokens"),
                        observe=credit_ledger.observe_value_info,
                    )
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

                        # A managed call emits its event once, after settlement.
                        if (
                            emit is not None
                            and UsageEvent is not None
                            and not meter.is_managed
                        ):
                            emit(
                                UsageEvent(
                                    org_id=str(organization.id),
                                    event_type=APICallTypeChoices.PROMPT_BENCH.value,
                                    properties={
                                        "source": "run_prompt_gen",
                                        "source_id": str(template.id),
                                    },
                                )
                            )
                    except Exception:
                        pass  # Metering failure must not break the action

                    if managed_call is not None:
                        metadata["credit_settlement"] = managed_call.summary()
                        await database_sync_to_async(meter.emit_usage_event)(
                            managed_call,
                            event_type=APICallTypeChoices.PROMPT_BENCH.value,
                            properties={
                                "source": "run_prompt_gen",
                                "source_id": str(template.id),
                            },
                        )

                    responses[i] = response
                    value_infos[i] = value_info.get("metadata")

            except UnavailableModelError as exc:
                logger.warning("prompt_model_unavailable", result_index=i)
                responses[i] = unavailable_model_message(exc.model_name)
            except Exception as e:
                logger.exception(f"Error for index {i}: {e}")
                responses[i] = str(e)
                if credit_ledger.is_managed_refusal(e):
                    # Typed refusal for the recovery UI; never provider text.
                    value_infos[i] = credit_ledger.refusal_cell_info(e)
            else:
                continue

            await ws_manager.send_error_message(
                template_id=str(template.id),
                version=execution.template_version,
                error=responses[i],
                result_index=i,
                num_results=max_len,
                output_format=output_format,
            )

        execution.output = responses
        execution.metadata = value_infos
        execution.is_draft = False
        execution.updated_at = timezone.now()
        await database_sync_to_async(execution.save)(
            update_fields=["output", "is_draft", "updated_at", "metadata"]
        )

        # Extract derived variables from JSON outputs
        response_format = config.get("configuration", {}).get("response_format")

        if is_json_response_format(response_format):
            try:
                # Extract derived variables from the first output
                if responses and responses[0]:
                    derived_vars = await database_sync_to_async(
                        extract_derived_variables_from_output
                    )(responses[0], "output")

                    # Store derived variables in execution metadata
                    if derived_vars.get("is_json"):
                        current_metadata = execution.metadata or [{}]
                        if current_metadata and isinstance(current_metadata, list):
                            if not current_metadata[0]:
                                current_metadata[0] = {}
                            current_metadata[0]["derived_variables"] = {
                                "output": derived_vars
                            }
                            execution.metadata = current_metadata
                            await database_sync_to_async(execution.save)(
                                update_fields=["metadata"]
                            )
            except Exception as e:
                logger.warning(f"Failed to extract derived variables: {e}")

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
        await database_sync_to_async(close_old_connections)()
