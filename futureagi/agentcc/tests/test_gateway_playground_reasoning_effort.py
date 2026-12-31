"""Unit & API tests for Gateway Playground reasoning_effort forwarding."""

from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from agentcc.serializers.contracts import GatewayPlaygroundTestRequestSerializer
from agentcc.services.gateway_client import GatewayClient
from agentic_eval.core.utils.reasoning_capabilities import REASONING_EFFORT_LEVELS


class TestGatewayPlaygroundReasoningSerializerAndClient:
    @pytest.mark.parametrize("level", [None, *REASONING_EFFORT_LEVELS])
    def test_serializer_accepts_canonical_levels_and_null(self, level):
        serializer = GatewayPlaygroundTestRequestSerializer(
            data={
                "prompt": "hello",
                "model": "claude-opus-4-6",
                "reasoning_effort": level,
            }
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["reasoning_effort"] == level

    @pytest.mark.parametrize("bad_level", ["ultra", "", "HIGH", 42])
    def test_serializer_rejects_invalid_reasoning_effort(self, bad_level):
        serializer = GatewayPlaygroundTestRequestSerializer(
            data={"prompt": "hello", "reasoning_effort": bad_level}
        )
        assert not serializer.is_valid()
        assert "reasoning_effort" in serializer.errors

    def test_client_builds_payload_with_and_without_reasoning_effort(self):
        body_with, _ = GatewayClient._build_chat_completion_request(
            prompt="hello",
            model="claude-opus-4-6",
            api_key="sk-test",
            reasoning_effort="max",
        )
        assert body_with["reasoning_effort"] == "max"

        body_without, _ = GatewayClient._build_chat_completion_request(
            prompt="hello",
            model="claude-opus-4-6",
            api_key="sk-test",
            reasoning_effort=None,
        )
        assert "reasoning_effort" not in body_without


@pytest.fixture
def gateway_playground_mocks():
    with (
        patch("agentcc.services.gateway_client.httpx.Client") as http_client,
        patch("agentcc.services.gateway_client.GatewayClient.revoke_key"),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._ensure_org_config_pushed",
            return_value=True,
        ),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._create_playground_api_key",
            return_value=("playground-key", "sk-test-playground"),
        ),
    ):
        client_inst = http_client.return_value.__enter__.return_value
        client_inst.post.return_value = MagicMock(
            status_code=200,
            content=b'{"choices": []}',
            headers={},
            json=lambda: {"choices": []},
        )
        stream_resp = MagicMock(status_code=200, headers={})
        stream_resp.iter_lines.return_value = iter(["data: [DONE]"])
        client_inst.stream.return_value.__enter__.return_value = stream_resp
        yield client_inst


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestGatewayPlaygroundReasoningEffortAPI:
    def test_playground_forwards_reasoning_effort_to_gateway(
        self, auth_client, gateway_playground_mocks
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/test-playground/",
            {
                "prompt": "Solve this carefully",
                "model": "claude-opus-4-6",
                "reasoning_effort": "max",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        sent_body = gateway_playground_mocks.post.call_args.kwargs["json"]
        assert sent_body["reasoning_effort"] == "max"

    def test_playground_omits_reasoning_effort_when_null_or_absent(
        self, auth_client, gateway_playground_mocks
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/test-playground/",
            {
                "prompt": "Hello",
                "model": "claude-opus-4-6",
                "reasoning_effort": None,
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        sent_body = gateway_playground_mocks.post.call_args.kwargs["json"]
        assert "reasoning_effort" not in sent_body

    def test_playground_stream_forwards_reasoning_effort_to_gateway(
        self, auth_client, gateway_playground_mocks
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/test-playground-stream/",
            {
                "prompt": "Stream carefully",
                "model": "gpt-5.2",
                "reasoning_effort": "xhigh",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        # Consume streaming response so the generator runs client.stream(...)
        list(resp.streaming_content)
        sent_body = gateway_playground_mocks.stream.call_args.kwargs["json"]
        assert sent_body["reasoning_effort"] == "xhigh"
        assert sent_body["stream"] is True

    @pytest.mark.parametrize(
        "url",
        [
            "/agentcc/gateways/default/test-playground/",
            "/agentcc/gateways/default/test-playground-stream/",
        ],
    )
    def test_playground_rejects_invalid_reasoning_effort_with_400(
        self, auth_client, url
    ):
        resp = auth_client.post(
            url,
            {
                "prompt": "Hello",
                "model": "claude-opus-4-6",
                "reasoning_effort": "ultra",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
