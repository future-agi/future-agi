"""Scoped provider admission for experiment rows; ordinary calls are unchanged."""

from contextlib import contextmanager
from contextvars import ContextVar

_active_budget = ContextVar("experiment_row_budget", default=None)


@contextmanager
def budget_context(budget):
    token = _active_budget.set(budget)
    try:
        if budget is not None:
            from model_hub.services.experiment_row_budget import check_deadline

            check_deadline(budget)
        yield
    finally:
        _active_budget.reset(token)


def active_budget():
    return _active_budget.get()


TEXT_CHAT_ONLY = "Per-row limits require the text chat executor."
NO_STREAMING = "Per-row limits require a model call that is not streamed."
OWN_KEY_ONLY = "Per-row limits require the row's own provider key."


def refuse_row_limits(budget, message):
    budget._policy_error = message
    raise ValueError(message)


def require_text_chat_route(handler=None, *, custom=False):
    """Refuse, before anything is sent, a row with limits whose model call
    would not go through the bounded text chat completion."""
    budget = active_budget()
    if budget is None:
        return
    if not custom and handler is not None:
        from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler import (
            LLMHandler,
        )

        custom = handler.__class__ is not LLMHandler
    if custom:
        refuse_row_limits(budget, TEXT_CHAT_ONLY)


def _admit(budget, payload):
    from model_hub.services.experiment_row_budget import reserve

    if payload.get("stream"):
        refuse_row_limits(budget, NO_STREAMING)
    try:
        return reserve(budget.id, payload)
    except ValueError as error:
        budget._policy_error = str(error)
        raise


def _close(budget, reservation_id, response):
    from model_hub.services.experiment_row_budget import settle

    try:
        settle(budget.id, reservation_id, response)
    except ValueError as error:
        budget._policy_error = str(error)
        raise


def bounded_call(call, payload):
    """One model call of a row with limits: reserve what it may use, send it
    with its reply capped to what the row has left, then settle its reported
    usage. A call that would go over a limit is not sent; a reply whose usage
    goes over one stops the row (ValueError)."""
    budget = active_budget()
    reservation_id, bounded = _admit(budget, payload)
    response = call(bounded)
    _close(budget, reservation_id, response)
    return response


async def abounded_call(call, payload):
    """``bounded_call`` for an async model call."""
    from asgiref.sync import sync_to_async

    budget = active_budget()
    reservation_id, bounded = await sync_to_async(_admit)(budget, payload)
    response = await call(bounded)
    await sync_to_async(_close)(budget, reservation_id, response)
    return response


def guarded_completion(payload):
    """A row's chat completion; bounded by the active row budget, if any.

    When ``payload`` carries an organization id and an explicit BYOK provider
    key (``organization_id`` / ``org_id`` + ``api_key``), route through the
    organization's AI Gateway using its org-bound platform key so logs,
    budgets, and guardrails apply.
    """
    from typing import Any, cast

    org_id = payload.get("organization_id") or payload.get("org_id")
    raw_api_key = payload.get("api_key")
    if org_id and raw_api_key:
        from agentcc.services.platform_key import (
            build_platform_gateway_headers,
            extract_plain_provider_key,
            get_org_gateway_client,
            is_gateway_policy_refusal,
        )

        # A key for a custom base URL stays on that URL: sent in the header, the
        # gateway would use it at the vendor's own address.
        plain_key = (
            None if payload.get("api_base") else extract_plain_provider_key(raw_api_key)
        )
        client_pair = get_org_gateway_client(org_id, async_client=False)
        if client_pair is not None and plain_key is not None:
            gw_client, _ = client_pair
            headers = build_platform_gateway_headers(
                organization_id=org_id,
                source=str(payload.get("source") or "experiment"),
                workspace_id=payload.get("workspace_id"),
                run_type=payload.get("run_type"),
                template_id=payload.get("template_id"),
                dataset_id=payload.get("dataset_id"),
                run_id=payload.get("run_id"),
                provider_api_key=plain_key,
                provider=payload.get("custom_llm_provider") or payload.get("provider"),
            )
            allowed = (
                "model",
                "messages",
                "temperature",
                "max_tokens",
                "top_p",
                "frequency_penalty",
                "presence_penalty",
                "response_format",
                "tools",
                "tool_choice",
                "reasoning_effort",
            )
            gw_kwargs: dict[str, Any] = {
                k: payload[k]
                for k in allowed
                if k in payload and payload[k] is not None
            }
            existing_extra_body = payload.get("extra_body")
            thinking = payload.get("thinking")
            extra_body: dict[str, Any] = (
                dict(existing_extra_body)
                if isinstance(existing_extra_body, dict)
                else {}
            )
            if thinking is not None:
                extra_body["thinking"] = (
                    dict(thinking) if isinstance(thinking, dict) else thinking
                )
            if extra_body:
                gw_kwargs["extra_body"] = extra_body
            gw_kwargs["extra_headers"] = headers
            try:
                return gw_client.chat.completions.create(**gw_kwargs)
            except Exception as gw_err:
                if is_gateway_policy_refusal(gw_err):
                    raise

    import model_hub.utils.model_endpoints as model_endpoints

    completion = cast(Any, model_endpoints).guarded_completion
    return completion(**{**payload, "drop_params": True})


