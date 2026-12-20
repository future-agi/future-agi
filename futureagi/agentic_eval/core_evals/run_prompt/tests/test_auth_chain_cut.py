"""Chain-cut tests for run-prompt provider authentication re-raise sites."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from litellm.exceptions import AuthenticationError

from agentic_eval.core_evals.run_prompt.litellm_response import (
    ProviderKeyRejectedError,
    RunPrompt,
)
from agentic_eval.core_evals.run_prompt.other_services.manager import (
    wrap_handler_with_error_handling,
)

RAW_SECRET_MARKER = "sk-provider-raw-token-987654321"


def _auth_error() -> AuthenticationError:
    return AuthenticationError(
        message=f"Incorrect API key provided: {RAW_SECRET_MARKER}",
        llm_provider="openai",
        model="gpt-4o",
    )


def _make_run_prompt() -> RunPrompt:
    return RunPrompt(
        model="gpt-4o",
        messages=[{"role": "user", "content": "hi"}],
        organization_id="org-1",
        workspace_id="ws-1",
        output_format="text",
        temperature=0.0,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=100,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )


def test_other_services_wrapper_cuts_chain_on_provider_auth_error():
    def failing_handler(run_prompt_instance, start_time, api_key, *args, **kwargs):
        raise _auth_error()

    wrapped = wrap_handler_with_error_handling(failing_handler, "openai")
    stub = SimpleNamespace(
        model="gpt-4o",
        temperature=0.0,
        max_tokens=100,
        output_format=None,
        organization_id="org-1",
        workspace_id="ws-1",
    )

    with (
        patch(
            "agentic_eval.core_evals.run_prompt.other_services.manager.handle_api_error",
            return_value="Authentication failed.",
        ),
        pytest.raises(Exception) as exc_info,
    ):
        wrapped(stub, 0.0, "caller-key")

    exc = exc_info.value
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    assert RAW_SECRET_MARKER not in str(exc)


@pytest.mark.asyncio
async def test_async_old_path_cuts_chain_on_provider_auth_error():
    run_prompt = _make_run_prompt()

    with (
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.LiteLLMModelManager"
        ) as mock_mgr,
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.handle_api_error",
            return_value="Authentication failed.",
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.get_model_mode",
            side_effect=_auth_error(),
        ),
    ):
        mgr = mock_mgr.return_value
        mgr.get_provider.return_value = "openai"
        mgr.get_api_key.return_value = "caller-key"

        with pytest.raises(Exception) as exc_info:
            await run_prompt._litellm_response_async_old()

    exc = exc_info.value
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    assert RAW_SECRET_MARKER not in str(exc)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_key_entry", [True, False])
async def test_async_new_path_cuts_chain_on_provider_auth_error(with_key_entry):
    run_prompt = _make_run_prompt()
    key_entry = MagicMock() if with_key_entry else None
    fake_handler = MagicMock()
    fake_handler.execute_async = AsyncMock(side_effect=_auth_error())

    with (
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.LiteLLMModelManager"
        ) as mock_mgr,
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.tracked_key_entry",
            return_value=key_entry,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.is_short_circuited",
            return_value=False,
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.record_auth_failure"
        ) as record_mock,
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.handle_api_error",
            return_value="Authentication failed.",
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.ModelHandlerFactory.create_handler",
            return_value=fake_handler,
        ),
    ):
        mgr = mock_mgr.return_value
        mgr.get_provider.return_value = "openai"
        mgr.get_api_key.return_value = "caller-key"
        mgr.api_key_entry = key_entry

        expected_exc = ProviderKeyRejectedError if with_key_entry else Exception
        with pytest.raises(expected_exc) as exc_info:
            await run_prompt._litellm_response_async_new()

    exc = exc_info.value
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    assert RAW_SECRET_MARKER not in str(exc)
    if with_key_entry:
        record_mock.assert_called_once()
