"""An empty judge completion is an error, not a reason to switch models."""

import asyncio
import sys
import types
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentic_eval.core.llm.completion_result import EmptyCompletionError


def _make_llm(provider="openai", *, is_judge=True):
    with patch("agentic_eval.core.llm.llm.LLM._init_client"):
        from agentic_eval.core.llm.llm import LLM

        llm = LLM.__new__(LLM)
        llm.is_judge = is_judge
        llm.provider = provider
        llm.model_name = "gpt-4o"
        llm.temperature = 0.7
        llm.max_tokens = 8100
        llm.history = []
        llm.config = {}
        llm.optimizer = False
        llm.api_key = None
        llm.org_id = None
        llm.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}
        llm.token_usage = {
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
        llm._gateway_client = None
        llm.provider_api_keys = {"openai": "test-key"}
        llm.last_finish_reason = None
        return llm


def _empty_response():
    return types.SimpleNamespace(
        choices=[],
        usage=types.SimpleNamespace(
            total_tokens=10, prompt_tokens=5, completion_tokens=5
        ),
    )


def _assert_nothing_billed(llm):
    # A refused verdict records no tokens and no cost.
    assert llm.token_usage == {
        "total_tokens": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
    }
    assert llm.cost == {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}


def _mock_gateway(response):
    mock_gateway = MagicMock()
    mock_gateway.chat.completions.create.return_value = response
    return mock_gateway


def _response_with_contents(contents):
    response = _empty_response()
    response.choices = [
        types.SimpleNamespace(message=types.SimpleNamespace(content=text))
        for text in contents
    ]
    return response


@pytest.mark.parametrize("contents", [[], [None, "unused"], [""], [" \n\t "]])
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_empty_completion_does_not_switch_judges(contents, asynchronous):
    llm = _make_llm()
    model = "gpt-4o-mini"
    messages = [{"role": "user", "content": "grade"}]
    method = llm._get_completion_content
    fallback = "_handle_final_fallback"
    transport = "completion"
    if asynchronous:
        method = llm._get_completion_content_async
        fallback += "_async"
        transport = "acompletion"
    with (
        patch.object(llm, "_requires_managed_transport", return_value=False),
        patch.object(llm, fallback) as other_judge,
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch(
            f"agentic_eval.core.llm.llm.litellm.{transport}",
            new_callable=AsyncMock if asynchronous else MagicMock,
        ) as selected,
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
    ):
        selected.return_value = _response_with_contents(contents)
        with pytest.raises(
            EmptyCompletionError, match="^Empty response from model$"
        ) as exc:
            if asynchronous:
                asyncio.run(method(messages, model=model))
            else:
                method(messages, model=model)
    selected.assert_called_once()
    assert selected.call_args.kwargs["model"] == model
    other_judge.assert_not_called()
    assert exc.value.from_fallback is False
    _assert_nothing_billed(llm)


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_empty_first_fallback_does_not_call_second_fallback(asynchronous):
    from agentic_eval.core.utils.model_config import ModelConfigs

    llm = _make_llm()
    method = llm._handle_final_fallback
    transport = "completion"
    if asynchronous:
        method = llm._handle_final_fallback_async
        transport = "acompletion"
    with patch(
        f"agentic_eval.core.llm.llm.litellm.{transport}",
        new_callable=AsyncMock if asynchronous else MagicMock,
    ) as create:
        create.return_value = _empty_response()
        with pytest.raises(EmptyCompletionError) as exc:
            result = method([], {"messages": []})
            if asynchronous:
                asyncio.run(result)
    create.assert_called_once()
    expected_model = ModelConfigs.VERTEX_GEMINI_3_7_FLASH.model_name
    assert create.call_args.kwargs["model"] == expected_model
    # The empty reply came from a fallback model, not the selected judge.
    assert exc.value.from_fallback is True
    _assert_nothing_billed(llm)


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
def test_empty_second_fallback_is_tagged(asynchronous):
    from agentic_eval.core.utils.model_config import ModelConfigs

    llm = _make_llm()
    vertex = ModelConfigs.VERTEX_GEMINI_3_7_FLASH.model_name
    openai = ModelConfigs.OPENAI_GPT_5_1.model_name
    method = llm._handle_final_fallback
    transport = "completion"
    if asynchronous:
        method = llm._handle_final_fallback_async
        transport = "acompletion"

    def reply(**kwargs):
        if kwargs["model"] == openai:
            return _empty_response()
        raise RuntimeError("fallback unavailable")

    with patch(
        f"agentic_eval.core.llm.llm.litellm.{transport}",
        new_callable=AsyncMock if asynchronous else MagicMock,
    ) as create:
        create.side_effect = reply
        with pytest.raises(EmptyCompletionError) as exc:
            result = method([], {"messages": []})
            if asynchronous:
                asyncio.run(result)
    models = [call.kwargs["model"] for call in create.call_args_list]
    assert models == [vertex, openai]
    assert exc.value.from_fallback is True
    _assert_nothing_billed(llm)


def test_selected_completion_returns_verbatim_content():
    llm = _make_llm()
    text = "  Pass\n"
    cost = {
        "total_cost": 0.5,
        "prompt_cost": 0.2,
        "completion_cost": 0.3,
        "pricing_source": "catalog",
    }
    with (
        patch.object(llm, "_requires_managed_transport", return_value=False),
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch("agentic_eval.core.llm.llm.calculate_total_cost", return_value=cost),
        patch("agentic_eval.core.llm.llm.litellm.completion") as selected,
    ):
        selected.return_value = _response_with_contents([text])
        assert llm._get_completion_content([]) == text
    selected.assert_called_once()
    assert selected.call_args.kwargs["model"] == llm.model_name
    # An accepted verdict is still billed.
    assert llm.token_usage["total_tokens"] == 10
    assert llm.token_usage["prompt_tokens"] == 5
    assert llm.token_usage["completion_tokens"] == 5
    assert llm.cost["total_cost"] == 0.5


def test_generation_returns_whitespace_reply_unchanged():
    llm = _make_llm(is_judge=False)
    text = " \n\t "
    with (
        patch.object(llm, "_requires_managed_transport", return_value=False),
        patch.object(llm, "_handle_final_fallback") as fallback,
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch("agentic_eval.core.llm.llm.litellm.completion") as selected,
    ):
        selected.return_value = _response_with_contents([text])
        assert llm._get_completion_content([]) == text
    selected.assert_called_once()
    fallback.assert_not_called()


@pytest.mark.parametrize("judge", [False, True], ids=["generation", "judge"])
def test_whitespace_stream_is_empty_only_for_judges(judge):
    llm = _make_llm(is_judge=judge)
    statuses = []

    def record_status(organization_id, message, **kwargs):
        statuses.append(message["streaming_status"])

    delta = types.SimpleNamespace(content=" \n ")
    stream = [types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])]
    with (
        patch.object(llm, "_requires_managed_transport", return_value=False),
        patch.object(llm, "_handle_final_fallback") as fallback,
        patch("agentic_eval.core.llm.llm.call_websocket", side_effect=record_status),
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch("agentic_eval.core.llm.llm.litellm.completion", return_value=stream),
    ):
        if judge:
            with pytest.raises(EmptyCompletionError):
                llm._get_completion_content([], streaming=True)
        else:
            assert llm._get_completion_content([], streaming=True) == " \n "
    fallback.assert_not_called()
    assert statuses == ["started", "running", "error" if judge else "completed"]


