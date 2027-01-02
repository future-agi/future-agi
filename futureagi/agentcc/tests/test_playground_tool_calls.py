"""Deterministic tests for playground tool-call forwarding and SSE delta relay."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from agentcc.serializers.contracts import GatewayPlaygroundTestRequestSerializer
from agentcc.services.gateway_client import GatewayClient
from agentcc.services.playground_stream import (
    accumulate_tool_calls,
    relay_chat_stream,
)
from agentcc.services.settings_errors import GATEWAY_SILENT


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


def test_relay_chat_stream_distinguishes_403_permission_error_from_guardrail_block():
    perm_resp = _FakeSSEResponse(
        [],
        status_code=403,
        headers={"content-type": "application/json"},
        raw_body=json.dumps(
            {
                "error": {
                    "message": "Model not allowed",
                    "type": "permission_error",
                }
            }
        ).encode(),
    )
    perm_events = _parse_sse_frames(list(relay_chat_stream(perm_resp, "gpt-4o-mini")))
    assert [name for name, _ in perm_events] == ["result"]
    assert perm_events[0][1]["blocked"] is False

    guardrail_resp = _FakeSSEResponse(
        [],
        status_code=403,
        headers={
            "content-type": "application/json",
            "x-agentcc-guardrail-triggered": "true",
        },
        raw_body=json.dumps(
            {
                "error": {
                    "message": "Blocked by guardrail",
                    "type": "guardrail_error",
                }
            }
        ).encode(),
    )
    guardrail_events = _parse_sse_frames(
        list(relay_chat_stream(guardrail_resp, "gpt-4o-mini"))
    )
    assert [name for name, _ in guardrail_events] == ["result"]
    assert guardrail_events[0][1]["blocked"] is True


class _FakeStreamContext:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self._response

    def __exit__(self, exc_type, exc, tb):
        return False


def _decode_stream_frames(response) -> list[tuple[str, dict]]:
    frames = [
        chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
        for chunk in response.streaming_content
    ]
    return _parse_sse_frames(frames)


class _RoutedStreamBase:
    URL = "/agentcc/gateways/default/test-playground-stream/"


@pytest.mark.django_db
def test_playground_stream_relays_split_chunk_tool_calls_through_routed_view(
    auth_client,
):
    from accounts.stream_access import IncrementalStreamingHttpResponse

    sample_tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Fetch current weather",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string"},
                        "unit": {"type": "string"},
                    },
                    "required": ["location"],
                },
            },
        }
    ]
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
                                "function": {"arguments": '{"location":"Tokyo, '},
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
                                "function": {"arguments": 'Japan","unit":"celsius"}'},
                            },
                            {
                                "index": 1,
                                "id": "call_weather_2",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"location":"Paris"}',
                                },
                            },
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 41, "completion_tokens": 23},
        },
    ]
    sse_lines = [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]
    fake_resp = _FakeSSEResponse(
        sse_lines,
        headers={
            "content-type": "text/event-stream",
            "x-agentcc-request-id": "req-stream-tools-1",
        },
    )

    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key") as revoke_key,
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-stream-key", "sk-stream-test"),
        ),
    ):
        stream_call = http_client.return_value.__enter__.return_value.stream
        stream_call.return_value = _FakeStreamContext(fake_resp)

        response = auth_client.post(
            _RoutedStreamBase.URL,
            {
                "prompt": "What is the weather in Tokyo and Paris?",
                "model": "openai/gpt-4o-mini",
                "system_prompt": "Use tools when helpful.",
                "temperature": 0.2,
                "max_tokens": 256,
                "top_p": 0.9,
                "tools": sample_tools,
                "tool_choice": "auto",
            },
            format="json",
        )

        assert response.status_code == 200
        assert isinstance(response, IncrementalStreamingHttpResponse)
        assert response["Content-Type"].startswith("text/event-stream")
        assert response["Cache-Control"] == "no-cache"
        assert response["X-Accel-Buffering"] == "no"

        events = _decode_stream_frames(response)

    revoke_key.assert_called_once_with("playground-stream-key")
    stream_call.assert_called_once()
    assert stream_call.call_args.args[0] == "POST"
    sent_json = stream_call.call_args.kwargs["json"]
    assert sent_json["stream"] is True
    assert sent_json["model"] == "openai/gpt-4o-mini"
    assert sent_json["tools"] == sample_tools
    assert sent_json["tool_choice"] == "auto"
    assert sent_json["temperature"] == 0.2
    assert sent_json["max_tokens"] == 256
    assert sent_json["top_p"] == 0.9

    assert events[0][0] == "meta"
    assert events[0][1]["model"] == "openai/gpt-4o-mini"
    delta_payloads = [payload for name, payload in events if name == "delta"]
    assert len(delta_payloads) == 3
    assembled = accumulate_tool_calls(delta_payloads)
    assert len(assembled) == 2
    assert assembled[0]["id"] == "call_weather_1"
    assert assembled[0]["function"]["name"] == "get_weather"
    assert json.loads(assembled[0]["function"]["arguments"]) == {
        "location": "Tokyo, Japan",
        "unit": "celsius",
    }
    assert assembled[1]["id"] == "call_weather_2"
    assert json.loads(assembled[1]["function"]["arguments"]) == {"location": "Paris"}

    assert events[-1][0] == "done"
    assert events[-1][1]["finish_reason"] == "tool_calls"
    assert events[-1][1]["usage"] == {"prompt_tokens": 41, "completion_tokens": 23}


@pytest.mark.django_db
def test_playground_stream_relays_text_incrementally_and_revokes_key_on_early_close(
    auth_client,
):
    consumed = []

    class _IncrementalSSEResponse:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        def iter_lines(self):
            for idx, piece in enumerate(["Hello", " world", "!"]):
                consumed.append(idx)
                yield (
                    "data: "
                    + json.dumps(
                        {"choices": [{"index": 0, "delta": {"content": piece}}]}
                    )
                )
            yield "data: [DONE]"

    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key") as revoke_key,
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-abort-key", "sk-abort-test"),
        ),
    ):
        stream_call = http_client.return_value.__enter__.return_value.stream
        stream_call.return_value = _FakeStreamContext(_IncrementalSSEResponse())

        response = auth_client.post(
            _RoutedStreamBase.URL,
            {"prompt": "Say hello", "model": "openai/gpt-4o-mini"},
            format="json",
        )
        assert response.status_code == 200
        iterator = iter(response.streaming_content)
        first_frame = next(iterator)
        second_frame = next(iterator)
        # First delta arrived before the rest of the upstream stream was consumed (real TTFT).
        assert consumed == [0]
        assert b"event: meta" in (
            first_frame if isinstance(first_frame, bytes) else first_frame.encode()
        )
        assert b"Hello" in (
            second_frame if isinstance(second_frame, bytes) else second_frame.encode()
        )
        response.close()

    revoke_key.assert_called_once_with("playground-abort-key")


@pytest.mark.django_db
def test_playground_stream_rejects_support_session_and_whitespace_prompt(
    auth_client, user, organization, workspace
):
    from accounts.services.sos_service import start_sos_session
    from tfc.tests.sign_in import SignedInClient

    blank = auth_client.post(
        _RoutedStreamBase.URL,
        {"prompt": "  \t\n", "model": "openai/gpt-4o-mini"},
        format="json",
    )
    assert blank.status_code == 400

    access = start_sos_session(user, source="test")["access"]
    support = SignedInClient()
    support.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key"
    ) as create_key:
        refused = support.post(
            _RoutedStreamBase.URL,
            {"prompt": "Hello", "model": "openai/gpt-4o-mini"},
            format="json",
        )
    assert refused.status_code == 403
    assert refused.json()["code"] == "support_session"
    create_key.assert_not_called()


@pytest.mark.django_db
def test_playground_stream_emits_safe_error_frame_and_revokes_key_on_timeout(
    auth_client,
):
    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key") as revoke_key,
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-err-key", "sk-err-test"),
        ),
    ):
        stream_call = http_client.return_value.__enter__.return_value.stream
        stream_call.side_effect = httpx.ReadTimeout(
            "secret-internal-host:9999 timed out"
        )

        response = auth_client.post(
            _RoutedStreamBase.URL,
            {"prompt": "Hello", "model": "openai/gpt-4o-mini"},
            format="json",
        )
        assert response.status_code == 200
        events = _decode_stream_frames(response)

    assert len(events) == 1
    assert events[0][0] == "error"
    assert events[0][1]["message"] == GATEWAY_SILENT
    revoke_key.assert_called_once_with("playground-err-key")


@pytest.mark.django_db
def test_playground_test_says_that_the_model_was_silent(auth_client):
    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key") as revoke_key,
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-err-key", "test-key"),
        ),
    ):
        http_client.return_value.__enter__.return_value.post.side_effect = (
            httpx.ReadTimeout("secret-internal-host:9999 timed out")
        )
        response = auth_client.post(
            "/agentcc/gateways/default/test-playground/",
            {"prompt": "Hello", "model": "openai/gpt-4o-mini"},
            format="json",
        )

    assert response.status_code == 400
    assert response.json()["message"] == GATEWAY_SILENT
    revoke_key.assert_called_once_with("playground-err-key")


@pytest.mark.parametrize("send", ["send_chat_completion", "stream_chat_completion"])
def test_a_test_waits_longer_than_the_gateway_works_on_a_request(send):
    # The gateway ends a request after 300 s and says why.
    with patch("agentcc.services.gateway_client.httpx.Client") as http_client:
        call = getattr(GatewayClient("http://gateway.test"), send)(
            prompt="Hello", model="m", api_key="test-key"
        )
        if send == "stream_chat_completion":
            with call:
                pass
    assert http_client.call_args.kwargs["timeout"].read > 300


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_relay_chat_stream_passes_the_thinking_on(field):
    chunks = [
        {"choices": [{"index": 0, "delta": {field: "Step 1. "}}]},
        {"choices": [{"index": 0, "delta": {field: "Step 2."}}]},
        {"choices": [{"index": 0, "delta": {"content": "42"}}]},
    ]
    response = _FakeSSEResponse([f"data: {json.dumps(c)}" for c in chunks])
    frames = _parse_sse_frames(list(relay_chat_stream(response, "m")))
    assert [data for event, data in frames if event == "delta"] == [
        {"reasoning": "Step 1. "},
        {"reasoning": "Step 2."},
        {"content": "42"},
    ]


class _TrackingStreamContext:
    def __init__(self, response):
        self._response = response
        self.closed = False

    def __enter__(self):
        return self._response

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False


@pytest.mark.django_db
def test_playground_stream_stops_and_cleans_up_when_org_membership_revoked_mid_stream(
    auth_client, user, organization, settings
):
    from accounts.models.organization_membership import OrganizationMembership

    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    consumed = []

    class _MultiChunkSSEResponse:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        def iter_lines(self):
            for idx, piece in enumerate(["First", " Second", " Secret"]):
                consumed.append(idx)
                yield (
                    "data: "
                    + json.dumps(
                        {"choices": [{"index": 0, "delta": {"content": piece}}]}
                    )
                )
            yield "data: [DONE]"

    ctx = _TrackingStreamContext(_MultiChunkSSEResponse())
    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key") as revoke_key,
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-org-revoke-key", "sk-org-revoke-test"),
        ),
    ):
        stream_call = http_client.return_value.__enter__.return_value.stream
        stream_call.return_value = ctx

        response = auth_client.post(
            _RoutedStreamBase.URL,
            {"prompt": "Stream secret", "model": "openai/gpt-4o-mini"},
            format="json",
        )
        assert response.status_code == 200
        iterator = iter(response.streaming_content)
        first_frame = next(iterator)
        second_frame = next(iterator)
        assert b"event: meta" in (
            first_frame if isinstance(first_frame, bytes) else first_frame.encode()
        )
        assert b"First" in (
            second_frame if isinstance(second_frame, bytes) else second_frame.encode()
        )
        assert consumed == [0]

        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).update(is_active=False)

        remaining = list(iterator)

    assert remaining == []
    assert consumed == [0]
    assert ctx.closed is True
    revoke_key.assert_called_once_with("playground-org-revoke-key")


@pytest.mark.django_db
def test_playground_stream_stops_and_cleans_up_when_workspace_membership_revoked_mid_stream(
    organization, workspace, settings
):
    from accounts.models.workspace import WorkspaceMembership
    from accounts.tests.test_rbac_regressions import (
        Level,
        _jwt_client,
        _make_workspace_user,
    )
    from tfc.constants.roles import OrganizationRoles

    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    member = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="stream-ws-member",
    )
    client = _jwt_client(member, organization, workspace)
    consumed = []

    class _MultiChunkSSEResponse:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        def iter_lines(self):
            for idx, piece in enumerate(["Allowed", " Blocked"]):
                consumed.append(idx)
                yield (
                    "data: "
                    + json.dumps(
                        {"choices": [{"index": 0, "delta": {"content": piece}}]}
                    )
                )
            yield "data: [DONE]"

    ctx = _TrackingStreamContext(_MultiChunkSSEResponse())
    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key") as revoke_key,
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-ws-revoke-key", "sk-ws-revoke-test"),
        ),
    ):
        stream_call = http_client.return_value.__enter__.return_value.stream
        stream_call.return_value = ctx

        response = client.post(
            _RoutedStreamBase.URL,
            {"prompt": "Stream secret", "model": "openai/gpt-4o-mini"},
            format="json",
        )
        assert response.status_code == 200
        iterator = iter(response.streaming_content)
        next(iterator)  # meta
        delta_frame = next(iterator)  # first delta
        assert b"Allowed" in (
            delta_frame if isinstance(delta_frame, bytes) else delta_frame.encode()
        )
        assert consumed == [0]

        WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace=workspace
        ).update(is_active=False)

        remaining = list(iterator)

    assert remaining == []
    assert consumed == [0]
    assert ctx.closed is True
    revoke_key.assert_called_once_with("playground-ws-revoke-key")


@pytest.mark.django_db
def test_playground_stream_completes_tool_calls_with_active_membership_rechecks(
    auth_client, settings
):
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "content": "Checking...",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_valid_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":',
                                },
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
                                "function": {"arguments": '"London"}'},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    ]
    sse_lines = [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]
    ctx = _TrackingStreamContext(_FakeSSEResponse(sse_lines))

    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key") as revoke_key,
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-valid-key", "sk-valid-test"),
        ),
    ):
        stream_call = http_client.return_value.__enter__.return_value.stream
        stream_call.return_value = ctx

        response = auth_client.post(
            _RoutedStreamBase.URL,
            {"prompt": "Weather in London?", "model": "openai/gpt-4o-mini"},
            format="json",
        )
        assert response.status_code == 200
        events = _decode_stream_frames(response)

    assert [name for name, _ in events] == ["meta", "delta", "delta", "done"]
    assembled = accumulate_tool_calls(
        [payload for name, payload in events if name == "delta"]
    )
    assert len(assembled) == 1
    assert json.loads(assembled[0]["function"]["arguments"]) == {"city": "London"}
    assert ctx.closed is True
    revoke_key.assert_called_once_with("playground-valid-key")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    [
        "/agentcc/gateways/default/test-playground/",
        "/agentcc/gateways/default/test-playground-stream/",
    ],
)
def test_prepare_playground_call_revokes_temp_key_when_pick_default_model_raises(
    auth_client, url
):
    with (
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key") as revoke_key,
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-leaked-key", "sk-leaked-test"),
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._pick_default_model",
            side_effect=RuntimeError("provider lookup failed"),
        ),
    ):
        response = auth_client.post(url, {"prompt": "Hello"}, format="json")

    assert response.status_code >= 400
    assert "provider lookup failed" not in response.content.decode(
        "utf-8", errors="ignore"
    )
    revoke_key.assert_called_once_with("playground-leaked-key")
