"""Regression tests for masking provider keys in agent-definition responses."""

from unittest.mock import patch

import pytest
from django.db import DatabaseError
from rest_framework import status
from structlog.testing import capture_logs

from accounts.tests.test_rbac_regressions import _viewer_client
from agentcc.services.credential_manager import mask_key
from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.serializers.agent_definition import (
    AgentDefinitionSerializer,
    AgentDefinitionUpdateSerializer,
)
from simulate.services.agent_definition import MASKED_VALUE

pytestmark = [pytest.mark.django_db, pytest.mark.api]

EDIT_URL = "/simulate/agent-definitions/{}/edit/"
OPERATIONS_URL = "/simulate/api/agent-definition-operations/"

LEGACY_KEY = "sk-legacy-provider-secret-123456"
POST_LEGACY_KEY = "sk-post-legacy-secret-654321"
EDIT_DB_SENTINEL = "sk-edit-db-row-sentinel-987654"
VAPI_KEY = "sk-vapi-ops-secret-112233"
LIVEKIT_KEY = "lk-ops-key-44556677"
LIVEKIT_SECRET = "lk-ops-secret-value-889900112233"


def _legacy_agent(
    organization,
    workspace,
    *,
    name: str = "Legacy Key Agent",
    api_key: str = LEGACY_KEY,
    provider: str = "others",
    agent_type: str = AgentDefinition.AgentTypeChoices.TEXT,
    with_version: bool = True,
):
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=name,
        agent_type=agent_type,
        provider=provider,
        inbound=True,
        languages=["en"],
        description="Initial legacy prompt",
        api_key=api_key,
        organization=organization,
        workspace=workspace,
    )
    version = None
    if with_version:
        version = agent.create_version(
            description="Initial legacy prompt",
            commit_message="Initial version",
            status=AgentVersion.StatusChoices.ACTIVE,
            organization_id=organization.id,
            workspace=workspace,
        )
    return agent, version