@pytest.mark.parametrize("chunks", [[], [None], ["Pass", None]])
@pytest.mark.parametrize("judge", [False, True], ids=["generation", "judge"])
def test_stream_checks_assembled_text_not_usage_chunks(chunks, judge):
    llm = _make_llm()
    llm.is_judge = judge
    statuses = []

    def record_status(organization_id, message, **kwargs):
        statuses.append(message["streaming_status"])

    stream = []
    usage = _empty_response().usage
    for text in chunks:
        choices = []
        if text is not None:
            delta = types.SimpleNamespace(content=text)
            choices.append(types.SimpleNamespace(delta=delta))
        stream.append(types.SimpleNamespace(choices=choices, usage=usage))
    with (
        patch.object(llm, "_requires_managed_transport", return_value=False),
        patch.object(llm, "_handle_final_fallback") as fallback,
        patch("agentic_eval.core.llm.llm.call_websocket", side_effect=record_status),
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion", return_value=stream
        ) as create,
    ):
        if judge and "Pass" not in chunks:
            with pytest.raises(EmptyCompletionError):
                llm._get_completion_content([], streaming=True)
            _assert_nothing_billed(llm)
        else:
            expected = "Pass" if "Pass" in chunks else ""
            assert llm._get_completion_content([], streaming=True) == expected
    create.assert_called_once()
    fallback.assert_not_called()
    if "Pass" in chunks:
        assert statuses == ["started", "running", "completed"]
    else:
        assert statuses == ["started", "error" if judge else "completed"]


