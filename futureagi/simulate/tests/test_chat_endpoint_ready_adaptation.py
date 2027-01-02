import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import AgentDefinition, AgentVersion, HostedHarnessJob
from simulate.serializers.harness_job import (
    PROVIDER_TARGET_CONNECTORS,
    HarnessJobCreateSerializer,
)
from simulate.services import harness_fit
from simulate.services.harness_fit import is_chat_endpoint_agent
from simulate.services.harness_releases import COMPOSABLE, MODALITY
from simulate.services.hosted_harness_gateway import _connector_egress_domains
from simulate.tests import test_harness_release_fit as release_fit

# The ready world and the fit stubs of the release-fit tests, shared as fixtures.
retail = release_fit.retail
fitted = release_fit.fitted
ADAPTATIONS = release_fit.ADAPTATIONS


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

    with (
        patch(
            "simulate.services.harness_code_agents.is_code_agent", return_value=False
        ),
        patch(
            "simulate.services.harness_releases.HarnessAgentVersionRuntime"
        ) as runtimes,
    ):
        runtimes.no_workspace_objects.filter.return_value.only.return_value.first.return_value = None
        profile = harness_fit.agent_of(agent_version, allow_empty_tools=True)
    assert profile["tools"] == []
    assert profile["platform_actions"] == []
    assert profile["instructions"] == "Helpful banking assistant"
    assert (
        isinstance(profile["digest"], str)
        and profile["digest"].startswith("sha256:")
        and len(profile["digest"].removeprefix("sha256:")) == 64
    )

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


def _chat_endpoint_version(organization, *, url):
    definition = AgentDefinition.no_workspace_objects.create(
        agent_name="Teller",
        agent_type="text",
        provider="others",
        websocket_url=url,
        model="teller-1",
        inbound=True,
        organization=organization,
        description="You are Teller, a banking assistant.",
    )
    return AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        version_number=1,
        version_name="v1",
        organization=organization,
        description="",
        commit_message="",
    )


@pytest.mark.django_db
def test_only_an_others_text_agent_with_an_http_url_is_a_chat_endpoint(organization):
    assert is_chat_endpoint_agent(
        _chat_endpoint_version(organization, url="https://agent.example.com/chat")
    )
    assert not is_chat_endpoint_agent(
        _chat_endpoint_version(organization, url="wss://agent.example.com/chat")
    )


@pytest.mark.django_db
def test_a_chat_endpoint_agent_is_adapted_on_the_ready_path(
    auth_client, organization, retail, fitted, monkeypatch
):
    """The Ready adaptation of a tool-less HTTP chat endpoint is not refused with
    agent_has_no_tools: it goes through create_adaptation's own resolve step."""
    from simulate.services import harness_provider
    from simulate.temporal import client

    monkeypatch.setattr(
        client, "start_hosted_harness_gateway_workflow", lambda job_id, *args: None
    )
    monkeypatch.setattr(
        harness_provider, "_validate_known_hosted_egress", lambda *args: None
    )
    retail.personas = [{"name": "Gareth Hughes"}]
    retail.save(update_fields=["personas"])
    version = _chat_endpoint_version(
        organization, url="https://agent.example.com/v1/chat/completions"
    )

    response = auth_client.post(
        f"{ADAPTATIONS}/",
        {
            "suite_id": str(retail.id),
            "agent_version_id": str(version.id),
            "name": "Retail",
            "idempotency_key": f"adapt-{uuid.uuid4()}",
        },
        format="json",
    )

    assert response.status_code == 202, response.content
    assert "agent_has_no_tools" not in response.content.decode()
    job = HostedHarnessJob.no_workspace_objects.get(
        organization=organization, payload__metadata__adaptation__isnull=False
    )
    agent = job.payload["agent"]
    assert (agent["connector"], agent["mode"]) == ("http", "connect_only")
    assert agent["config"]["url"] == "https://agent.example.com/v1/chat/completions"
