from unittest.mock import patch

import pytest

from ee.falcon_ai.llm_client import FalconLLMClient


class EmptyStreamClient(FalconLLMClient):
    def __init__(self):
        super().__init__(provider="openai", model="gpt-4o")
        self.calls = 0

    async def stream_completion(self, messages, tools=None):
        self.calls += 1
        if False:
            yield {}


@pytest.mark.asyncio
async def test_stream_with_retry_retries_empty_stream_before_failing(monkeypatch):
    client = EmptyStreamClient()

    async def no_sleep(delay):
        return None

    monkeypatch.setattr("ee.falcon_ai.llm_client.asyncio.sleep", no_sleep)

    with pytest.raises(RuntimeError, match="empty stream"):
        async for _chunk in client.stream_with_retry(
            [{"role": "user", "content": "hello"}],
            max_retries=2,
        ):
            pass

    assert client.calls == 2


@pytest.mark.asyncio
async def test_managed_stream_forwards_incremental_tool_calls_usage_and_metadata():
    chunks = [
        {
            "choices": [
                {
                    "delta": {"content": "Working"},
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "function": {
                                    "name": "create_agent",
                                    "arguments": '{"name":',
                                },
                            },
                            {
                                "index": 1,
                                "id": "call_2",
                                "function": {
                                    "name": "lookup",
                                    "arguments": '{"id":',
                                },
                            },
                        ]
                    },
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": '"agent"}'},
                            },
                            {
                                "index": 1,
                                "function": {"arguments": "1}"},
                            },
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
        {
            "choices": [],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            "agentcc_metadata": {"cost": 0.25},
        },
    ]

    async def managed_stream(payload):
        assert payload["stream"] is True
        assert payload["stream_options"] == {"include_usage": True}
        for chunk in chunks:
            yield chunk

    with patch(
        "ee.licensing.managed_ai.stream_chat_completion",
        new=managed_stream,
    ):
        client = FalconLLMClient()
        result = [
            chunk
            async for chunk in client.stream_completion(
                [{"role": "user", "content": "build"}],
                tools=[{"type": "function", "function": {"name": "create_agent"}}],
            )
        ]

    assert result == chunks
    assert client._gateway_cost == 0.25


def _usage_frames(*relayed, final_usage=None, cost=0.25):
    """A gateway stream: one frame per relayed usage, then the final frame."""
    frames = [{"choices": [{"delta": {"content": "Hi"}, "finish_reason": None}]}]
    for index, usage in enumerate(relayed):
        finish = "stop" if index == len(relayed) - 1 else None
        choice = {"delta": {}, "finish_reason": finish}
        frames.append({"choices": [choice], "usage": dict(usage)})
    final = {"choices": [], "agentcc_metadata": {"cost": cost, "latency_ms": 9}}
    if final_usage is not None:
        final["usage"] = dict(final_usage)
    frames.append(final)
    return frames


async def _summed_usage(client, frames):
    async def managed_stream(payload):
        for frame in frames:
            yield frame

    totals = {"prompt_tokens": 0, "completion_tokens": 0}
    with patch(
        "ee.licensing.managed_ai.stream_chat_completion",
        new=managed_stream,
    ):
        async for chunk in client.stream_completion(
            [{"role": "user", "content": "Hello"}]
        ):
            usage = chunk.get("usage") or {}
            for key in totals:
                totals[key] += usage.get(key, 0)
    return totals


@pytest.mark.asyncio
async def test_managed_stream_counts_each_model_call_usage_once():
    usage = {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}
    client = FalconLLMClient()

    first = await _summed_usage(client, _usage_frames(usage, final_usage=usage))
    assert first == {"prompt_tokens": 10, "completion_tokens": 20}
    assert client._gateway_cost == 0.25

    # A second call with the same usage is a separate call and still counts.
    second = await _summed_usage(client, _usage_frames(usage, final_usage=usage))
    assert second == {"prompt_tokens": 10, "completion_tokens": 20}
    assert client._gateway_cost == 0.5


@pytest.mark.asyncio
async def test_managed_stream_reports_final_usage_when_relayed_more_than_once():
    partial = {"prompt_tokens": 10, "completion_tokens": 5}
    usage = {"prompt_tokens": 10, "completion_tokens": 20}

    totals = await _summed_usage(
        FalconLLMClient(), _usage_frames(partial, usage, final_usage=usage)
    )

    assert totals == {"prompt_tokens": 10, "completion_tokens": 20}


@pytest.mark.asyncio
async def test_managed_stream_keeps_relayed_usage_when_final_frame_lacks_it():
    usage = {"prompt_tokens": 10, "completion_tokens": 20}

    totals = await _summed_usage(FalconLLMClient(), _usage_frames(usage))

    assert totals == {"prompt_tokens": 10, "completion_tokens": 20}


@pytest.mark.asyncio
async def test_managed_stream_reports_relayed_usage_once_without_final_frame():
    usage = {"prompt_tokens": 10, "completion_tokens": 20}
    frames = _usage_frames(usage)[:-1]
    client = FalconLLMClient()

    totals = await _summed_usage(client, frames)

    assert totals == {"prompt_tokens": 10, "completion_tokens": 20}
    assert client._gateway_cost == 0


@pytest.mark.asyncio
async def test_managed_stream_counts_relayed_usage_before_a_failure():
    usage = {"prompt_tokens": 10, "completion_tokens": 20}

    async def managed_stream(payload):
        for frame in _usage_frames(usage)[:-1]:
            yield frame
        raise RuntimeError("stream interrupted")

    seen = []
    with (
        patch("ee.licensing.managed_ai.stream_chat_completion", new=managed_stream),
        pytest.raises(RuntimeError, match="interrupted"),
    ):
        async for chunk in FalconLLMClient().stream_completion(
            [{"role": "user", "content": "Hello"}]
        ):
            seen.append(chunk.get("usage"))

    assert [u for u in seen if u] == [usage]


@pytest.mark.asyncio
async def test_managed_stream_inlines_ref_tool_schemas():
    import json

    captured = {}

    async def managed_stream(payload):
        captured["payload"] = payload
        yield {"choices": [{"delta": {}, "finish_reason": "stop"}]}

    tools = [
        {
            "type": "function",
            "function": {
                "name": "make_agent",
                "parameters": {
                    "type": "object",
                    "properties": {"cfg": {"$ref": "#/$defs/Cfg"}},
                    "$defs": {"Cfg": {"type": "object"}},
                },
            },
        }
    ]

    with patch(
        "ee.licensing.managed_ai.stream_chat_completion",
        new=managed_stream,
    ):
        async for _ in FalconLLMClient().stream_completion(
            [{"role": "user", "content": "go"}], tools=tools
        ):
            pass

    serialized = json.dumps(captured["payload"]["tools"])
    assert "$ref" not in serialized
    assert "$defs" not in serialized


@pytest.mark.asyncio
async def test_managed_stream_normalizes_length_finish_reason():
    async def managed_stream(payload):
        yield {
            "choices": [
                {
                    "delta": {},
                    "finish_reason": "length",
                }
            ]
        }

    with patch(
        "ee.licensing.managed_ai.stream_chat_completion",
        new=managed_stream,
    ):
        chunks = [
            chunk
            async for chunk in FalconLLMClient().stream_completion(
                [{"role": "user", "content": "hello"}]
            )
        ]

    assert chunks[0]["choices"][0]["finish_reason"] == "max_tokens"