@pytest.mark.parametrize(
    "stream_type, sender",
    [
        ("improve_id", "send_improve_prompt_activity_message"),
        ("generation_id", "send_generate_prompt_activity_message"),
    ],
)
@pytest.mark.parametrize("judge", [False, True], ids=["generation", "judge"])
@pytest.mark.parametrize("has_chunk", [False, True], ids=["zero-yield", "usage-only"])
def test_empty_async_stream_terminal_status(stream_type, sender, judge, has_chunk):
    llm = _make_llm()
    llm.is_judge = judge
    ws_manager = AsyncMock()

    async def stream():
        if has_chunk:
            yield types.SimpleNamespace(choices=[], usage=_empty_response().usage)

    with (
        patch.object(llm, "_requires_managed_transport", return_value=False),
        patch.object(llm, "_handle_final_fallback_async") as fallback,
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            new_callable=AsyncMock,
            return_value=stream(),
        ) as create,
    ):
        completion = llm._get_completion_content_async(
            [], streaming=True, type=stream_type, uuid="u1", ws_manager=ws_manager
        )
        if judge:
            with pytest.raises(EmptyCompletionError):
                asyncio.run(completion)
            _assert_nothing_billed(llm)
        else:
            assert asyncio.run(completion) == ""
    create.assert_called_once()
    fallback.assert_not_called()
    activity = getattr(ws_manager, sender)
    statuses = [c.kwargs["status"] for c in activity.await_args_list]
    assert statuses == ["started", "error" if judge else "completed"]
    assert activity.await_args.kwargs["chunk"] == ""


@pytest.mark.parametrize(
    "stream_type, sender",
    [
        ("improve_id", "send_improve_prompt_activity_message"),
        ("generation_id", "send_generate_prompt_activity_message"),
    ],
)
def test_whitespace_async_stream_is_empty_for_judge(stream_type, sender):
    llm = _make_llm()
    llm.is_judge = True
    ws_manager = AsyncMock()
    ws_manager.is_improve_prompt_stopped.return_value = False
    ws_manager.is_generate_prompt_stopped.return_value = False

    async def stream():
        delta = types.SimpleNamespace(content=" \n ")
        yield types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])

    with (
        patch.object(llm, "_requires_managed_transport", return_value=False),
        patch.object(llm, "_handle_final_fallback_async") as fallback,
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch(
            "agentic_eval.core.llm.llm.litellm.acompletion",
            new_callable=AsyncMock,
            return_value=stream(),
        ) as create,
    ):
        completion = llm._get_completion_content_async(
            [], streaming=True, type=stream_type, uuid="u1", ws_manager=ws_manager
        )
        with pytest.raises(EmptyCompletionError):
            asyncio.run(completion)
    create.assert_called_once()
    fallback.assert_not_called()
    activity = getattr(ws_manager, sender)
    statuses = [c.kwargs["status"] for c in activity.await_args_list]
    assert statuses == ["started", "running", "error"]


