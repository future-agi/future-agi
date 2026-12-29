"""Regression tests for chat endpoint agent source classification and filtering."""

from types import SimpleNamespace

import pytest
from rest_framework import status

from simulate.constants.agent_filters import AGENT_SOURCE_FILTERS, AGENT_SOURCE_VALUES
from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from simulate.serializers.requests.agent_definition import (
    AgentDefinitionFilterSerializer,
)
from simulate.services.agent_overview import _resolve_agent_source, annotate_agent_rows
from simulate.services.agent_versions import (
    _FIRST_VERSION_KINDS,
    _configured_connector,
    _first_version_connector,
    unchecked_version_message,
)

AGENTS = "/simulate/agent-definitions/"


def _stub(
    *,
    provider="others",
    agent_type=AgentDefinition.AgentTypeChoices.TEXT,
    websocket_url="",
    contact_number="",
    assistant_id="",
):
    return SimpleNamespace(
        provider=provider,
        agent_type=agent_type,
        websocket_url=websocket_url,
        contact_number=contact_number,
        assistant_id=assistant_id,
    )


class TestChatEndpointSourceResolution:
    @pytest.mark.parametrize(
        "url",
        [
            "https://agent.acme.test/v1/chat/completions",
            "HTTPS://agent.acme.test/v1/chat/completions",
            "http://agent.acme.test/chat",
            "wss://agent.acme.test/ws",
            "ws://agent.acme.test/ws",
        ],
    )
    def test_chat_endpoint_urls_resolve_to_chat_endpoint_source(self, url):
        agent = _stub(provider="others", agent_type="text", websocket_url=url)
        assert _configured_connector(agent) == "chat_endpoint"
        assert (
            _resolve_agent_source(
                agent,
                agent_kind=None,
                version_source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
                build_source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            )
            == "chat_endpoint"
        )

    def test_http_provider_is_a_chat_endpoint_and_code_agents_keep_their_source(self):
        http_agent = _stub(provider="http", agent_type="text")
        assert _configured_connector(http_agent) == "chat_endpoint"
        assert (
            _resolve_agent_source(
                http_agent,
                agent_kind=None,
                version_source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
                build_source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            )
            == "chat_endpoint"
        )
        assert (
            _resolve_agent_source(
                http_agent,
                agent_kind="source",
                version_source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
                build_source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            )
            == "github"
        )
        assert (
            _resolve_agent_source(
                http_agent,
                agent_kind=None,
                version_source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
                build_source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
            )
            == "archive"
        )

    def test_phone_and_non_chat_others_agents_are_unchanged(self):
        phone = _stub(
            provider="others",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+14155550199",
        )
        bare_others = _stub(provider="others", agent_type="text", websocket_url="")
        voice_ws = _stub(
            provider="others",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            websocket_url="wss://voice.acme.test/ws",
        )
        ftp_others = _stub(
            provider="others",
            agent_type="text",
            websocket_url="ftp://files.acme.test/chat",
        )

        assert _configured_connector(phone) == "phone"
        assert _configured_connector(bare_others) == "others"
        assert _configured_connector(voice_ws) == "others"
        assert _configured_connector(ftp_others) == "others"

    def test_filter_serializer_accepts_chat_endpoint_source(self):
        assert "chat_endpoint" in AGENT_SOURCE_VALUES
        assert "chat_endpoint" in AGENT_SOURCE_FILTERS

        valid = AgentDefinitionFilterSerializer(data={"source": "chat_endpoint"})
        assert valid.is_valid(), valid.errors
        assert valid.validated_data["source"] == ["chat_endpoint"]

        invalid = AgentDefinitionFilterSerializer(data={"source": "not-a-source"})
        assert not invalid.is_valid()

    def test_first_version_connector_keeps_http_for_build_made_http_agents(self):
        http_without_url = _stub(provider="http", agent_type="text", websocket_url="")
        http_with_https = _stub(
            provider="http",
            agent_type="text",
            websocket_url="https://agent.acme.test/chat",
        )
        others_with_https = _stub(
            provider="others",
            agent_type="text",
            websocket_url="https://agent.acme.test/chat",
        )
        http_with_ws = _stub(
            provider="http",
            agent_type="text",
            websocket_url="wss://agent.acme.test/ws",
        )
        others_with_ws = _stub(
            provider="others",
            agent_type="text",
            websocket_url="wss://agent.acme.test/ws",
        )

        assert _first_version_connector(http_without_url) == "http"
        assert _first_version_connector(http_with_https) == "http"
        assert _first_version_connector(others_with_https) == "http"
        assert _first_version_connector(http_with_ws) == "http"
        assert "http" in _FIRST_VERSION_KINDS
        assert "Add a version of the agent" in unchecked_version_message(
            http_without_url, "v1"
        )
        assert _first_version_connector(others_with_ws) == "chat_endpoint"
        assert "chat_endpoint" not in _FIRST_VERSION_KINDS


