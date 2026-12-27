"""
A provider that rejects an API key can echo part of that key in its error
text (OpenAI returns a masked "sk-proj-****abcd"). The run-prompt error paths
must classify the failure as an authentication error before logging or
re-raising, and keep the provider's text, and anything derived from it, out
of the log records, the re-raised message and its traceback.
"""

import traceback
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

KEY_FRAGMENT = "sk-proj-****WXYZ"
PROVIDER_TEXT = "Incorrect API key provided"
PROVIDER_MESSAGE = (
    f"{PROVIDER_TEXT}: {KEY_FRAGMENT}. You can find your API key at "
    "https://platform.openai.com/account/api-keys."
)


class RecordingLogger:
    """Records every log call: method name, event string and all kwargs."""

    _METHODS = {"debug", "info", "warning", "error", "exception", "critical"}

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name not in self._METHODS:
            raise AttributeError(name)

        def _log(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return _log

    def text(self):
        return repr(self.calls)


def _assert_text_clean(text):
    assert KEY_FRAGMENT not in text
    assert "WXYZ" not in text
    assert PROVIDER_TEXT not in text


def _assert_no_provider_text(logger):
    assert logger.calls, "expected at least one log record"
    _assert_text_clean(logger.text())
    # A real logger renders the traceback (and so the exception text) for
    # .exception() or exc_info, which a fake never would.
    for method, _args, kwargs in logger.calls:
        assert method != "exception"
        assert not kwargs.get("exc_info")


def _assert_reraised_clean(exc):
    """What a caller logs: str(e), and the traceback logger.exception renders."""
    from agentic_eval.core_evals.run_prompt.error_handler import (
        AUTH_ERROR_USER_MESSAGE,
    )

    assert str(exc) == AUTH_ERROR_USER_MESSAGE
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    rendered = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    _assert_text_clean(rendered)


def _auth_error():
    import litellm

    exc = litellm.AuthenticationError(
        message=PROVIDER_MESSAGE, model="gpt-4o", llm_provider="openai"
    )
    assert KEY_FRAGMENT in str(exc)
    return exc


def _masked_plain_auth_error():
    """A provider error masked by a wrapper bug, with no litellm type."""
    try:
        try:
            raise Exception(PROVIDER_MESSAGE)
        except Exception:
            raise TypeError(  # noqa: B904 - exercises implicit __context__ masking
                "instance exception may not have a separate value"
            )
    except TypeError as exc:
        return exc


def _wrapped_by_try_except(monkeypatch, exc):
    """What litellm_try_except re-raises to the streaming handlers."""
    from agentic_eval.core_evals.run_prompt import error_handler

    monkeypatch.setattr(error_handler, "_logger", RecordingLogger())
    try:
        with error_handler.litellm_try_except():
            raise exc
    except Exception as wrapped:
        assert KEY_FRAGMENT not in str(wrapped)
        return wrapped


def _raw_auth_error(monkeypatch):
    return _auth_error()


def _wrapped_auth_error(monkeypatch):
    return _wrapped_by_try_except(monkeypatch, _auth_error())


@pytest.mark.unit
@pytest.mark.parametrize("make_error", [_auth_error, _masked_plain_auth_error])
def test_handle_api_error_withholds_provider_text_for_rejected_key(make_error):
    from agentic_eval.core_evals.run_prompt.error_handler import (
        AUTH_ERROR_USER_MESSAGE,
        ErrorContext,
        handle_api_error,
    )

    logger = RecordingLogger()
    message = handle_api_error(
        make_error(), logger, ErrorContext(model="gpt-4o", organization_id="org")
    )

    _assert_no_provider_text(logger)
    fields = logger.calls[0][2]
    assert "raw_error" not in fields
    assert fields["model"] == "gpt-4o"
    # Callers log and re-raise the returned message, so it is fixed too.
    assert message == AUTH_ERROR_USER_MESSAGE
    _assert_text_clean(message)


@pytest.mark.unit
def test_handle_api_error_keeps_status_and_provider_for_rejected_key():
    from agentic_eval.core_evals.run_prompt.error_handler import (
        AUTH_ERROR_LOG_MESSAGE,
        handle_api_error,
    )

    logger = RecordingLogger()
    handle_api_error(_auth_error(), logger)

    # The fixed message replaces the provider's text...
    _assert_no_provider_text(logger)
    fields = logger.calls[0][2]
    assert fields["error_message"] == AUTH_ERROR_LOG_MESSAGE
    # ...and the fields needed to debug the failure are still logged.
    assert fields["status_code"] == 401
    assert fields["provider"] == "openai"


@pytest.mark.unit
def test_handle_api_error_withholds_text_for_403_status_only():
    from agentic_eval.core_evals.run_prompt.error_handler import (
        ACCESS_DENIED_USER_MESSAGE,
        handle_api_error,
        is_provider_auth_error,
    )

    class Forbidden(Exception):
        status_code = 403

    logger = RecordingLogger()
    message = handle_api_error(Forbidden(f"Access denied for {KEY_FRAGMENT}"), logger)

    assert KEY_FRAGMENT not in logger.text()
    assert logger.calls[0][2]["status_code"] == 403
    assert message == ACCESS_DENIED_USER_MESSAGE
    # An outer layer passes the fixed text on unchanged.
    reraised = Exception(message)
    assert not is_provider_auth_error(reraised)
    assert handle_api_error(reraised, logger) == message


@pytest.mark.unit
def test_handle_api_error_still_logs_raw_text_for_other_errors():
    import litellm

    from agentic_eval.core_evals.run_prompt.error_handler import handle_api_error

    logger = RecordingLogger()
    message = handle_api_error(
        litellm.BadRequestError(
            message="BedrockException - The provided model identifier is invalid.",
            model="bad-model",
            llm_provider="bedrock",
        ),
        logger,
    )

    fields = logger.calls[0][2]
    assert "The provided model identifier is invalid." in fields["raw_error"]
    assert "The provided model identifier is invalid." in message


@pytest.mark.unit
def test_missing_saved_key_keeps_its_own_message():
    """No provider was called, so the backend's own text is kept as is."""
    from agentic_eval.core_evals.run_prompt.error_handler import (
        handle_api_error,
        is_provider_auth_error,
    )
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )
    from model_hub.utils.custom_model_credentials import (
        API_KEY_REQUIRED,
        CustomModelCredentialError,
    )

    for error in (
        MissingProviderKeyError("openai"),
        CustomModelCredentialError(API_KEY_REQUIRED),
    ):
        assert not is_provider_auth_error(error)
        assert handle_api_error(error, RecordingLogger()) == str(error)