def test_tool_completion_returns_empty_turn_unchanged():
    llm = _make_llm()
    response = _response_with_contents([None])
    response.choices[0].message.tool_calls = None
    with (
        patch.object(llm, "_try_gateway_completion", return_value=None),
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch(
            "agentic_eval.core.llm.llm.litellm.completion", return_value=response
        ) as create,
    ):
        assert llm._get_completion_with_tools([], [{"type": "function"}]) is response
    create.assert_called_once()


@pytest.mark.parametrize("provider", ["vllm", "protect", "protect_flash"])
@pytest.mark.parametrize(
    "choices",
    [
        [],
        [{"message": {"content": None}, "text": ""}],
        [{"message": {"content": " \n "}, "text": " \n "}],
    ],
)
def test_empty_http_completion_is_not_a_verdict(provider, choices):
    llm = _make_llm(provider)
    llm.server_url = "https://judge.invalid"
    llm.protect_urls = {"toxicity": llm.server_url}
    payload = {"model": "toxicity", "messages": []}
    with (
        patch.object(llm, "_prepare_completion_payload", return_value=payload),
        patch.object(llm, "_requires_managed_transport", return_value=False),
        patch.object(llm, "_handle_final_fallback") as fallback,
        patch("agentic_eval.core.llm.llm.requests.post") as post,
        patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
    ):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"choices": choices}
        with pytest.raises(EmptyCompletionError):
            llm._get_completion_content([])
    post.assert_called_once()
    fallback.assert_not_called()


def test_protect_reads_text_from_the_selected_choice():
    llm = _make_llm("protect")
    llm.protect_urls = {"toxicity": "https://judge.invalid"}
    with patch("agentic_eval.core.llm.llm.requests.post") as post:
        post.return_value.json.return_value = {
            "choices": [
                {
                    "message": {"content": None},
                    "text": "<label>Passed</label><explanation>OK</explanation>",
                },
                {"text": "<label>Failed</label>"},
            ]
        }
        result = llm._handle_protect_completion({"model": "toxicity", "messages": []})
    assert result["choices"] == ["Passed"]
    assert result["explanation"] == "OK"
    post.assert_called_once()


@pytest.fixture(params=[False, True], ids=["generation", "judge"])
def is_judge(request):
    return request.param


@contextmanager
def _raises_empty_response(is_judge, message="Empty response from model", llm=None):
    expected = EmptyCompletionError if is_judge else ValueError
    with pytest.raises(expected) as exc:
        yield
    # EmptyCompletionError subclasses ValueError; generation must not raise it.
    assert exc.type is expected
    assert str(exc.value) == message
    if is_judge and llm is not None:
        _assert_nothing_billed(llm)


class TestGetCompletionContentEmptyChoices:
    """Keep the existing public error message on managed and direct clients."""

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_gateway_empty_choices_raises_value_error(self, mock_ch, is_judge):
        from agentic_eval.core.llm.llm import LLM

        llm = _make_llm(is_judge=is_judge)

        with (
            patch.object(
                LLM, "_try_gateway_completion", return_value=_empty_response()
            ),
            patch.object(LLM, "_requires_managed_transport", return_value=True),
        ):
            with _raises_empty_response(is_judge, llm=llm):
                llm._get_completion_content(
                    messages=[{"role": "user", "content": "hello"}]
                )

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_xai_empty_choices_raises_value_error(self, mock_ch, is_judge):
        from agentic_eval.core.llm.llm import LLM

        llm = _make_llm(provider="xai", is_judge=is_judge)
        llm.llm_client = MagicMock()
        llm.llm_client.chat.completions.create.return_value = _empty_response()

        with patch.object(LLM, "_requires_managed_transport", return_value=True):
            with _raises_empty_response(is_judge, llm=llm):
                llm._get_completion_content(
                    messages=[{"role": "user", "content": "hello"}]
                )


