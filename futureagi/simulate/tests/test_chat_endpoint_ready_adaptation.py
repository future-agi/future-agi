"""End-to-end tests for adapting a custom HTTP chat endpoint onto a Ready Simulate environment."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from rest_framework.response import Response

from simulate.serializers.harness_job import (
    PROVIDER_TARGET_CONNECTORS,
    HarnessJobCreateSerializer,
)
from simulate.services import harness_fit, harness_releases
from simulate.services.harness_provider import HostedHarnessProvider
from simulate.services.harness_releases import (
    AGENT_BINDING_SCHEMA,
    COMPOSABLE,
    MODALITY,
    _checked_binding,
    agent_reference,
    check_agent_connection,
    connected_agent_connection,
)
from simulate.services.hosted_harness_gateway import _connector_egress_domains
from simulate.services.canonical_json import canonical_digest


def _http_agent_version(url: str = "https://agent.example.com/v1/chat/completions"):
    agent_def = SimpleNamespace(
        id=uuid.uuid4(),
        provider="others",
        agent_type="text",
        websocket_url=url,
        assistant_id="",
        model="gpt-4o-mini",
        description="Helpful banking assistant",
    )
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        agent_definition_id=agent_def.id,
        agent_definition=agent_def,
        configuration_snapshot={"url": url, "model": "gpt-4o-mini"},
    )


def test_http_chat_endpoint_is_supported_in_fit_serializer_compose_and_egress():
    agent_version = _http_agent_version()

    with patch(
        "simulate.services.harness_code_agents.is_code_agent", return_value=False
    ):
        profile = harness_fit.agent_of(agent_version)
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


def test_create_adaptation_accepts_http_chat_endpoint_without_agent_has_no_tools():
    org = SimpleNamespace(id=uuid.uuid4())
    agent_version = _http_agent_version()
    agent_version.organization_id = org.id
    env_release = SimpleNamespace(
        digest="env-digest-1",
        name="banking",
        object_key="releases/banking.tar.gz",
    )
    suite = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=None,
        digest="suite-digest-1",
        name="banking-suite",
        object_key="releases/banking-suite.tar.gz",
        personas=[
            {"name": "P1", "goal": "Check balance"},
            {"name": "P2", "goal": "Dispute charge"},
            {"name": "P3", "goal": "Lock card"},
        ],
        manifest={"scenarios": [{"key": "s1"}, {"key": "s2"}, {"key": "s3"}]},
    )

    request = SimpleNamespace(
        data={},
        validated_data={
            "agent_version_id": agent_version.id,
            "suite_id": suite.id,
            "name": "Banking Chat Run",
            "idempotency_key": f"idem-{uuid.uuid4().hex}",
            "mode": "run",
        },
    )

    captured: dict = {}

    def fake_submit(_self, _req, _org, payload, idem_key, **_kw):
        captured["payload"] = payload
        captured["idem_key"] = idem_key
        return Response({"id": "job-123", "status": "queued"}, status=202)

    provider = HostedHarnessProvider()
    with (
        patch(
            "simulate.services.harness_provider.request_organization", return_value=org
        ),
        patch(
            "simulate.services.harness_provider.request_workspace", return_value=None
        ),
        patch("simulate.services.hosted_harness.find_replayed_job", return_value=None),
        patch(
            "simulate.services.harness_releases.organization_agent_version",
            return_value=agent_version,
        ),
        patch("simulate.services.harness_releases.visible_suite", return_value=suite),
        patch("simulate.services.harness_releases._chain", return_value=[env_release]),
        patch(
            "simulate.services.harness_code_agents.is_code_agent", return_value=False
        ),
        patch(
            "simulate.services.harness_agent_versions._version_values",
            return_value={},
        ),
        patch(
            "simulate.services.harness_agent_versions._own_provider_row",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_agent_versions._row_values",
            return_value={},
        ),
        patch(
            "simulate.services.harness_fit.resolved_pairing",
            return_value={"lookup_balance": None, "lock_card": None},
        ),
        patch.object(HostedHarnessProvider, "_submit", fake_submit),
    ):
        resp = provider.create_adaptation(request)

    assert resp.status_code == 202, getattr(resp, "data", resp)
    payload = captured["payload"]
    assert payload["agent"]["connector"] == "http"
    assert payload["agent"]["mode"] == "connect_only"
    assert (
        payload["agent"]["config"]["url"]
        == "https://agent.example.com/v1/chat/completions"
    )
    assert payload["metadata"]["adaptation"]["agent_version_id"] == str(
        agent_version.id
    )
    assert payload["scenario_count"] == 3


def test_http_chat_endpoint_connection_checks_and_conversation_only_binding_compose():
    org = SimpleNamespace(id=uuid.uuid4())
    agent_version = _http_agent_version(
        "https://chat.customer.example/v1/chat/completions"
    )
    agent_version.organization_id = org.id

    with (
        patch(
            "simulate.services.harness_agent_versions._version_values", return_value={}
        ),
        patch(
            "simulate.services.harness_agent_versions._own_provider_row",
            return_value=None,
        ),
        patch("simulate.services.harness_agent_versions._row_values", return_value={}),
    ):
        agent, secrets = connected_agent_connection(org, agent_version)
    assert agent == {
        "connector": "http",
        "mode": "connect_only",
        "config": {"url": "https://chat.customer.example/v1/chat/completions"},
    }
    assert secrets == {}

    # Matching connection passes; mismatched URL is refused.
    check_agent_connection(agent_version, agent)
    try:
        check_agent_connection(
            agent_version,
            {
                "connector": "http",
                "mode": "connect_only",
                "config": {"url": "https://evil.example/v1/chat/completions"},
            },
        )
        raise AssertionError("expected mismatch refusal")
    except Exception as exc:
        assert getattr(exc, "code", None) == "agent_connection_mismatch"

    # A conversation_only binding for an HTTP chat endpoint passes _checked_binding
    # using agent_version.id as target_id (never failing on empty config.agent_id).
    ref = agent_reference(agent_version, "http", agent["config"])
    binding_body = {
        "schema_version": AGENT_BINDING_SCHEMA,
        "agent": {
            **ref,
            "provider_target_id": str(agent_version.id),
            "provider_digest": "a" * 64,
        },
        "environment": {"digest": "env-digest-1"},
        "mode": "conversation_only",
        "agent_tools": [],
        "tools": [],
        "fixtures": {},
        "aliases": {},
        "rendering": {},
        "prompt_changes": [],
    }
    binding = {**binding_body, "digest": canonical_digest(binding_body)}
    checked = _checked_binding(
        binding,
        agent=ref,
        target_id=str(agent_version.id),
        environment_digest="env-digest-1",
        suite_digest="suite-digest-1",
        proof=None,
        scenario_keys={"s1", "s2", "s3"},
    )
    assert checked["mode"] == "conversation_only"
    assert checked["agent"]["provider_target_id"] == str(agent_version.id)