@pytest.mark.unit
def test_fixed_message_is_still_classified_as_auth_error():
    """Outer layers see only the fixed message and must classify it the same."""
    from agentic_eval.core_evals.run_prompt.error_handler import (
        AUTH_ERROR_USER_MESSAGE,
        auth_safe_cause,
        is_provider_auth_error,
    )

    reraised = Exception(AUTH_ERROR_USER_MESSAGE)

    assert is_provider_auth_error(reraised)
    assert auth_safe_cause(reraised) is None
    other = ValueError("Model selection is invalid")
    assert auth_safe_cause(other) is other


@pytest.mark.unit
@pytest.mark.parametrize("make_error", [_auth_error, _masked_plain_auth_error])
def test_litellm_try_except_withholds_provider_text_for_rejected_key(
    monkeypatch, make_error
):
    from agentic_eval.core_evals.run_prompt import error_handler

    logger = RecordingLogger()
    monkeypatch.setattr(error_handler, "_logger", logger)
    seen = []

    with pytest.raises(Exception) as exc_info:
        with error_handler.litellm_try_except(on_error=seen.append):
            raise make_error()

    _assert_no_provider_text(logger)
    _assert_reraised_clean(exc_info.value)
    _assert_text_clean(repr(seen))


def _llm_handler(ws_manager):
    from agentic_eval.core_evals.run_prompt.runprompt_handlers import (
        ModelHandlerContext,
    )
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import (
        LLMHandler,
    )

    handler = LLMHandler(
        ModelHandlerContext(
            model="gpt-4o",
            messages=[{"role": "user", "content": "Say hello"}],
            organization_id=str(uuid4()),
            api_key="test-key",
            provider="openai",
            ws_manager=ws_manager,
            template_id="test-template",
            version="v1",
            result_index=0,
            num_results=1,
        )
    )
    handler.logger = RecordingLogger()
    return handler


@pytest.mark.unit
@pytest.mark.parametrize("make_error", [_raw_auth_error, _wrapped_auth_error])
def test_sync_streaming_error_withholds_provider_text_for_rejected_key(
    monkeypatch, make_error
):
    ws_manager = MagicMock()
    handler = _llm_handler(ws_manager)
    error = make_error(monkeypatch)

    with pytest.raises(Exception) as exc_info:
        handler._handle_streaming_error(ws_manager, error, "", "", -1, 0.0)

    _assert_no_provider_text(handler.logger)
    _assert_reraised_clean(exc_info.value)
    ws_manager.send_error_message.assert_called_once()
    _assert_text_clean(repr(ws_manager.mock_calls))


