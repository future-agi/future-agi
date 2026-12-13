"""Unit tests for routing BYOK eval-judge and dataset run-prompt calls via AI Gateway."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler import (
    LLMHandler,
)


class _PolicyRefusalError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def _fake_completion(text: str = "ok"):
    return SimpleNamespace(
        model="openrouter/openai/gpt-4o",
        choices=[
            SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=None))
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


@pytest.mark.unit
def test_llm_routes_gateway_byok_through_gateway_with_org_header():
    llm = LLM.__new__(LLM)
    llm.org_id = "org-123"
    llm.workspace_id = "ws-1"
    llm.provider = "openrouter"
    llm.model_name = "openrouter/openai/gpt-4o"
    llm.api_key = "byok-stored-key"
    fake_client = MagicMock()
    fake_client.chat.completions.create.return_value = _fake_completion("joy")
    llm._gateway_client = fake_client

    with (
        patch.object(llm, "_try_managed_ai_completion", return_value=None),
        patch.object(llm, "_should_route_byok_through_gateway", return_value=True),
        patch.object(
            llm,
            "_build_gateway_request_kwargs",
            side_effect=lambda payload, extra_headers=None: {
                "model": payload["model"],
                "messages": payload["messages"],
                "extra_headers": extra_headers,
            },
        ),
    ):
        resp = llm._try_gateway_completion(
            {
                "model": "openrouter/openai/gpt-4o",
                "messages": [{"role": "user", "content": "hi"}],
            }
        )

    assert resp is not None
    assert resp.choices[0].message.content == "joy"
    call_kwargs = fake_client.chat.completions.create.call_args.kwargs
    assert call_kwargs["extra_headers"] == {"X-Org-Id": "org-123"}


@pytest.mark.unit
def test_llm_propagates_gateway_403_guardrail_refusal_without_fallback():
    llm = LLM.__new__(LLM)
    llm.org_id = "org-123"
    llm.workspace_id = None
    llm.provider = "openrouter"
    llm.model_name = "openrouter/openai/gpt-4o"
    llm.api_key = "byok-stored-key"
    fake_client = MagicMock()
    fake_client.chat.completions.create.side_effect = _PolicyRefusalError(
        403, "Blocked by org guardrail"
    )
    llm._gateway_client = fake_client

    with (
        patch.object(llm, "_try_managed_ai_completion", return_value=None),
        patch.object(llm, "_should_route_byok_through_gateway", return_value=True),
        patch.object(
            llm,
            "_build_gateway_request_kwargs",
            side_effect=lambda payload, extra_headers=None: {
                "model": payload["model"],
                "messages": payload["messages"],
                "extra_headers": extra_headers,
            },
        ),
    ):
        with pytest.raises(_PolicyRefusalError):
            llm._try_gateway_completion(
                {
                    "model": "openrouter/openai/gpt-4o",
                    "messages": [{"role": "user", "content": "deny"}],
                }
            )


@pytest.mark.unit
def test_llm_handler_routes_byok_run_prompt_through_gateway_with_metadata():
    ctx = ModelHandlerContext(
        model="openrouter/openai/gpt-4o",
        messages=[{"role": "user", "content": "hello"}],
        organization_id="org-456",
        workspace_id="ws-9",
        provider="openrouter",
        api_key="byok-stored-key",
        run_type="dataset_run",
        template_id="tpl-7",
        uses_saved_provider_key=True,
    )
    handler = LLMHandler(ctx)
    fake_client = MagicMock()
    fake_client.chat.completions.create.return_value = _fake_completion("from-gateway")

    with patch(
        "ee.usage.services.gateway_llm_client.get_gateway_client",
        return_value=fake_client,
    ):
        resp = handler._try_gateway_completion(
            {"model": "openrouter/openai/gpt-4o", "messages": ctx.messages}
        )

    assert resp.choices[0].message.content == "from-gateway"
    headers = fake_client.chat.completions.create.call_args.kwargs["extra_headers"]
    assert headers["X-Org-Id"] == "org-456"
    assert headers["X-Fi-Source"] == "run_prompt"
    assert headers["X-Fi-Run-Type"] == "dataset_run"
    assert headers["X-Fi-Template-Id"] == "tpl-7"
    assert headers["X-Fi-Workspace-Id"] == "ws-9"


@pytest.mark.unit
def test_llm_handler_propagates_gateway_429_budget_refusal():
    ctx = ModelHandlerContext(
        model="openrouter/openai/gpt-4o",
        messages=[{"role": "user", "content": "hello"}],
        organization_id="org-456",
        provider="openrouter",
        api_key="byok-stored-key",
        uses_saved_provider_key=True,
    )
    handler = LLMHandler(ctx)
    fake_client = MagicMock()
    fake_client.chat.completions.create.side_effect = _PolicyRefusalError(
        429, "Organization budget exceeded"
    )

    with patch(
        "ee.usage.services.gateway_llm_client.get_gateway_client",
        return_value=fake_client,
    ):
        with pytest.raises(_PolicyRefusalError):
            handler._try_gateway_completion(
                {"model": "openrouter/openai/gpt-4o", "messages": ctx.messages}
            )