def _takes_own_key(provider):
    """Whether a key can be saved for ``provider`` under Settings > AI Providers
    (the providers a saved key is accepted for)."""
    from model_hub.models.choices import LiteLlmModelProvider

    return provider in {choice.value for choice in LiteLlmModelProvider}


def prompt_response(run_prompt, experiment, row_id, column_id):
    from agentic_eval.core_evals.run_prompt.litellm_response import (
        USE_NEW_RUNPROMPT_HANDLERS,
    )
    from model_hub.services import credit_ledger_port as credit_ledger
    from model_hub.services.experiment_row_budget import budget_for_prompt

    budget = budget_for_prompt(experiment, row_id, column_id)
    if budget is not None and not USE_NEW_RUNPROMPT_HANDLERS:
        raise ValueError("Per-row limits require the current prompt executor.")
    # One key (OK-E): prompt generation is its own meter, separate from the
    # evaluator's credit events. A managed row is held before dispatch, settled
    # once when the managed transport claimed it, and backs off per Retry-After
    # on the contract's retryable refusals; a BYOK row gets an inert meter and
    # runs exactly once.
    meter = credit_ledger.call_meter(
        organization=experiment.dataset.organization,
        workspace=experiment.dataset.workspace,
        model_name=run_prompt.model,
        purpose=credit_ledger.PURPOSE_EXPERIMENT_PROMPT,
        source="experiment",
        source_id=experiment.id,
        row_id=row_id,
        call_ref=column_id,
    )
    if budget is not None and meter.is_managed:
        # The managed transport must not bypass the existing per-row reserve /
        # settle policy or multiply its uncertain reservations through retries.
        if _takes_own_key(meter.route.provider):
            raise credit_ledger.ManagedRowLimitsUnavailableError()
        # No key can be saved for this model's provider: only an experiment
        # without limits runs it, so the refusal never asks for one.
        raise credit_ledger.ManagedRowLimitsUnsupportedModelError()
    if not getattr(run_prompt, "dataset_id", None) and getattr(
        experiment, "dataset_id", None
    ):
        run_prompt.dataset_id = str(experiment.dataset_id)
    if not getattr(run_prompt, "run_id", None) and getattr(experiment, "id", None):
        run_prompt.run_id = str(experiment.id)
    if not getattr(run_prompt, "source", None):
        run_prompt.source = "experiment"
    with budget_context(budget):
        try:
            (response, info), managed_call = credit_ledger.run_metered(
                meter,
                run_prompt.litellm_response,
                messages=run_prompt.messages,
                max_tokens=run_prompt.max_tokens,
                observe=credit_ledger.observe_value_info,
            )
        except credit_ledger.ManagedCallRefusal:
            # Typed refusals keep their type: terminal ones are ValueError (the
            # row is not retried), retryable ones are not (Temporal retries).
            raise
        except Exception as error:
            if budget is not None:
                # An uncertain admission stays charged; do not multiply it by retries.
                raise ValueError(
                    getattr(budget, "_policy_error", str(error))
                ) from error
            raise
        if budget is not None:
            from model_hub.services.experiment_row_budget import check_deadline

            budget.refresh_from_db()
            check_deadline(budget)
            info = {
                **info,
                "execution_usage": budget.usage,
                "execution_limits": budget.limits,
            }
        if managed_call is not None:
            info = {**info, "credit_settlement": managed_call.summary()}
        return response, info


def run_graph_node(runner, config, inputs, execution_context, graph_execution_id):
    from agentic_eval.core_evals.run_prompt.litellm_response import (
        USE_NEW_RUNPROMPT_HANDLERS,
    )
    from model_hub.services import credit_ledger_port as credit_ledger
    from model_hub.services.experiment_row_budget import (
        budget_for_graph,
        check_deadline,
    )

    budget = budget_for_graph(graph_execution_id)
    if budget is not None and not USE_NEW_RUNPROMPT_HANDLERS:
        raise ValueError("Per-row limits require the current prompt executor.")
    # One key (OK-E): graph nodes are not metered yet. A managed transport that
    # claims a hold inside a node gets a typed disclosure refusal before it
    # dispatches (never an unmetered managed call); BYOK nodes are unchanged.
    with budget_context(budget), credit_ledger.unmetered_surface("agent_graph_node"):
        try:
            result = runner.run(config, inputs, execution_context)
        except Exception as error:
            import model_hub.views.experiment_runner as experiment_runner

            graph_stopped = getattr(experiment_runner, "_GraphStopped", ())

            # Stopped before the step's call was sent: the recorder marks it
            # stopped, never a per-row limit failure.
            if graph_stopped and isinstance(error, graph_stopped):
                raise
            if budget is not None and getattr(budget, "_policy_error", None):
                raise ValueError(budget._policy_error) from error
            raise
        if budget is not None:
            budget.refresh_from_db()
            check_deadline(budget)
        return result