class TestEditAgentDefinitionSafeError:
    """PUT /simulate/agent-definitions/{agent_id}/edit/ never echoes raw DB errors."""

    def test_edit_db_error_returns_fixed_message_without_row_details(
        self, organization, workspace, signed_in_client
    ):
        agent, _version = _legacy_agent(
            organization,
            workspace,
            name="Edit Error Agent",
            api_key=EDIT_DB_SENTINEL,
        )
        db_error = DatabaseError(
            "duplicate key value violates unique constraint "
            '"simulate_agent_definition_pkey"\n'
            f'DETAIL:  Failing row contains ({agent.id}, "{EDIT_DB_SENTINEL}", '
            '"ws-header-sentinel").'
        )

        with (
            capture_logs() as logs,
            patch.object(AgentDefinition, "save", side_effect=db_error),
        ):
            response = signed_in_client.put(
                EDIT_URL.format(agent.id),
                {"description": "Updated description"},
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        body = response.json()
        raw_body = response.content.decode()
        assert body["status"] is False
        assert body["code"] == "server_error"
        assert body["result"] == "Failed to update agent definition"
        assert body["message"] == "Failed to update agent definition"
        assert EDIT_DB_SENTINEL not in raw_body
        assert "Failing row" not in raw_body
        assert "ws-header-sentinel" not in raw_body

        failure_events = [
            event
            for event in logs
            if event.get("event") == "update_agent_definition_failed"
        ]
        assert len(failure_events) == 1
        assert failure_events[0]["agent_id"] == str(agent.id)
        assert failure_events[0]["error_type"] == "DatabaseError"
        assert EDIT_DB_SENTINEL not in str(logs)
        assert "Failing row" not in str(logs)

    def test_edit_success_still_masks_legacy_api_key(
        self, organization, workspace, signed_in_client
    ):
        agent, _version = _legacy_agent(
            organization,
            workspace,
            name="Edit Clean Agent",
            api_key=EDIT_DB_SENTINEL,
        )

        response = signed_in_client.put(
            EDIT_URL.format(agent.id),
            {"description": "Cleanly updated description"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["agent"]["description"] == "Cleanly updated description"
        assert body["agent"]["api_key"] == mask_key(EDIT_DB_SENTINEL)
        assert EDIT_DB_SENTINEL not in response.content.decode()


class TestAgentOperationsResponseMasking:
    """CRUD write responses mask provider keys even without a credential row."""

    def test_operations_patch_masks_legacy_api_key_without_credentials_row(
        self, organization, workspace, signed_in_client
    ):
        agent, version = _legacy_agent(
            organization, workspace, name="Legacy Patch Agent"
        )

        response = signed_in_client.patch(
            f"{OPERATIONS_URL}{agent.id}/",
            {"description": "Patched legacy description"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["description"] == "Patched legacy description"
        assert body["api_key"] == mask_key(LEGACY_KEY)
        assert LEGACY_KEY not in response.content.decode()
        assert not ProviderCredentials.objects.filter(agent_version=version).exists()
        stored = AgentDefinition.no_workspace_objects.get(pk=agent.pk)
        assert stored.api_key == LEGACY_KEY

    def test_operations_put_masks_legacy_api_key_without_credentials_row(
        self, organization, workspace, signed_in_client
    ):
        agent, version = _legacy_agent(organization, workspace, name="Legacy Put Agent")

        response = signed_in_client.put(
            f"{OPERATIONS_URL}{agent.id}/",
            {
                "agent_name": "Legacy Put Agent Updated",
                "agent_type": "text",
                "inbound": True,
                "languages": ["en"],
                "description": "Replaced via operations PUT",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["description"] == "Replaced via operations PUT"
        assert body["api_key"] == mask_key(LEGACY_KEY)
        assert LEGACY_KEY not in response.content.decode()
        assert not ProviderCredentials.objects.filter(agent_version=version).exists()

    def test_operations_post_masks_legacy_api_key_when_no_credentials_row_written(
        self, settings, organization, workspace, signed_in_client
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True

        response = signed_in_client.post(
            OPERATIONS_URL,
            {
                "agent_name": "Ops Post Legacy Agent",
                "agent_type": "text",
                "provider": "others",
                "inbound": True,
                "languages": ["en"],
                "description": "Created via operations POST",
                "api_key": POST_LEGACY_KEY,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        body = response.json()
        assert body["api_key"] == mask_key(POST_LEGACY_KEY)
        assert POST_LEGACY_KEY not in response.content.decode()
        assert not ProviderCredentials.objects.filter(
            agent_version__agent_definition_id=body["id"]
        ).exists()

    def test_operations_post_with_provider_credentials_masks_vapi_and_livekit(
        self, organization, workspace, signed_in_client
    ):
        vapi_resp = signed_in_client.post(
            OPERATIONS_URL,
            {
                "agent_name": "Ops Vapi Agent",
                "agent_type": "voice",
                "provider": "vapi",
                "contact_number": "+14155550199",
                "inbound": True,
                "languages": ["en"],
                "description": "Vapi agent via operations POST",
                "assistant_id": "asst_ops_vapi_123",
                "api_key": VAPI_KEY,
                "authentication_method": "api_key",
            },
            format="json",
        )
        assert vapi_resp.status_code == status.HTTP_201_CREATED, vapi_resp.content
        vapi_body = vapi_resp.json()
        assert vapi_body["api_key"] == mask_key(VAPI_KEY)
        assert VAPI_KEY not in vapi_resp.content.decode()

        get_resp = signed_in_client.get(f"{OPERATIONS_URL}{vapi_body['id']}/")
        assert get_resp.status_code == status.HTTP_200_OK, get_resp.content
        assert get_resp.json()["api_key"] == vapi_body["api_key"]

        lk_resp = signed_in_client.post(
            OPERATIONS_URL,
            {
                "agent_name": "Ops LiveKit Agent",
                "agent_type": "voice",
                "provider": "livekit_bridge",
                "inbound": True,
                "languages": ["en"],
                "description": "LiveKit agent via operations POST",
                "livekit_url": "wss://lk.example.test",
                "livekit_api_key": LIVEKIT_KEY,
                "livekit_api_secret": LIVEKIT_SECRET,
                "livekit_agent_name": "ops-desk",
            },
            format="json",
        )
        assert lk_resp.status_code == status.HTTP_201_CREATED, lk_resp.content
        lk_body = lk_resp.json()
        assert lk_body["livekit_api_key"] == mask_key(LIVEKIT_KEY)
        assert lk_body["api_key"] == ""
        assert "livekit_api_secret" not in lk_body
        assert LIVEKIT_KEY not in lk_resp.content.decode()
        assert LIVEKIT_SECRET not in lk_resp.content.decode()


class TestLegacyKeyMaskingEdgeCases:
    """Edge cases for legacy key masking across serializers and roles."""

    def test_viewer_read_and_read_only_serializer_context_hide_legacy_key(
        self, organization, workspace
    ):
        agent, _version = _legacy_agent(
            organization, workspace, name="Viewer Legacy Agent"
        )

        resp = _viewer_client(organization, workspace).get(
            f"{OPERATIONS_URL}{agent.id}/"
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json()["api_key"] == ""
        assert LEGACY_KEY[:4] not in resp.content.decode()

        serialized = AgentDefinitionSerializer(
            agent, context={"read_only_user": True}
        ).data
        assert serialized["api_key"] == ""
        assert LEGACY_KEY[:4] not in str(serialized)

        update_serialized = AgentDefinitionUpdateSerializer(
            agent, context={"read_only_user": True}
        ).data
        assert update_serialized["api_key"] == ""
        assert LEGACY_KEY[:4] not in str(update_serialized)

    def test_serializer_masks_short_encrypted_livekit_and_update_serializer_keys(
        self, organization, workspace
    ):
        short_agent, _ = _legacy_agent(
            organization, workspace, name="Short Key Agent", api_key="short"
        )
        enc_agent, _ = _legacy_agent(
            organization,
            workspace,
            name="Encrypted Prefix Agent",
            api_key="enc::gAAAAABopaque-tail-9999",
        )
        livekit_agent, _ = _legacy_agent(
            organization,
            workspace,
            name="Legacy LiveKit Agent",
            provider="livekit",
            api_key=LEGACY_KEY,
        )

        assert AgentDefinitionSerializer(short_agent).data["api_key"] == "****"

        enc_data = AgentDefinitionSerializer(enc_agent).data
        assert enc_data["api_key"] == MASKED_VALUE
        assert "enc::" not in str(enc_data)
        assert "9999" not in str(enc_data)

        lk_data = AgentDefinitionSerializer(livekit_agent).data
        assert lk_data["api_key"] == ""
        assert LEGACY_KEY not in str(lk_data)

        update_data = AgentDefinitionUpdateSerializer(
            _legacy_agent(organization, workspace, name="Update Serializer Agent")[0]
        ).data
        assert update_data["api_key"] == mask_key(LEGACY_KEY)
        assert LEGACY_KEY not in str(update_data)

    def test_serializer_falls_back_to_latest_version_creds_and_handles_corrupt_key(
        self, organization, workspace
    ):
        agent, _active = _legacy_agent(
            organization,
            workspace,
            name="Fallback Version Agent",
            provider="vapi",
            api_key=LEGACY_KEY,
        )
        latest = agent.create_version(
            description="Draft with creds",
            commit_message="v2",
            status=AgentVersion.StatusChoices.DRAFT,
            organization_id=organization.id,
            workspace=workspace,
        )
        creds = ProviderCredentials.objects.create(
            agent_version=latest,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key=VAPI_KEY,
            assistant_id="asst_latest_v2",
        )

        serialized = AgentDefinitionSerializer(agent).data
        assert serialized["api_key"] == mask_key(VAPI_KEY)
        assert VAPI_KEY not in str(serialized)
        assert LEGACY_KEY not in str(serialized)

        ProviderCredentials.objects.filter(pk=creds.pk).update(
            api_key="enc::not-valid-fernet-token"
        )
        corrupt_serialized = AgentDefinitionSerializer(agent).data
        assert corrupt_serialized["api_key"] == MASKED_VALUE
        assert "not-valid-fernet-token" not in str(corrupt_serialized)
