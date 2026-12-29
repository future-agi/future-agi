"""Regression tests ensuring non-voice / chat-endpoint credentials never alias to VAPI_API_KEY."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from rest_framework import status

from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_versions import manual_version
from simulate.services.harness_agent_versions import (
    _key_fields,
    _row_values,
    preflight_agent_version,
    stored_version_values,
    version_values_for,
)
from simulate.services.harness_releases import connected_agent_connection
from simulate.services.hosted_runner import TARGET_API_KEY_ENV
from simulate.services.voice_binding import MARKER

NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
CHAT_URL = "https://agent.acme.test/v1/chat/completions"


def _fake_401(*args, **kwargs):
    response = requests.Response()
    response.status_code = 401
    response._content = b'{"message":"Unauthorized"}'
    return response


def _row(
    *,
    provider_type,
    api_key="sk-secret",
    api_secret="",
    server_url="",
    assistant_id="",
    agent_name="",
    snapshot=None,
    def_provider="",
    def_agent_type="text",
):
    definition = SimpleNamespace(provider=def_provider, agent_type=def_agent_type)
    version = SimpleNamespace(
        configuration_snapshot=snapshot if snapshot is not None else {},
        agent_definition=definition,
    )
    return SimpleNamespace(
        provider_type=provider_type,
        api_key=api_key,
        api_secret=api_secret,
        server_url=server_url,
        assistant_id=assistant_id,
        agent_name=agent_name,
        agent_version=version,
        agent_definition=definition,
        get_api_key=lambda: api_key,
        get_api_secret=lambda: api_secret,
    )


class TestRowValuesAndKeyFields:
    def test_unknown_or_others_provider_type_never_aliases_to_vapi(self):
        others_row = _row(provider_type="others", def_provider="others")
        empty_row = _row(provider_type="", def_provider="others")

        assert _row_values(others_row) == {}
        assert _row_values(empty_row) == {}
        assert _row_values(others_row, allow_chat_endpoint=True) == {
            TARGET_API_KEY_ENV: "sk-secret"
        }
        assert _key_fields("others") == (("api_key", None), ("api_secret", None))
        assert _key_fields("") == (("api_key", None), ("api_secret", None))

    def test_unbound_chat_endpoint_vapi_fallback_row_never_aliases_to_vapi(self):
        row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            snapshot={"provider": "others", "agent_type": "text"},
            def_provider="others",
            def_agent_type="text",
        )

        assert _row_values(row) == {}
        assert _row_values(row, allow_chat_endpoint=True) == {
            TARGET_API_KEY_ENV: "sk-secret"
        }

    def test_bland_row_never_aliases_to_vapi(self):
        stamped = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            assistant_id="pathway-1",
            snapshot={MARKER: {"provider": "bland"}, "provider": "bland"},
            def_provider="bland",
            def_agent_type="voice",
        )
        unstamped = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            assistant_id="pathway-1",
            snapshot={"provider": "bland"},
            def_provider="bland",
            def_agent_type="voice",
        )

        assert _row_values(stamped) == {}
        assert _row_values(unstamped) == {}
        assert _row_values(unstamped, allow_chat_endpoint=True) == {}

    def test_real_voice_and_code_agent_vapi_rows_keep_expected_aliases(self):
        vapi_row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            assistant_id="asst-1",
            snapshot={MARKER: {"provider": "vapi"}, "provider": "vapi"},
            def_provider="vapi",
            def_agent_type="voice",
        )
        code_agent_row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            snapshot={},
            def_provider="",
            def_agent_type="text",
        )
        http_code_agent_row = _row(
            provider_type=ProviderCredentials.ProviderType.VAPI,
            snapshot={"provider": "http"},
            def_provider="http",
            def_agent_type="text",
        )
        retell_row = _row(
            provider_type=ProviderCredentials.ProviderType.RETELL,
            assistant_id="agent-1",
            snapshot={"provider": "retell"},
            def_provider="retell",
            def_agent_type="voice",
        )
        livekit_row = _row(
            provider_type=ProviderCredentials.ProviderType.LIVEKIT,
            api_key="lk-key",
            api_secret="lk-secret",
            server_url="wss://lk.example.test",
            agent_name="worker-1",
            snapshot={"provider": "livekit"},
            def_provider="livekit",
            def_agent_type="voice",
        )

        assert _row_values(vapi_row) == {"VAPI_API_KEY": "sk-secret"}
        assert _row_values(code_agent_row) == {"VAPI_API_KEY": "sk-secret"}
        assert _row_values(http_code_agent_row) == {"VAPI_API_KEY": "sk-secret"}
        assert _row_values(retell_row) == {"RETELL_API_KEY": "sk-secret"}
        assert _row_values(livekit_row) == {
            "LIVEKIT_URL": "wss://lk.example.test",
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        }
        assert _key_fields(ProviderCredentials.ProviderType.VAPI) == (
            ("api_key", "VAPI_API_KEY"),
            ("api_secret", None),
        )
        assert _key_fields(ProviderCredentials.ProviderType.RETELL) == (
            ("api_key", "RETELL_API_KEY"),
            ("api_secret", None),
        )


@pytest.mark.django_db
class TestChatEndpointPreflightCredentials:
    @pytest.fixture(autouse=True)
    def versioning_on(self, settings):
        settings.HARNESS_VERSIONING_ENABLED = True
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
        settings.HARNESS_PROVIDER = "hosted"

    def _connect_authenticated_chat_endpoint(self, auth_client, *, api_key):
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            {
                "agent_name": f"Chat Endpoint {uuid.uuid4().hex[:8]}",
                "agent_type": "text",
                "provider": "others",
                "websocket_url": CHAT_URL,
                "authentication_method": "api_key",
                "api_key": api_key,
                "model": "gpt-4o-mini",
                "description": "Answer support questions briefly.",
                "commit_message": "Connected from Agents",
                "inbound": True,
                "languages": ["en"],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content
        return AgentDefinition.objects.get(id=response.json()["agent"]["id"])

    def test_authenticated_chat_endpoint_preflight_never_probes_vapi_and_activates(
        self, auth_client
    ):
        secret = "sk-private-chat-endpoint-token"
        definition = self._connect_authenticated_chat_endpoint(
            auth_client, api_key=secret
        )
        version = AgentVersion.objects.get(agent_definition=definition)

        # Confirm sync_provider_credentials created the unstamped ProviderCredentials row.
        assert ProviderCredentials.objects.filter(agent_version=version).exists()

        probed = []

        def record_probe(method, url, **kwargs):
            probed.append((method, url, kwargs))
            return _fake_401()

        with (
            patch(
                "simulate.services.harness_credential_probes._request",
                side_effect=record_probe,
            ),
            patch(NUDGE),
        ):
            result = preflight_agent_version(version)

        assert probed == [], f"Unexpected credential probe requests: {probed}"
        assert result.status == HarnessAgentVersionRuntime.PreflightStatus.PASSED
        version.refresh_from_db()
        assert version.status == AgentVersion.StatusChoices.ACTIVE
        assert definition.active_version.id == version.id

        values = stored_version_values(version.id)
        assert values == {TARGET_API_KEY_ENV: secret}
        assert "VAPI_API_KEY" not in values

        preflight = auth_client.get(
            f"/simulate/agent-definitions/{definition.id}/build-preflight/"
        )
        assert preflight.status_code == status.HTTP_200_OK, preflight.content
        body = preflight.json()
        assert body["ok"] is True
        assert body["version_id"] == str(version.id)

        conn, secrets = connected_agent_connection(definition.organization, version)
        assert conn["connector"] == "http"
        assert conn["config"]["url"] == CHAT_URL
        assert secrets == {"API_KEY": secret}

    def test_chat_endpoint_child_versions_do_not_inherit_vapi_key_or_probe_vapi(
        self, auth_client, user
    ):
        secret = "sk-private-chat-endpoint-v1"
        definition = self._connect_authenticated_chat_endpoint(
            auth_client, api_key=secret
        )
        v1 = AgentVersion.objects.get(agent_definition=definition)
        probed = []

        def record_probe(method, url, **kwargs):
            probed.append((method, url, kwargs))
            return _fake_401()

        with (
            patch(
                "simulate.services.harness_credential_probes._request",
                side_effect=record_probe,
            ),
            patch(NUDGE),
        ):
            assert (
                preflight_agent_version(v1).status
                == HarnessAgentVersionRuntime.PreflightStatus.PASSED
            )
            v2 = manual_version(definition, prompt="Updated concise prompt.", user=user)
            assert (
                preflight_agent_version(v2).status
                == HarnessAgentVersionRuntime.PreflightStatus.PASSED
            )
            v2_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
                agent_version=v2
            )
            assert "VAPI_API_KEY" not in (v2_runtime.credential_fingerprints or {})
            assert stored_version_values(v2.id) == {TARGET_API_KEY_ENV: secret}

            edit_resp = auth_client.put(
                f"/simulate/agent-definitions/{definition.id}/edit/",
                {
                    "websocket_url": "https://agent-v2.acme.test/v1/chat/completions",
                    "api_key": "sk-private-chat-endpoint-v3",
                },
                format="json",
            )
            assert edit_resp.status_code == status.HTTP_200_OK, edit_resp.content
            v3 = (
                AgentVersion.objects.filter(agent_definition=definition)
                .order_by("-version_number")
                .first()
            )
            assert (
                preflight_agent_version(v3).status
                == HarnessAgentVersionRuntime.PreflightStatus.PASSED
            )

        assert probed == [], f"Unexpected credential probe requests: {probed}"
        v3_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version=v3
        )
        assert "VAPI_API_KEY" not in (v3_runtime.credential_fingerprints or {})
        assert stored_version_values(v3.id) == {
            TARGET_API_KEY_ENV: "sk-private-chat-endpoint-v3"
        }
        assert "VAPI_API_KEY" not in stored_version_values(v1.id)
        assert "VAPI_API_KEY" not in stored_version_values(v2.id)

    def test_legacy_orm_chat_endpoint_without_runtime_reads_target_api_key_not_vapi(
        self, organization, workspace
    ):
        definition = AgentDefinition.no_workspace_objects.create(
            agent_name="Legacy HTTP Chat",
            agent_type="text",
            provider="others",
            assistant_id="",
            websocket_url=CHAT_URL,
            model="gpt-4o-mini",
            description="Help customers.",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.no_workspace_objects.create(
            agent_definition=definition,
            version_number=1,
            version_name="v1",
            organization=organization,
            workspace=workspace,
            description="Help customers.",
            commit_message="initial",
            configuration_snapshot={},
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-legacy-chat-key",
        )

        values = version_values_for(None, version.id, job=None)
        assert values == {TARGET_API_KEY_ENV: "sk-legacy-chat-key"}
        assert "VAPI_API_KEY" not in values

        conn, secrets = connected_agent_connection(organization, version)
        assert conn["connector"] == "http"
        assert secrets == {"API_KEY": "sk-legacy-chat-key"}