@pytest.mark.unit
def test_sync_streaming_secondary_failure_logs_no_traceback_for_rejected_key():
    """A cache or buffer failure while handling the error must not log a
    traceback, whose context would be the provider's error."""
    ws_manager = MagicMock()
    ws_manager.set_cached_response.side_effect = RuntimeError("cache down")
    ws_manager.send_running_message.side_effect = RuntimeError("socket down")
    handler = _llm_handler(ws_manager)

    with pytest.raises(Exception) as exc_info:
        try:
            raise _auth_error()
        except Exception as error:
            handler._handle_streaming_error(
                ws_manager, error, "partial", "buffered", -1, 0.0
            )

    _assert_no_provider_text(handler.logger)
    _assert_reraised_clean(exc_info.value)
    assert "cache down" in handler.logger.text()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_async_streaming_error_withholds_provider_text_for_rejected_key():
    ws_manager = MagicMock()
    ws_manager.send_error_message = AsyncMock()
    ws_manager.set_cached_response = AsyncMock(side_effect=RuntimeError("cache down"))
    handler = _llm_handler(ws_manager)

    with pytest.raises(Exception) as exc_info:
        await handler._handle_streaming_error_async(
            ws_manager, _auth_error(), "", "", -1, 0.0
        )

    _assert_no_provider_text(handler.logger)
    _assert_reraised_clean(exc_info.value)
    ws_manager.send_error_message.assert_awaited_once()


def _run_prompt(simple_messages):
    from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt

    return RunPrompt(
        model="gpt-4o",
        messages=simple_messages,
        organization_id="org-id",
        output_format="text",
        temperature=0.7,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=1000,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )


def _patched_key_lookup():
    manager = patch(
        "agentic_eval.core_evals.run_prompt.litellm_response.LiteLLMModelManager"
    )
    return manager


@pytest.mark.unit
@pytest.mark.parametrize("make_error", [_auth_error, _masked_plain_auth_error])
def test_new_runprompt_path_reraises_no_provider_text(
    monkeypatch, simple_messages, make_error
):
    """The message every run-prompt caller logs carries no provider text."""
    from agentic_eval.core_evals.run_prompt import error_handler, litellm_response

    module_logger = RecordingLogger()
    monkeypatch.setattr(litellm_response, "logger", module_logger)
    monkeypatch.setattr(error_handler, "_logger", RecordingLogger())

    class FailingHandler:
        def execute_sync(self, streaming=False):
            raise make_error()

    run_prompt = _run_prompt(simple_messages)

    with (
        _patched_key_lookup() as mock_model_manager,
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.ModelHandlerFactory.create_handler",
            return_value=FailingHandler(),
        ),
    ):
        manager = mock_model_manager.return_value
        manager.get_provider.return_value = "openai"
        manager.get_api_key.return_value = "sk-test"

        with pytest.raises(Exception) as exc_info:
            run_prompt._litellm_response_new()

    _assert_no_provider_text(module_logger)
    _assert_reraised_clean(exc_info.value)


@pytest.mark.unit
def test_old_runprompt_path_reraises_no_provider_text(monkeypatch, simple_messages):
    """The default (old) path: the provider call fails inside
    litellm_try_except and the outer handler re-raises the message."""
    import litellm

    from agentic_eval.core_evals.run_prompt import error_handler, litellm_response

    module_logger = RecordingLogger()
    try_except_logger = RecordingLogger()
    monkeypatch.setattr(litellm_response, "logger", module_logger)
    monkeypatch.setattr(error_handler, "_logger", try_except_logger)
    monkeypatch.setattr(litellm, "completion", MagicMock(side_effect=_auth_error()))

    run_prompt = _run_prompt(simple_messages)

    with (
        _patched_key_lookup() as mock_model_manager,
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.get_model_mode",
            return_value="chat",
        ),
        patch.object(
            litellm_response.RunPrompt,
            "_create_payload",
            return_value={"model": "gpt-4o", "messages": simple_messages},
        ),
    ):
        manager = mock_model_manager.return_value
        manager.get_provider.return_value = "openai"
        manager.get_api_key.return_value = "sk-test"

        with pytest.raises(Exception) as exc_info:
            run_prompt._litellm_response_old()

    litellm.completion.assert_called_once()
    _assert_no_provider_text(try_except_logger)
    _assert_no_provider_text(module_logger)
    _assert_reraised_clean(exc_info.value)