@pytest.mark.django_db
class TestChatEndpointSourceListAndDetailAPI:
    def _create_agent(self, organization, workspace, name, **fields):
        return AgentDefinition.objects.create(
            agent_name=name,
            agent_type=fields.pop("agent_type", AgentDefinition.AgentTypeChoices.TEXT),
            provider=fields.pop("provider", "others"),
            description="Assistant",
            inbound=True,
            organization=organization,
            workspace=workspace,
            **fields,
        )

    def test_chat_endpoint_agents_report_source_and_filter_consistently(
        self, auth_client, organization, workspace
    ):
        http_chat = self._create_agent(
            organization,
            workspace,
            "HTTP Chat",
            websocket_url="https://agent.acme.test/v1/chat/completions",
        )
        ws_chat = self._create_agent(
            organization,
            workspace,
            "WS Chat",
            websocket_url="wss://agent.acme.test/ws",
        )
        phone = self._create_agent(
            organization,
            workspace,
            "Phone Line",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+14155550199",
        )
        bare_others = self._create_agent(
            organization,
            workspace,
            "Legacy Others",
            websocket_url="",
        )
        build_http = self._create_agent(
            organization,
            workspace,
            "Build HTTP",
            provider="http",
        )
        vapi = self._create_agent(
            organization,
            workspace,
            "Vapi Line",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            provider="vapi",
            assistant_id="asst-1",
        )

        listed = auth_client.get(AGENTS, {"limit": 50})
        assert listed.status_code == status.HTTP_200_OK, listed.content
        by_name = {row["agent_name"]: row for row in listed.json()["results"]}
        assert by_name["HTTP Chat"]["source"] == "chat_endpoint"
        assert by_name["WS Chat"]["source"] == "chat_endpoint"
        assert by_name["Build HTTP"]["source"] == "chat_endpoint"
        assert by_name["Phone Line"]["source"] == "phone"
        assert by_name["Legacy Others"]["source"] == "others"
        assert by_name["Vapi Line"]["source"] == "vapi"

        detail = auth_client.get(f"{AGENTS}{http_chat.id}/")
        assert detail.status_code == status.HTTP_200_OK, detail.content
        assert detail.json()["source"] == "chat_endpoint"

        filtered = auth_client.get(AGENTS, {"limit": 50, "source": "chat_endpoint"})
        assert filtered.status_code == status.HTTP_200_OK, filtered.content
        filtered_names = sorted(row["agent_name"] for row in filtered.json()["results"])
        assert filtered_names == ["Build HTTP", "HTTP Chat", "WS Chat"]

        combined = auth_client.get(
            AGENTS, {"limit": 50, "source": ["chat_endpoint", "phone"]}
        )
        assert combined.status_code == status.HTTP_200_OK, combined.content
        assert sorted(row["agent_name"] for row in combined.json()["results"]) == [
            "Build HTTP",
            "HTTP Chat",
            "Phone Line",
            "WS Chat",
        ]

        oracle = {
            agent.agent_name: agent._source
            for agent in annotate_agent_rows(
                AgentDefinition.objects.filter(
                    id__in=[
                        http_chat.id,
                        ws_chat.id,
                        build_http.id,
                        phone.id,
                        bare_others.id,
                        vapi.id,
                    ]
                ),
                workspace=workspace,
            )
        }
        assert oracle == {
            "HTTP Chat": "chat_endpoint",
            "WS Chat": "chat_endpoint",
            "Build HTTP": "chat_endpoint",
            "Phone Line": "phone",
            "Legacy Others": "others",
            "Vapi Line": "vapi",
        }
