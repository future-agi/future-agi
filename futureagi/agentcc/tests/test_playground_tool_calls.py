"""Deterministic tests for playground tool-call forwarding and SSE delta relay."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from agentcc.serializers.contracts import GatewayPlaygroundTestRequestSerializer
from agentcc.services.gateway_client import GatewayClient
from agentcc.services.playground_stream import (
    accumulate_tool_calls,
    relay_chat_stream,
)


def _parse_sse_frames(frames: list[str]) -> list[tuple[str, dict]]:
    parsed: list[tuple[str, dict]] = []
    for frame in frames:
        event_name = ""
        data_line = ""
        for line in frame.strip().splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_line = line.split(":", 1)[1].strip()
        parsed.append((event_name, json.loads(data_line)))
    return parsed


class _FakeSSEResponse:
    def __init__(
        self,
        lines: list[str],
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        raw_body: bytes = b"",
    ):
        self._lines = lines
        self.status_code = status_code
        self.headers = headers or {"content-type": "text/event-stream"}
        self._raw_body = raw_body

    def iter_lines(self):
        yield from self._lines

    def read(self) -> bytes:
        return self._raw_body


def test_relay_chat_stream_preserves_tool_call_deltas_and_assembles():
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_weather_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": ""},
                            }
                        ],
                    },
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": '{"location":"San '},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {
                                    "arguments": 'Francisco","unit":"celsius"}'
                                },
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 42, "completion_tokens": 18, "total_tokens": 60},
        },
    ]
    sse_lines = [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]
    response = _FakeSSEResponse(
        sse_lines,
        headers={
            "content-type": "text/event-stream",
            "x-agentcc-guardrail-triggered": "false",
        },
    )

    events = _parse_sse_frames(list(relay_chat_stream(response, "gpt-4o-mini")))
    assert [name for name, _ in events] == ["meta", "delta", "delta", "delta", "done"]

    delta_payloads = [payload for name, payload in events if name == "delta"]
    assert all("tool_calls" in p for p in delta_payloads)

    assembled = accumulate_tool_calls(delta_payloads)
    assert len(assembled) == 1
    assert assembled[0]["id"] == "call_weather_1"
    assert assembled[0]["function"]["name"] == "get_weather"
    assert json.loads(assembled[0]["function"]["arguments"]) == {
        "location": "San Francisco",
        "unit": "celsius",
    }

    done_payload = events[-1][1]
    assert done_payload["finish_reason"] == "tool_calls"
    assert done_payload["usage"]["total_tokens"] == 60
    assert done_payload["blocked"] is False
    assert done_payload["warned"] is False


def test_relay_chat_stream_preserves_combined_content_and_tool_calls():
    chunk = {
        "choices": [
            {
                "index": 0,
                "delta": {
                    "content": "Checking weather...",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_2",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"NYC"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    response = _FakeSSEResponse([f"data: {json.dumps(chunk)}", "data: [DONE]"])
    events = _parse_sse_frames(list(relay_chat_stream(response, "gpt-4o-mini")))
    delta = [payload for name, payload in events if name == "delta"][0]
    assert delta["content"] == "Checking weather..."
    assert delta["tool_calls"][0]["function"]["name"] == "get_weather"


def test_relay_chat_stream_handles_json_block_and_stream_errors():
    blocked_resp = _FakeSSEResponse(
        [],
        status_code=446,
        headers={
            "content-type": "application/json",
            "x-agentcc-guardrail-triggered": "true",
        },
        raw_body=json.dumps({"error": {"message": "Blocked by policy"}}).encode(),
    )
    events = _parse_sse_frames(list(relay_chat_stream(blocked_resp, "gpt-4o-mini")))
    assert len(events) == 1
    assert events[0][0] == "result"
    assert events[0][1]["blocked"] is True
    assert events[0][1]["warned"] is False

    err_resp = _FakeSSEResponse(
        [f"data: {json.dumps({'error': {'message': 'Upstream timeout'}})}"]
    )
    err_events = _parse_sse_frames(list(relay_chat_stream(err_resp, "gpt-4o-mini")))
    assert [name for name, _ in err_events] == ["meta", "error"]
    assert err_events[1][1]["message"] == "Upstream timeout"


def test_playground_serializer_and_gateway_client_forward_tools():
    sample_tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Fetch current weather",
                "parameters": {
                    "type": "object",
                    "properties": {"location": {"type": "string"}},
                    "required": ["location"],
                },
            },
        }
    ]
    serializer = GatewayPlaygroundTestRequestSerializer(
        data={
            "prompt": "What is the weather in Tokyo?",
            "model": "gpt-4o-mini",
            "tools": sample_tools,
            "tool_choice": "auto",
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["tools"] == sample_tools
    assert serializer.validated_data["tool_choice"] == "auto"

    client = GatewayClient(base_url="http://gateway.test")
    mock_resp = MagicMock(
        status_code=200,
        content=b'{"choices":[{"finish_reason":"tool_calls","message":{"tool_calls":[{"id":"c1"}]}}]}',
        headers={"content-type": "application/json"},
    )
    mock_resp.json.return_value = json.loads(mock_resp.content)

    with patch("agentcc.services.gateway_client.httpx.Client") as http_client:
        post = http_client.return_value.__enter__.return_value.post
        post.return_value = mock_resp

        status_code, body, _ = client.send_chat_completion(
            prompt="What is the weather in Tokyo?",
            model="gpt-4o-mini",
            api_key="sk-test",
            tools=sample_tools,
            tool_choice="auto",
        )

    assert status_code == 200
    assert body["choices"][0]["message"]["tool_calls"] == [{"id": "c1"}]
    sent_json = post.call_args.kwargs["json"]
    assert sent_json["tools"] == sample_tools
    assert sent_json["tool_choice"] == "auto"
