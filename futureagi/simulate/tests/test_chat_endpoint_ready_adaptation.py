import uuid
from types import SimpleNamespace
from unittest.mock import patch

from simulate.serializers.harness_job import (
    PROVIDER_TARGET_CONNECTORS,
    HarnessJobCreateSerializer,
)
from simulate.services import harness_fit
from simulate.services.harness_releases import COMPOSABLE, MODALITY
from simulate.services.hosted_harness_gateway import _connector_egress_domains


def test_http_chat_endpoint_is_supported_in_fit_serializer_compose_and_egress():
    agent_version = SimpleNamespace(
        id=uuid.uuid4(),
        agent_definition=SimpleNamespace(
            provider="others",
            agent_type="text",
            websocket_url="https://agent.example.com/v1/chat/completions",
            model="gpt-4o-mini",
            description="Helpful banking assistant",
        ),
    )

    with patch("simulate.services.harness_code_agents.is_code_agent", return_value=False):
        profile = harness_fit.agent_of(agent_version, allow_empty_tools=True)
    assert profile["tools"] == []
    assert profile["platform_actions"] == []
    assert profile["instructions"] == "Helpful banking assistant"
    assert isinstance(profile["digest"], str) and len(profile["digest"]) == 64

    assert "http" in PROVIDER_TARGET_CONNECTORS
    assert ("http", "connect_only") in COMPOSABLE
    assert MODALITY["http"] == "text"

    serializer = HarnessJobCreateSerializer(
        data={
            "agent": {
                "connector": "http",
                "mode": "connect_only",
                "config": {"url": "https://agent.example.com/v1/chat/completions"},
            },
            "artifacts": {"level": "traces"},
            "scenarios": [{"name": "balance check", "goal": "Check account balance"}],
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["source"] == {
        "kind": "provider",
        "visibility": "public",
    }

    domains = _connector_egress_domains(
        {
            "agent": {
                "connector": "http",
                "mode": "connect_only",
                "config": {"url": "https://agent.example.com/v1/chat/completions"},
            }
        },
        {},
    )
    assert "agent.example.com" in domains