class TestGetCompletionContentAsyncEmptyChoices:
    def test_xai_empty_choices_raises_value_error(self, is_judge):
        llm = _make_llm(provider="xai", is_judge=is_judge)
        create = AsyncMock(return_value=_empty_response())
        llm.llm_client_async = MagicMock()
        llm.llm_client_async.chat.completions.create = create
        messages = [{"role": "user", "content": "hello"}]

        with (
            patch.object(llm, "_requires_managed_transport", return_value=True),
            _raises_empty_response(is_judge, llm=llm),
        ):
            asyncio.run(llm._get_completion_content_async(messages=messages))

        create.assert_awaited_once_with(
            model=llm.model_name,
            messages=messages,
            max_tokens=llm.max_tokens,
            temperature=llm.temperature,
        )

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_gateway_empty_choices_raises_value_error(self, mock_ch, is_judge):
        from agentic_eval.core.llm.llm import LLM

        llm = _make_llm(is_judge=is_judge)

        with (
            patch.object(
                LLM,
                "_try_gateway_completion_async",
                new=AsyncMock(return_value=_empty_response()),
            ),
            patch.object(LLM, "_requires_managed_transport", return_value=True),
        ):
            with _raises_empty_response(is_judge, llm=llm):
                asyncio.run(
                    llm._get_completion_content_async(
                        messages=[{"role": "user", "content": "hello"}]
                    )
                )


class TestCallLlmEmptyChoices:
    def test_litellm_empty_choices_reports_empty_response(self, is_judge):
        llm = _make_llm(is_judge=is_judge)
        llm.api_key = "test-key"
        message = "Empty response from model"
        if not is_judge:
            message = f"LLM call failed ({llm.model_name}): {message}"

        with (
            patch.object(llm, "_requires_managed_transport", return_value=False),
            patch(
                "agentic_eval.core.llm.llm.litellm.completion",
                return_value=_empty_response(),
            ),
            _raises_empty_response(is_judge, message, llm=llm),
        ):
            llm.call_llm(
                prompt=[{"role": "user", "content": "hello"}], provider="openai"
            )

    @pytest.mark.parametrize("managed", [False, True])
    def test_gateway_empty_choices_fallback_policy(
        self, monkeypatch, managed, is_judge
    ):
        from agentic_eval.core.llm.llm import LLM

        llm = _make_llm(is_judge=is_judge)

        gateway_module = types.ModuleType("ee.usage.services.gateway_llm_client")
        gateway = _mock_gateway(_empty_response())
        gateway_module.get_gateway_client = lambda: gateway
        for name in ("ee", "ee.usage", "ee.usage.services"):
            parent = types.ModuleType(name)
            parent.__path__ = []
            monkeypatch.setitem(sys.modules, name, parent)
        monkeypatch.setitem(
            sys.modules,
            "ee.usage.services.gateway_llm_client",
            gateway_module,
        )

        prompt = [{"role": "user", "content": "hello"}]
        with (
            patch.object(LLM, "_requires_managed_transport", return_value=managed),
            patch(
                "agentic_eval.core.llm.llm.litellm.completion",
                return_value=_response_with_contents(["generated"]),
            ) as direct,
        ):
            if is_judge or managed:
                with _raises_empty_response(is_judge, llm=llm):
                    llm.call_llm(prompt, provider="openai")
                direct.assert_not_called()
            else:
                assert llm.call_llm(prompt, provider="openai") == "generated"
                direct.assert_called_once()
        create = gateway.chat.completions.create
        create.assert_called_once()
        assert create.call_args.kwargs["model"] == llm.model_name
