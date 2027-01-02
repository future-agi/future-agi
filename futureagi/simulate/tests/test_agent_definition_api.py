"""
API integration tests for Agent Definition endpoints.

Tests cover:
- AgentDefinitionView: GET /simulate/agent-definitions/ (list + bulk delete)
- CreateAgentDefinitionView: POST /simulate/agent-definitions/create/
- AgentDefinitionDetailView: GET /simulate/agent-definitions/{id}/
- EditAgentDefinitionView: PUT /simulate/agent-definitions/{id}/edit/
- DeleteAgentDefinitionView: DELETE /simulate/agent-definitions/{id}/delete/
- AgentDefinitionOperationsViewSet: POST fetch_assistant_from_provider
"""

import json
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.db import DatabaseError, connection
from django.test import override_settings
from jsonschema import Draft7Validator
from rest_framework import status

from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_definition import ProviderCredentials
from simulate.models.agent_setup import AgentVersionSetup
from simulate.services.agent_connect import found_check_required
from simulate.services.agent_setup import stored_agent
from simulate.services.agent_versions import set_production, sync_version
from simulate.services.provider_profile import (
    CONNECT_SDK_VERSION,
    PLATFORM_SDK_VERSION,
    profile_digest,
    profile_for_version,
)
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_provider_sync import GET, VAPI, provider_answer
from simulate.views import agent_definition as agent_definition_views
from tfc.capabilities import service as capabilities_service
from tfc.capabilities import testing as capability_testing
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation
from tracer.services import observability_switch
from tracer.tests.test_observability_switch import (
    _agent,
    _agent_with_row,
    _created,
    _statements,
    _stored_agent,
    agent_update_columns,
    make_summary,
    seams,
)

preserve_capability_service = capability_testing.preserve_capability_service

# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def agent_definition(db, organization, workspace):
    """Create a voice agent definition."""
    return AgentDefinition.objects.create(
        agent_name="Test Voice Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        description="Test voice agent for API testing",
        provider="vapi",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def agent_definition_text(db, organization, workspace):
    """Create a text agent definition."""
    return AgentDefinition.objects.create(
        agent_name="Test Text Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Test text agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def agent_version(db, agent_definition):
    """Create an active version for the agent definition."""
    return agent_definition.create_version(
        description="Initial version",
        commit_message="First version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )


@pytest.fixture
def self_hosted_default(preserve_capability_service, monkeypatch):
    """A self-hosted install that leaves COLLECTOR_SERVICE_GRANTS_ENABLED unset."""
    monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        yield


# ============================================================================
# TestListAgentDefinitions
# ============================================================================


def _json_schema(value):
    """Convert Swagger 2 nullability to JSON Schema for response validation."""
    if isinstance(value, list):
        return [_json_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    schema = {
        key: _json_schema(item) for key, item in value.items() if key != "x-nullable"
    }
    return {"anyOf": [schema, {"type": "null"}]} if value.get("x-nullable") else schema


@pytest.mark.integration
@pytest.mark.api
class TestListAgentDefinitions:
    """Tests for GET /simulate/agent-definitions/"""

    def test_list_success(self, auth_client, agent_definition):
        response = auth_client.get("/simulate/agent-definitions/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "results" in data
        assert "count" in data
        assert data["count"] >= 1
        # Verify response contains the agent
        agent_ids = [r["id"] for r in data["results"]]
        assert str(agent_definition.id) in agent_ids

    def test_list_response_matches_swagger(
        self, auth_client, agent_definition, agent_version, agent_definition_text
    ):
        path = "/simulate/agent-definitions/"
        swagger_path = (
            Path(__file__).resolve().parents[3] / "api_contracts/openapi/swagger.json"
        )
        swagger = json.loads(swagger_path.read_text(encoding="utf-8"))
        schema = swagger["paths"][path]["get"]["responses"]["200"]["schema"]
        validator = Draft7Validator(
            _json_schema({**schema, "definitions": swagger["definitions"]}),
            format_checker=Draft7Validator.FORMAT_CHECKER,
        )
        items = {}
        for page in (1, 2):
            response = auth_client.get(path, {"limit": 1, "page": page})
            assert response.status_code == status.HTTP_200_OK
            data = response.json()
            validator.validate(data)
            assert (data["previous"] is None) == (page == 1)
            assert (data["next"] is None) == (page == 2)
            items.update((item["id"], item) for item in data["results"])

        versioned = items[str(agent_definition.id)]
        assert versioned["latest_version"] == agent_version.version_number
        assert versioned["latest_version_id"] == str(agent_version.id)
        unversioned = items[str(agent_definition_text.id)]
        assert unversioned["latest_version"] is None
        assert unversioned["latest_version_id"] is None

    def test_list_empty(self, auth_client):
        response = auth_client.get("/simulate/agent-definitions/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 0
        assert data["results"] == []

    def test_search_by_name(self, auth_client, agent_definition):
        response = auth_client.get("/simulate/agent-definitions/?search=Test+Voice")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] >= 1

    def test_filter_by_agent_type(
        self, auth_client, agent_definition, agent_definition_text
    ):
        response = auth_client.get("/simulate/agent-definitions/?agent_type=voice")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        for result in data["results"]:
            assert result["agent_type"] == "voice"

    def test_rejects_unknown_query_params(self, auth_client):
        response = auth_client.get("/simulate/agent-definitions/?legacyFilter=voice")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacyFilter"] == ["Unknown field."]

    def test_pin_agent_definition_id(self, auth_client, agent_definition):
        response = auth_client.get(
            f"/simulate/agent-definitions/?agent_definition_id={agent_definition.id}"
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["results"][0]["id"] == str(agent_definition.id)

    def test_pin_agent_definition_id_preserves_all_rows_across_pages(
        self, auth_client, organization
    ):
        from datetime import timedelta

        from django.utils import timezone

        from simulate.models import AgentDefinition

        base_time = timezone.now() - timedelta(hours=4)
        created = []
        for idx, name in enumerate(["Agent P", "Agent C", "Agent B", "Agent A"]):
            agent = AgentDefinition.objects.create(
                organization=organization,
                agent_name=name,
                agent_type=AgentDefinition.AgentTypeChoices.TEXT,
                provider="openai",
                inbound=False,
                deleted=False,
            )
            AgentDefinition.objects.filter(pk=agent.pk).update(
                created_at=base_time + timedelta(minutes=idx * 10),
                updated_at=base_time + timedelta(minutes=idx * 10),
            )
            created.append(agent)

        agent_p, agent_c, agent_b, agent_a = created

        def collect_pages(extra_query=""):
            pages = []
            page = 1
            while True:
                qs = f"?page={page}&limit=2{extra_query}"
                resp = auth_client.get(f"/simulate/agent-definitions/{qs}")
                assert resp.status_code == status.HTTP_200_OK
                body = resp.json()
                assert body["count"] == 4
                pages.append([row["id"] for row in body["results"]])
                if not body.get("next"):
                    break
                page += 1
            return pages

        unpinned_pages = collect_pages()
        pinned_pages = collect_pages(f"&agent_definition_id={agent_p.id}")

        assert unpinned_pages == [
            [str(agent_a.id), str(agent_b.id)],
            [str(agent_c.id), str(agent_p.id)],
        ]
        assert pinned_pages == [
            [str(agent_p.id), str(agent_a.id)],
            [str(agent_b.id), str(agent_c.id)],
        ]

        unpinned_ids = [aid for page in unpinned_pages for aid in page]
        pinned_ids = [aid for page in pinned_pages for aid in page]
        assert pinned_ids[0] == str(agent_p.id)
        assert len(pinned_ids) == len(set(pinned_ids)) == 4
        assert set(pinned_ids) == set(unpinned_ids)

    def test_an_older_agent_used_just_now_lists_first(self, auth_client, organization):
        from datetime import timedelta

        from django.utils import timezone

        base_time = timezone.now() - timedelta(hours=4)
        agents = []
        for idx, name in enumerate(["Oldest", "Middle", "Newest"]):
            agent = AgentDefinition.objects.create(
                organization=organization,
                agent_name=name,
                agent_type=AgentDefinition.AgentTypeChoices.TEXT,
                provider="openai",
                inbound=False,
                deleted=False,
            )
            stamp = base_time + timedelta(minutes=idx * 10)
            AgentDefinition.objects.filter(pk=agent.pk).update(
                created_at=stamp, updated_at=stamp
            )
            agents.append(agent)
        oldest, middle, newest = agents

        # A new version of the oldest agent is use of it.
        oldest.create_version(
            description="again", commit_message="again", status="draft"
        )

        response = auth_client.get("/simulate/agent-definitions/")
        assert response.status_code == status.HTTP_200_OK
        assert [row["id"] for row in response.json()["results"]] == [
            str(oldest.id),
            str(newest.id),
            str(middle.id),
        ]

    def test_equal_update_times_page_without_repeats_or_gaps(
        self, auth_client, organization
    ):
        from datetime import timedelta

        from django.utils import timezone

        stamp = timezone.now() - timedelta(hours=1)
        ordered = []
        # Five agents share one updated time; two share a created time as
        # well, so only the id can break their tie. Created times run against
        # creation order so the old order (created, id) cannot pass this.
        for idx in range(5):
            agent = AgentDefinition.objects.create(
                organization=organization,
                agent_name=f"Tied {idx}",
                agent_type=AgentDefinition.AgentTypeChoices.TEXT,
                provider="openai",
                inbound=False,
                deleted=False,
            )
            AgentDefinition.objects.filter(pk=agent.pk).update(
                created_at=stamp - timedelta(minutes=(idx // 2) * 5),
                updated_at=stamp,
            )
            ordered.append(agent.pk)
        # One more, updated earlier but created later: the old order puts it
        # first, the new one last.
        late = AgentDefinition.objects.create(
            organization=organization,
            agent_name="Created late, updated early",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            provider="openai",
            inbound=False,
            deleted=False,
        )
        AgentDefinition.objects.filter(pk=late.pk).update(
            created_at=stamp + timedelta(minutes=30),
            updated_at=stamp - timedelta(minutes=30),
        )
        expected = [
            str(pk)
            for pk in AgentDefinition.objects.filter(organization=organization)
            .order_by("-updated_at", "-created_at", "-id")
            .values_list("pk", flat=True)
        ]
        assert expected[-1] == str(late.pk)

        for extra in ("", f"&agent_definition_id={ordered[0]}"):
            seen = []
            page = 1
            while True:
                response = auth_client.get(
                    f"/simulate/agent-definitions/?page={page}&limit=2{extra}"
                )
                assert response.status_code == status.HTTP_200_OK
                body = response.json()
                seen.extend(row["id"] for row in body["results"])
                if not body.get("next"):
                    break
                page += 1
            assert len(seen) == len(set(seen)) == 6
            if not extra:
                assert seen == expected
            else:
                assert seen[0] == str(ordered[0])
                assert seen[1:] == [e for e in expected if e != str(ordered[0])]

    def test_pagination(self, auth_client, agent_definition, agent_definition_text):
        response = auth_client.get("/simulate/agent-definitions/?page=1&limit=1")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["results"]) == 1
        assert data["count"] == 2

    def test_response_fields(self, auth_client, agent_definition, agent_version):
        response = auth_client.get("/simulate/agent-definitions/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["results"][0]
        # Verify key list-specific fields exist
        assert "latest_version" in result
        assert "latest_version_id" in result

    def test_unauthenticated(self, api_client):
        response = api_client.get("/simulate/agent-definitions/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ============================================================================
# TestCreateAgentDefinition
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestCreateAgentDefinition:
    """Tests for POST /simulate/agent-definitions/create/"""

    def test_create_voice_agent_success(self, auth_client):
        payload = {
            "agent_name": "New Voice Bot",
            "agent_type": "voice",
            "provider": "vapi",
            "contact_number": "+12345678901",
            "inbound": True,
            "commit_message": "Initial version",
            "languages": ["en"],
            "description": "A new voice bot",
        }
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            payload,
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["message"] == "Agent definition created successfully"
        assert "agent" in data
        assert "id" in data["agent"]

    def test_create_provider_target_without_secret_or_phone(self, auth_client):
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            {
                "agent_name": "Scenario-only Vapi Target",
                "agent_type": "voice",
                "provider": "vapi",
                "assistant_id": "assistant_123",
                "inbound": True,
                "commit_message": "Created by Agent Learning Kit",
                "languages": ["en"],
                "description": "Healthcare scheduling assistant",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        agent = response.json()["agent"]
        assert agent["provider"] == "vapi"
        assert agent["assistant_id"] == "assistant_123"
        assert not agent["api_key"]

    def test_create_voice_agent_response_masks_api_key(self, auth_client):
        raw_api_key = "sk-agent-definition-raw-secret-123456"
        payload = {
            "agent_name": "Masked Voice Bot",
            "agent_type": "voice",
            "provider": "vapi",
            "contact_number": "+12345678901",
            "inbound": True,
            "commit_message": "Initial version",
            "languages": ["en"],
            "description": "A voice bot with provider credentials",
            "api_key": raw_api_key,
            "assistant_id": "asst_masked",
            "authentication_method": "api_key",
        }

        with patch(GET, return_value=provider_answer(200, VAPI)):
            response = auth_client.post(
                "/simulate/agent-definitions/create/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        serialized = response.json()
        assert raw_api_key not in str(serialized)
        assert serialized["agent"]["api_key"] != raw_api_key
        assert serialized["agent"]["api_key"].startswith("sk-a")

        detail = auth_client.get(
            f"/simulate/agent-definitions/{serialized['agent']['id']}/"
        )
        assert detail.status_code == status.HTTP_200_OK
        assert raw_api_key not in str(detail.json())

    def _connect_vapi(self, auth_client, name, assistant_id="asst-1"):
        return auth_client.post(
            "/simulate/agent-definitions/create/",
            {
                "agent_type": "voice",
                "agent_name": name,
                "provider": "vapi",
                "languages": ["en"],
                "commit_message": "Connected from Agents",
                "inbound": True,
                "target_speaks_first": False,
                "authentication_method": "api_key",
                "api_key": "sk-vapi-key-123456",
                "assistant_id": assistant_id,
                "livekit_max_concurrency": 5,
            },
            format="json",
        )

    def test_a_connected_vapi_agent_has_its_profile_at_once(self, auth_client):
        with patch(GET, return_value=provider_answer(200, VAPI)):
            response = self._connect_vapi(auth_client, "Harbor connect")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        version = AgentVersion.objects.get(
            agent_definition_id=response.json()["agent"]["id"]
        )
        assert (
            AgentVersionSetup.objects.get(agent_version=version).origin
            == AgentVersionSetup.Origin.READING
        )
        assert (
            AgentVersionSetup.objects.get(agent_version=version).sdk_version
            == CONNECT_SDK_VERSION
        )
        with patch(GET, side_effect=requests.ConnectionError("down")):
            profile = profile_for_version(version)
        assert profile["name"] == "Harbor Hotels"
        assert profile["source_target_id"] == "asst-1"

        with patch(GET, return_value=provider_answer(200, VAPI)):
            synced = sync_version(version.agent_definition)
        assert synced.id == version.id
        assert version.agent_definition.version_count == 1

    @pytest.mark.django_db(transaction=True)
    def test_the_provider_is_read_outside_the_create_transaction(self, auth_client):
        in_transaction = []

        def answer(*args, **kwargs):
            in_transaction.append(connection.in_atomic_block)
            return provider_answer(200, VAPI)

        with patch(GET, side_effect=answer):
            response = self._connect_vapi(auth_client, "Harbor outside")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert in_transaction == [False]
        assert AgentDefinition.objects.filter(agent_name="Harbor outside").count() == 1

    def test_a_document_that_cant_be_stored_leaves_the_agent_standing(
        self, auth_client
    ):
        with (
            patch(GET, return_value=provider_answer(200, VAPI)),
            patch.object(
                agent_definition_views,
                "store_provider_document",
                side_effect=DatabaseError("setup table locked"),
            ),
            patch.object(agent_definition_views, "logger") as logger,
        ):
            response = self._connect_vapi(auth_client, "Harbor unstored")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        agent = AgentDefinition.objects.get(agent_name="Harbor unstored")
        assert AgentVersion.objects.filter(agent_definition=agent).count() == 1
        assert not AgentVersionSetup.objects.filter(
            agent_version__agent_definition=agent
        ).exists()
        assert logger.exception.call_args.args == ("connect_document_not_stored",)

    def test_an_assistant_vapi_does_not_know_is_refused(self, auth_client):
        with patch(GET, return_value=provider_answer(404)):
            response = self._connect_vapi(
                auth_client,
                "Unknown assistant",
                assistant_id="00000000-0000-0000-0000-000000000000",
            )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        body = response.json()
        assert body["code"] == "provider_agent_not_found"
        assert body["error"] == (
            "Vapi has no assistant with this ID; check the ID and try again"
        )
        assert not AgentDefinition.objects.filter(
            agent_name="Unknown assistant"
        ).exists()

    def test_an_unreachable_provider_is_named_and_nothing_is_made(self, auth_client):
        with patch(GET, side_effect=requests.ConnectionError("down")):
            response = self._connect_vapi(auth_client, "Vapi down")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        body = response.json()
        assert body["code"] == "provider_unreachable"
        assert body["error"] == "The provider could not be reached; try again"
        assert not AgentDefinition.objects.filter(agent_name="Vapi down").exists()

    def test_create_text_agent_success(self, auth_client):
        payload = {
            "agent_name": "New Text Bot",
            "agent_type": "text",
            "commit_message": "Initial text agent",
            "inbound": True,
            "languages": ["en"],
            "description": "A text bot",
        }
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            payload,
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

    def test_create_text_agent_does_not_seed_empty_provider_credentials(
        self, auth_client
    ):
        payload = {
            "agent_name": "New Text Bot Without Credentials",
            "agent_type": "text",
            "commit_message": "Initial text agent",
            "inbound": True,
            "languages": ["en"],
            "description": "A text bot",
        }
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        agent_id = response.json()["agent"]["id"]
        assert not ProviderCredentials.objects.filter(
            agent_definition_id=agent_id
        ).exists()
        assert not ProviderCredentials.objects.filter(
            agent_version__agent_definition_id=agent_id
        ).exists()

    def test_missing_required_fields(self, auth_client):
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "error" in data
        assert "details" in data

    def test_create_rejects_unknown_fields(self, auth_client):
        payload = {
            "agent_name": "New Text Bot",
            "agent_type": "text",
            "commit_message": "Initial text agent",
            "inbound": True,
            "legacy_extra": "should-not-be-accepted",
        }
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_invalid_agent_type(self, auth_client):
        payload = {
            "agent_name": "Bad Bot",
            "agent_type": "invalid",
            "commit_message": "Test",
        }
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            payload,
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_voice_without_provider(self, auth_client):
        payload = {
            "agent_name": "Voice Bot",
            "agent_type": "voice",
            "contact_number": "+12345678901",
            "commit_message": "Test",
            "inbound": True,
        }
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            payload,
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_voice_without_contact_number(self, auth_client):
        payload = {
            "agent_name": "Voice Bot",
            "agent_type": "voice",
            "provider": "vapi",
            "commit_message": "Test",
            "inbound": True,
        }
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            payload,
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_voice_agent_without_languages(self, auth_client):
        """Regression: omitting languages should not cause a validation error."""
        payload = {
            "agent_name": "No Lang Bot",
            "agent_type": "voice",
            "provider": "vapi",
            "contact_number": "+12345678901",
            "inbound": True,
            "commit_message": "Initial version",
            "description": "Agent without languages field",
        }
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            payload,
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

    def test_creates_first_version(self, auth_client):
        payload = {
            "agent_name": "Versioned Bot",
            "agent_type": "text",
            "commit_message": "Initial",
            "inbound": True,
            "languages": ["en"],
            "description": "Test",
        }
        response = auth_client.post(
            "/simulate/agent-definitions/create/",
            payload,
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        agent_id = response.json()["agent"]["id"]
        agent = AgentDefinition.objects.get(id=agent_id)
        assert agent.version_count == 1

    def test_unauthenticated(self, api_client):
        response = api_client.post(
            "/simulate/agent-definitions/create/",
            {"agent_name": "Test"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


CREATE_URL = "/simulate/agent-definitions/create/"
NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
Trigger = HarnessAgentVersionRuntime.Trigger
SourceKind = HarnessAgentVersionRuntime.SourceKind
Status = HarnessAgentVersionRuntime.PreflightStatus


def _connect_vapi(auth_client, name, **overrides):
    return auth_client.post(
        CREATE_URL,
        {
            "agent_type": "voice",
            "agent_name": name,
            "provider": "vapi",
            "languages": ["en"],
            "commit_message": "Connected from Agents",
            "inbound": True,
            "target_speaks_first": False,
            "authentication_method": "api_key",
            "api_key": "sk-vapi-key-123456",
            "assistant_id": "asst-1",
            "livekit_max_concurrency": 5,
            **overrides,
        },
        format="json",
    )


def _connect_livekit(auth_client, name, **overrides):
    return auth_client.post(
        CREATE_URL,
        {
            "agent_type": "voice",
            "agent_name": name,
            "provider": "livekit_bridge",
            "languages": ["en"],
            "commit_message": "Connected from Agents",
            "inbound": True,
            "target_speaks_first": True,
            "description": "Greet callers.",
            "livekit_agent_name": "front-desk",
            "livekit_url": "wss://lk.example.com",
            "livekit_api_key": "lk-key-123456",
            "livekit_api_secret": "lk-secret-123456",
            "livekit_config_json": {},
            "livekit_max_concurrency": 5,
            **overrides,
        },
        format="json",
    )


def _connect_phone(auth_client, name, **overrides):
    return auth_client.post(
        CREATE_URL,
        {
            "agent_type": "voice",
            "agent_name": name,
            "provider": "others",
            "languages": ["en"],
            "commit_message": "Connected from Agents",
            "inbound": True,
            "target_speaks_first": False,
            "description": "Answer the clinic line.",
            "contact_number": "+14155550100",
            **overrides,
        },
        format="json",
    )


def _created_version(response):
    assert response.status_code == status.HTTP_201_CREATED, response.content
    return AgentVersion.objects.get(agent_definition_id=response.json()["agent"]["id"])


def _runtime_of(version):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)


def _check_of(auth_client, version):
    body = auth_client.get(
        f"/simulate/agent-definitions/{version.agent_definition_id}/build-preflight/"
    ).json()
    return body["ok"], body["checks"][0]["message"]


def _pass_check(version):
    with patch(NUDGE):
        _preflight(version)
    version.refresh_from_db()


@pytest.mark.integration
@pytest.mark.api
class TestConnectMakesACheckedVersion:
    """A Vapi, Retell, LiveKit or phone agent connected on the Agents page gets its
    first version the way a code agent does: checked, then production."""

    def test_a_vapi_agent_gets_a_provider_version_with_its_document(self, auth_client):
        with patch(GET, return_value=provider_answer(200, VAPI)):
            version = _created_version(_connect_vapi(auth_client, "Harbor checked"))

        runtime = _runtime_of(version)
        stored = stored_agent(version.id, with_raw_setup=True)
        assert runtime.trigger == Trigger.CONNECT
        assert runtime.source_kind == SourceKind.PROVIDER
        assert runtime.source == {
            "provider": "vapi",
            "assistant_id": "asst-1",
            "profile_digest": profile_digest(stored["extension"]["profile"]),
        }
        assert runtime.agent_payload["connector"] == "vapi"
        assert runtime.agent_payload["mode"] == "connect_only"
        assert runtime.agent_payload["config"] == {
            "assistant_id": "asst-1",
            "inbound": True,
            "target_speaks_first": False,
        }
        assert runtime.agent_payload["definition_owner"] == "connected"
        assert set(runtime.credential_fingerprints) == {"VAPI_API_KEY"}
        assert runtime.preflight_status == Status.PENDING
        assert version.status == AgentVersion.StatusChoices.DRAFT
        assert version.description == "Book rooms politely."
        assert version.commit_message == "Connected from Agents"
        row = ProviderCredentials.objects.get(agent_version=version)
        assert (row.provider_type, row.assistant_id, row.max_concurrency) == (
            "vapi",
            "asst-1",
            5,
        )
        assert row.get_api_key() == "sk-vapi-key-123456"
        setup = AgentVersionSetup.objects.get(agent_version=version)
        assert setup.sdk_version == CONNECT_SDK_VERSION
        assert not found_check_required(version.agent_definition)

    def test_a_vapi_agent_builds_once_its_check_passes(self, auth_client):
        with patch(GET, return_value=provider_answer(200, VAPI)):
            version = _created_version(
                _connect_vapi(auth_client, "Harbor build", reserve_project=True)
            )

        assert _check_of(auth_client, version) == (
            False,
            "v1 is still checking. Wait for the check to pass before building.",
        )

        _pass_check(version)

        assert _runtime_of(version).preflight_status == Status.PASSED
        assert version.status == AgentVersion.StatusChoices.ACTIVE
        assert _check_of(auth_client, version) == (True, "v1 is ready")

    def test_a_vapi_agent_whose_document_cant_be_read_still_gets_a_version(
        self, auth_client
    ):
        with patch.object(
            agent_definition_views, "connect_document", return_value=None
        ):
            version = _created_version(
                _connect_vapi(auth_client, "Harbor unread", reserve_project=True)
            )

        runtime = _runtime_of(version)
        assert runtime.source == {"provider": "vapi", "assistant_id": "asst-1"}
        assert not AgentVersionSetup.objects.filter(agent_version=version).exists()
        _pass_check(version)
        assert _check_of(auth_client, version) == (True, "v1 is ready")

    def test_a_vapi_agent_syncs_from_its_connect_version(self, auth_client):
        with patch(GET, return_value=provider_answer(200, VAPI)):
            version = _created_version(_connect_vapi(auth_client, "Harbor synced"))
            synced = sync_version(version.agent_definition)

        assert synced.id == version.id
        assert version.agent_definition.version_count == 1

    def test_a_retell_chat_agent_keeps_a_retell_key_row(self, auth_client):
        with patch.object(
            agent_definition_views, "connect_document", return_value=None
        ):
            version = _created_version(
                _connect_vapi(
                    auth_client,
                    "Retell chat",
                    agent_type="text",
                    provider="retell_chat",
                )
            )

        runtime = _runtime_of(version)
        assert runtime.source == {"provider": "retell_chat", "assistant_id": "asst-1"}
        assert runtime.agent_payload["config"] == {"agent_id": "asst-1"}
        assert "call_direction" not in runtime.agent_payload
        assert set(runtime.credential_fingerprints) == {"RETELL_API_KEY"}
        row = ProviderCredentials.objects.get(agent_version=version)
        assert (row.provider_type, row.assistant_id) == ("retell", "asst-1")

    def test_a_retell_text_agent_connects_as_retell_chat(self, auth_client):
        with patch.object(
            agent_definition_views, "connect_document", return_value=None
        ):
            version = _created_version(
                _connect_vapi(
                    auth_client, "Retell text", agent_type="text", provider="retell"
                )
            )

        runtime = _runtime_of(version)
        assert runtime.agent_payload["connector"] == "retell_chat"
        assert runtime.source == {"provider": "retell_chat", "assistant_id": "asst-1"}

    def test_a_livekit_agent_gets_a_livekit_version(self, auth_client):
        version = _created_version(
            _connect_livekit(auth_client, "Front desk", reserve_project=True)
        )

        runtime = _runtime_of(version)
        assert runtime.trigger == Trigger.CONNECT
        assert runtime.source_kind == SourceKind.LIVEKIT
        assert runtime.source == {"agent_name": "front-desk"}
        assert runtime.agent_payload["connector"] == "livekit"
        assert runtime.agent_payload["config"] == {
            "agent_name": "front-desk",
            "livekit_url": "wss://lk.example.com",
            "inbound": True,
            "target_speaks_first": True,
            "target_system_prompt": "Greet callers.",
        }
        assert set(runtime.credential_fingerprints) == {
            "LIVEKIT_URL",
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
        }
        row = ProviderCredentials.objects.get(agent_version=version)
        assert (row.provider_type, row.agent_name, row.server_url) == (
            "livekit",
            "front-desk",
            "wss://lk.example.com",
        )
        assert row.get_api_secret() == "lk-secret-123456"
        assert row.max_concurrency == 5
        setup = AgentVersionSetup.objects.get(agent_version=version)
        assert (setup.sdk_version, setup.origin) == (
            PLATFORM_SDK_VERSION,
            AgentVersionSetup.Origin.READING,
        )
        assert version.configuration_snapshot["livekit_agent_name"] == "front-desk"
        detail = auth_client.get(
            f"/simulate/agent-definitions/{version.agent_definition_id}/"
        ).json()
        assert detail["source"] == "livekit"
        assert detail["found_check"]["required"] is False

        assert _check_of(auth_client, version) == (
            False,
            "v1 is still checking. Wait for the check to pass before building.",
        )
        _pass_check(version)
        assert version.status == AgentVersion.StatusChoices.ACTIVE
        assert _check_of(auth_client, version) == (True, "v1 is ready")

    def test_a_livekit_agent_takes_its_prompt_as_system_prompt(self, auth_client):
        version = _created_version(
            _connect_livekit(
                auth_client,
                "Returns line",
                description="",
                system_prompt="You handle returns for the store.",
            )
        )

        runtime = _runtime_of(version)
        assert (
            runtime.agent_payload["config"]["target_system_prompt"]
            == "You handle returns for the store."
        )
        assert version.agent_definition.description == (
            "You handle returns for the store."
        )

    def test_a_system_prompt_wins_over_a_description(self, auth_client):
        version = _created_version(
            _connect_livekit(
                auth_client,
                "Both fields",
                description="Old words.",
                system_prompt="New words.",
            )
        )

        config = _runtime_of(version).agent_payload["config"]
        assert config["target_system_prompt"] == "New words."
        assert version.description == "New words."
        assert version.agent_definition.description == "New words."

    def test_a_vapi_agent_keeps_its_description_and_ignores_a_system_prompt(
        self, auth_client
    ):
        with patch.object(
            agent_definition_views, "connect_document", return_value=None
        ):
            version = _created_version(
                _connect_vapi(
                    auth_client,
                    "Harbor described",
                    description="Book rooms.",
                    system_prompt="Not this.",
                )
            )
            again = _connect_vapi(
                auth_client,
                "Harbor described",
                description="Book rooms.",
                system_prompt="Nor this.",
            )

        agent = version.agent_definition
        agent.refresh_from_db()
        assert agent.description == "Book rooms."
        assert version.description == "Book rooms."
        assert again.status_code == status.HTTP_200_OK, again.content
        assert again.json()["message"] == "This agent is already connected"
        assert agent.latest_version.id == version.id

    def test_a_text_agent_keeps_its_description_and_ignores_a_system_prompt(
        self, auth_client
    ):
        version = _created_version(
            auth_client.post(
                CREATE_URL,
                {
                    "agent_name": "Text described",
                    "agent_type": "text",
                    "commit_message": "Initial version",
                    "inbound": True,
                    "languages": ["en"],
                    "description": "A text bot",
                    "system_prompt": "Not this.",
                },
                format="json",
            )
        )

        assert version.description == "A text bot"
        assert version.agent_definition.description == "A text bot"

    def test_a_phone_agent_takes_its_prompt_as_system_prompt(self, auth_client):
        version = _created_version(
            _connect_phone(
                auth_client,
                "Clinic prompt",
                description="",
                system_prompt="Book clinic visits.",
            )
        )

        config = _runtime_of(version).agent_payload["config"]
        assert config["target_system_prompt"] == "Book clinic visits."
        assert version.agent_definition.description == "Book clinic visits."

    @pytest.mark.parametrize("dispatch_name", [None, "", "   "])
    def test_livekit_connect_requires_a_dispatch_name(self, auth_client, dispatch_name):
        name = "Display name is not the dispatch name"
        response = _connect_livekit(auth_client, name, livekit_agent_name=dispatch_name)

        assert response.status_code == 400, response.content
        assert "livekit_agent_name" in response.json()["details"]
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()

    @pytest.mark.parametrize("connect", [_connect_livekit, _connect_phone])
    @pytest.mark.parametrize(
        "fields,field",
        [
            ({"description": "", "system_prompt": ""}, "system_prompt"),
            ({"description": "   ", "system_prompt": "   "}, "system_prompt"),
            ({"description": "", "system_prompt": "x" * 65_537}, "system_prompt"),
            ({"description": "x" * 65_537, "system_prompt": ""}, "description"),
            # The Agents page sends its prompt as description and no system_prompt.
            ({"description": "   "}, "description"),
        ],
        ids=[
            "blank",
            "spaces",
            "prompt-too-long",
            "description-too-long",
            "page-spaces",
        ],
    )
    def test_a_livekit_or_phone_connect_needs_a_prompt_within_the_limit(
        self, auth_client, connect, fields, field
    ):
        # The refusal names the field the prompt came from.
        name = f"Refused {uuid.uuid4().hex[:8]}"

        response = connect(auth_client, name, **fields)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        details = response.json()["details"]
        assert field in details, details
        other = "description" if field == "system_prompt" else "system_prompt"
        assert other not in details, details
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()

    @pytest.mark.parametrize("name_source", ["source", "snapshot", "credentials"])
    def test_read_and_build_recover_the_same_pinned_dispatch_name(
        self, auth_client, name_source
    ):
        from simulate.services.agent_reading_sandbox import reading_job_document
        from simulate.services.harness_agent_versions import apply_agent_version

        version = _created_version(_connect_livekit(auth_client, "Display name"))
        runtime = _runtime_of(version)
        config = runtime.agent_payload["config"]
        del config["agent_name"]
        del config["target_system_prompt"]
        runtime.source = {"agent_name": "source"} if name_source == "source" else {}
        snapshot = version.configuration_snapshot
        snapshot["livekit_agent_name"] = "" if name_source == "credentials" else "snap"
        runtime.agent_version = version
        expected = {"source": "source", "snapshot": "snap", "credentials": "front-desk"}
        with patch("simulate.services.harness_evals.briefing_evals", return_value=[]):
            read = reading_job_document(version.agent_definition, runtime)["agent"]
        build = {}
        apply_agent_version(build, runtime)
        assert read["config"] == build["agent"]["config"]
        assert read["config"]["agent_name"] == expected[name_source]
        assert read["config"]["target_system_prompt"] == version.description
        assert "agent_name" not in config

    def test_a_connected_version_with_no_prompt_is_neither_built_nor_read(
        self, auth_client
    ):
        from simulate.services.agent_reading_sandbox import read_version_contract
        from simulate.services.agent_versions import build_preflight

        version = _created_version(_connect_livekit(auth_client, "Display name"))
        runtime = _runtime_of(version)
        del runtime.agent_payload["config"]["target_system_prompt"]
        runtime.save(update_fields=["agent_payload"])
        version.description = ""
        version.save(update_fields=["description"])
        preflight = build_preflight(version.agent_definition, version)
        assert not preflight["ok"]
        assert any(c["name"] == "agent_prompt_missing" for c in preflight["checks"])
        with (
            patch("simulate.services.agent_reading_sandbox.require_harness_authoring"),
            patch("simulate.services.agent_reading_sandbox.run_reading") as run,
        ):
            outcome = read_version_contract(version.id)
        assert (outcome.status, outcome.code) == ("failed", "agent_prompt_missing")
        run.assert_not_called()

    def test_reconnecting_an_agent_with_no_prompt_adds_the_prompt_as_a_new_version(
        self, auth_client
    ):
        version = _created_version(
            _connect_livekit(auth_client, "Front desk old", reserve_project=True)
        )
        _pass_check(version)
        assert version.status == AgentVersion.StatusChoices.ACTIVE
        agent = version.agent_definition
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(description="")
        AgentVersion.no_workspace_objects.filter(id=version.id).update(description="")
        runtime = _runtime_of(version)
        payload = dict(runtime.agent_payload)
        payload["config"] = {
            name: value
            for name, value in payload["config"].items()
            if name != "target_system_prompt"
        }
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            agent_payload=payload
        )

        again = _connect_livekit(
            auth_client,
            "Front desk old",
            description="",
            system_prompt="Greet callers by name.",
        )

        assert again.status_code == status.HTTP_200_OK, again.content
        assert again.json()["exists"] is True
        assert again.json()["message"] == (
            "This agent is already connected; its system prompt was saved as v2."
            " Set it as production once its check passes to build with it"
        )
        agent.refresh_from_db()
        assert agent.description == ""
        assert agent.active_version.id == version.id
        assert agent.active_version.description == ""
        latest = agent.latest_version
        assert latest.id != version.id
        assert latest.status != AgentVersion.StatusChoices.ACTIVE
        assert latest.description == "Greet callers by name."
        assert latest.configuration_snapshot["description"] == "Greet callers by name."
        assert (
            _runtime_of(latest).agent_payload["config"]["target_system_prompt"]
            == "Greet callers by name."
        )
        assert (
            AgentDefinition.no_workspace_objects.filter(
                agent_name="Front desk old"
            ).count()
            == 1
        )

        other = _connect_livekit(
            auth_client,
            "Front desk old",
            description="",
            system_prompt="Different words.",
        )

        assert other.status_code == status.HTTP_200_OK, other.content
        assert other.json()["message"] == (
            "This agent is already connected; its system prompt was left unchanged"
        )
        assert agent.versions.count() == 2

        _pass_check(latest)
        set_production(latest)
        agent.refresh_from_db()
        assert agent.active_version.id == latest.id
        assert _check_of(auth_client, latest) == (True, "v2 is ready")

    def test_reconnecting_an_agent_with_description_but_no_target_prompt_adds_v2(
        self, auth_client
    ):
        version = _created_version(_connect_livekit(auth_client, "Front desk notes"))
        _pass_check(version)
        agent = version.agent_definition
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(
            description="Operator notes, not a prompt"
        )
        runtime = _runtime_of(version)
        payload = dict(runtime.agent_payload)
        payload["config"] = {
            name: value
            for name, value in payload["config"].items()
            if name != "target_system_prompt"
        }
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            agent_payload=payload
        )

        again = _connect_livekit(
            auth_client,
            "Front desk notes",
            system_prompt="Greet callers by name.",
        )

        assert again.status_code == status.HTTP_200_OK, again.content
        assert again.json()["message"] == (
            "This agent is already connected; its system prompt was saved as v2."
            " Set it as production once its check passes to build with it"
        )
        agent.refresh_from_db()
        latest = agent.latest_version
        assert latest.id != version.id
        assert (
            _runtime_of(latest).agent_payload["config"]["target_system_prompt"]
            == "Greet callers by name."
        )

    def test_reconnecting_an_agent_with_a_prompt_keeps_it_and_says_so(
        self, auth_client
    ):
        version = _created_version(_connect_livekit(auth_client, "Front desk kept"))

        same = _connect_livekit(auth_client, "Front desk kept")
        other = _connect_livekit(
            auth_client, "Front desk kept", system_prompt="Different words."
        )

        assert same.status_code == status.HTTP_200_OK, same.content
        assert same.json()["message"] == "This agent is already connected"
        assert other.status_code == status.HTTP_200_OK, other.content
        assert other.json()["message"] == (
            "This agent is already connected; its system prompt was left unchanged"
        )
        agent = version.agent_definition
        agent.refresh_from_db()
        assert agent.description == "Greet callers."
        assert agent.latest_version.id == version.id

    def test_reconnecting_a_code_sourced_livekit_agent_leaves_its_prompt_unchanged(
        self, auth_client
    ):
        version = _created_version(_connect_livekit(auth_client, "Front desk code"))
        agent = version.agent_definition
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(description="")
        AgentVersion.no_workspace_objects.filter(id=version.id).update(description="")
        runtime = _runtime_of(version)
        payload = dict(runtime.agent_payload)
        payload["config"] = {
            name: value
            for name, value in payload["config"].items()
            if name != "target_system_prompt"
        }
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            source_kind=SourceKind.GITHUB,
            source={"repository": "acme/agent", "ref": "main"},
            agent_payload=payload,
        )

        again = _connect_livekit(
            auth_client,
            "Front desk code",
            description="",
            system_prompt="Greet callers by name.",
        )

        assert again.status_code == status.HTTP_200_OK, again.content
        assert again.json()["exists"] is True
        assert again.json()["agent"]["id"] == str(agent.id)
        assert again.json()["message"] == (
            "This agent is already connected; its system prompt was left unchanged"
        )
        assert agent.versions.count() == 1

    def test_connect_prompt_trims_whitespace_before_falling_back_to_description(self):
        from simulate.serializers.requests.agent_definition import connect_prompt

        attrs = {
            "agent_type": "voice",
            "provider": "livekit_bridge",
            "system_prompt": "   ",
            "description": "  Greet callers.  ",
        }
        assert connect_prompt(attrs) == "Greet callers."

    def test_a_phone_agent_gets_a_phone_version(self, auth_client):
        version = _created_version(
            _connect_phone(auth_client, "Clinic line", reserve_project=True)
        )

        runtime = _runtime_of(version)
        assert runtime.trigger == Trigger.CONNECT
        assert runtime.source_kind == SourceKind.PHONE
        assert runtime.source == {
            "phone_number": "+14155550100",
            "call_direction": "inbound",
        }
        assert runtime.agent_payload["config"] == {
            "phone_number": "+14155550100",
            "inbound": True,
            "target_speaks_first": False,
            "target_system_prompt": "Answer the clinic line.",
        }
        assert runtime.credential_fingerprints == {}
        assert not ProviderCredentials.objects.filter(agent_version=version).exists()
        assert AgentVersionSetup.objects.filter(agent_version=version).exists()
        detail = auth_client.get(
            f"/simulate/agent-definitions/{version.agent_definition_id}/"
        ).json()
        assert detail["source"] == "phone"

        assert _check_of(auth_client, version) == (
            False,
            "v1 is still checking. Wait for the check to pass before building.",
        )
        _pass_check(version)
        assert _check_of(auth_client, version) == (True, "v1 is ready")

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "agent_type": "voice",
                "provider": "vapi",
                "contact_number": "+12345678901",
            },
            {
                "agent_type": "voice",
                "provider": "vapi",
                "assistant_id": "asst-1",
            },
            {"agent_type": "text"},
        ],
        ids=["vapi-number", "vapi-without-key", "text"],
    )
    def test_an_agent_with_nothing_to_connect_keeps_its_first_version(
        self, auth_client, payload
    ):
        version = _created_version(
            auth_client.post(
                CREATE_URL,
                {
                    "agent_name": f"Plain {uuid.uuid4().hex[:8]}",
                    "commit_message": "Initial version",
                    "inbound": True,
                    "languages": ["en"],
                    **payload,
                },
                format="json",
            )
        )

        assert version.status == AgentVersion.StatusChoices.ACTIVE
        assert not HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=version
        ).exists()


# ============================================================================
# TestGetAgentDefinition
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestGetAgentDefinition:
    """Tests for GET /simulate/agent-definitions/{id}/"""

    def test_get_success(self, auth_client, agent_definition, agent_version):
        response = auth_client.get(
            f"/simulate/agent-definitions/{agent_definition.id}/"
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["id"] == str(agent_definition.id)
        assert "versions" in data
        assert "active_version" in data
        assert "version_count" in data
        assert data["version_count"] == 1

    def test_not_found(self, auth_client):
        fake_id = uuid.uuid4()
        response = auth_client.get(f"/simulate/agent-definitions/{fake_id}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_deleted_not_visible(self, auth_client, agent_definition):
        agent_definition.deleted = True
        agent_definition.save()
        response = auth_client.get(
            f"/simulate/agent-definitions/{agent_definition.id}/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_unauthenticated(self, api_client, agent_definition):
        response = api_client.get(f"/simulate/agent-definitions/{agent_definition.id}/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ============================================================================
# TestEditAgentDefinition
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestEditAgentDefinition:
    """Tests for PUT /simulate/agent-definitions/{id}/edit/"""

    def test_edit_writes_only_the_fields_it_was_sent(
        self, auth_client, agent_definition
    ):
        stale = AgentDefinition.objects.get(pk=agent_definition.pk)
        AgentDefinition.objects.filter(pk=agent_definition.pk).update(
            model="written-meanwhile"
        )
        seen, recording = _statements()
        with (
            recording,
            patch.object(AgentDefinition.objects, "get", return_value=stale),
        ):
            response = auth_client.put(
                f"/simulate/agent-definitions/{agent_definition.id}/edit/",
                {"description": "Edited"},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert agent_update_columns(seen) == [{"description", "updated_at"}]
        stored = _stored_agent(agent_definition)
        assert stored.description == "Edited"
        assert stored.model == "written-meanwhile"

    def test_edit_success(self, auth_client, agent_definition):
        response = auth_client.put(
            f"/simulate/agent-definitions/{agent_definition.id}/edit/",
            {"agent_name": "Updated Agent Name"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["message"] == "Agent definition updated successfully"
        assert data["agent"]["agent_name"] == "Updated Agent Name"

    def test_edit_masked_api_key_preserves_existing_secret(self, auth_client):
        raw_api_key = "sk-edit-preserve-secret-123456"
        with patch(GET, return_value=provider_answer(200, VAPI)):
            create_response = auth_client.post(
                "/simulate/agent-definitions/create/",
                {
                    "agent_name": "Edit Masked Secret Bot",
                    "agent_type": "voice",
                    "provider": "vapi",
                    "contact_number": "+12345678901",
                    "inbound": True,
                    "commit_message": "Initial version",
                    "languages": ["en"],
                    "description": "A voice bot with credentials",
                    "api_key": raw_api_key,
                    "assistant_id": "asst_edit_masked",
                    "authentication_method": "api_key",
                },
                format="json",
            )
        assert create_response.status_code == status.HTTP_201_CREATED
        agent_id = create_response.json()["agent"]["id"]
        masked_api_key = create_response.json()["agent"]["api_key"]

        response = auth_client.put(
            f"/simulate/agent-definitions/{agent_id}/edit/",
            {
                "description": "Updated without rotating credentials",
                "api_key": masked_api_key,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        agent = AgentDefinition.objects.get(id=agent_id)
        assert agent.latest_version.credentials.get_api_key() == raw_api_key
        assert raw_api_key not in str(response.json())

    def test_partial_update(self, auth_client, agent_definition):
        original_description = agent_definition.description
        response = auth_client.put(
            f"/simulate/agent-definitions/{agent_definition.id}/edit/",
            {"agent_name": "Only Name Changed"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        agent_definition.refresh_from_db()
        assert agent_definition.agent_name == "Only Name Changed"
        assert agent_definition.description == original_description

    def test_invalid_data(self, auth_client, agent_definition):
        response = auth_client.put(
            f"/simulate/agent-definitions/{agent_definition.id}/edit/",
            {"agent_name": "   "},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_edit_rejects_unknown_fields(self, auth_client, agent_definition):
        response = auth_client.put(
            f"/simulate/agent-definitions/{agent_definition.id}/edit/",
            {
                "agent_name": "Updated Agent Name",
                "legacy_extra": "should-not-be-accepted",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_not_found(self, auth_client):
        fake_id = uuid.uuid4()
        response = auth_client.put(
            f"/simulate/agent-definitions/{fake_id}/edit/",
            {"agent_name": "Test"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_unauthenticated(self, api_client, agent_definition):
        response = api_client.put(
            f"/simulate/agent-definitions/{agent_definition.id}/edit/",
            {"agent_name": "Test"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ============================================================================
# TestBulkDeleteAgentDefinitions
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestBulkDeleteAgentDefinitions:
    """Tests for DELETE /simulate/agent-definitions/"""

    def test_bulk_delete_success(self, auth_client, agent_definition, agent_version):
        response = auth_client.delete(
            "/simulate/agent-definitions/",
            {"agent_ids": [str(agent_definition.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["message"] == "Agents deleted successfully"
        assert data["agents_updated"] == 1
        assert data["versions_updated"] >= 1

    def test_empty_list(self, auth_client):
        response = auth_client.delete(
            "/simulate/agent-definitions/",
            {"agent_ids": []},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_missing_agent_ids(self, auth_client):
        response = auth_client.delete(
            "/simulate/agent-definitions/",
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_bulk_delete_rejects_unknown_fields(self, auth_client, agent_definition):
        response = auth_client.delete(
            "/simulate/agent-definitions/",
            {
                "agent_ids": [str(agent_definition.id)],
                "legacy_extra": "should-not-be-accepted",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_nonexistent_ids(self, auth_client):
        response = auth_client.delete(
            "/simulate/agent-definitions/",
            {"agent_ids": [str(uuid.uuid4())]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["agents_updated"] == 0

    def test_unauthenticated(self, api_client):
        response = api_client.delete(
            "/simulate/agent-definitions/",
            {"agent_ids": [str(uuid.uuid4())]},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ============================================================================
# TestDeleteAgentDefinition
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestDeleteAgentDefinition:
    """Tests for DELETE /simulate/agent-definitions/{id}/delete/"""

    def test_delete_success(self, auth_client, agent_definition):
        response = auth_client.delete(
            f"/simulate/agent-definitions/{agent_definition.id}/delete/"
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["message"] == "Agent definition deleted successfully"

    def test_delete_soft_deletes_versions(self, auth_client, agent_definition):
        version = agent_definition.create_version(
            description="Version to cascade",
            commit_message="Initial",
            status=AgentVersion.StatusChoices.ACTIVE,
        )

        response = auth_client.delete(
            f"/simulate/agent-definitions/{agent_definition.id}/delete/"
        )

        assert response.status_code == status.HTTP_200_OK
        agent_definition.refresh_from_db()
        version.refresh_from_db()
        assert agent_definition.deleted is True
        assert agent_definition.deleted_at is not None
        assert version.deleted is True
        assert version.deleted_at is not None

    def test_not_found(self, auth_client):
        fake_id = uuid.uuid4()
        response = auth_client.delete(f"/simulate/agent-definitions/{fake_id}/delete/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_already_deleted(self, auth_client, agent_definition):
        agent_definition.deleted = True
        agent_definition.save()
        response = auth_client.delete(
            f"/simulate/agent-definitions/{agent_definition.id}/delete/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_unauthenticated(self, api_client, agent_definition):
        response = api_client.delete(
            f"/simulate/agent-definitions/{agent_definition.id}/delete/"
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ============================================================================
# TestFetchAssistantFromProvider
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestFetchAssistantFromProvider:
    """Tests for POST /simulate/api/agent-definition-operations/fetch_assistant_from_provider/"""

    URL = "/simulate/api/agent-definition-operations/fetch_assistant_from_provider/"

    def test_valid_vapi_request(self, auth_client):
        mock_assistant = {
            "name": "Support Bot",
            "model": {
                "messages": [
                    {"role": "system", "content": "You are a helpful assistant."}
                ]
            },
        }
        with (
            patch("tfc.ee_gating.check_ee_feature", return_value=None),
            patch("simulate.views.agent_definition.VapiService") as MockVapi,
        ):
            mock_instance = MagicMock()
            mock_instance.get_assistant.return_value = mock_assistant
            MockVapi.return_value = mock_instance

            response = auth_client.post(
                self.URL,
                {
                    "assistant_id": "asst_123",
                    "api_key": "key_123",
                    "provider": "vapi",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        assert data["result"]["name"] == "Support Bot"
        assert data["result"]["prompt"] == "You are a helpful assistant."

    def test_valid_bland_request(self, auth_client):
        # Bland's "assistant" is a Conversational Pathway (a node graph); the
        # synced prompt assembles the description and each node's prompt/text.
        mock_pathway = {
            "name": "Hours Pathway",
            "description": "Store hours agent",
            "nodes": [
                {"data": {"prompt": "You are the front-desk agent. Opens 9 AM."}},
                {"data": {"text": "Thank the caller and say goodbye."}},
            ],
        }
        with patch("simulate.views.agent_definition.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.json.return_value = mock_pathway
            mock_resp.raise_for_status.return_value = None
            mock_get.return_value = mock_resp

            response = auth_client.post(
                self.URL,
                {
                    "assistant_id": "2fdd4db9-5e81-4422-b11c-168f0182d4fc",
                    "api_key": "org_key",
                    "provider": "bland",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        assert data["result"]["name"] == "Hours Pathway"
        prompt = data["result"]["prompt"]
        assert "Store hours agent" in prompt
        assert "front-desk agent" in prompt
        assert "say goodbye" in prompt
        # Fetched the pathway by id with Bland's raw authorization header.
        assert mock_get.call_args[0][0].endswith(
            "/v1/pathway/2fdd4db9-5e81-4422-b11c-168f0182d4fc"
        )
        assert mock_get.call_args[1]["headers"]["authorization"] == "org_key"

    def test_valid_retell_llm_agent(self, auth_client):
        agent_obj = MagicMock()
        agent_obj.model_dump_json.return_value = json.dumps(
            {
                "agent_name": "LLM Bot",
                "response_engine": {"type": "retell-llm", "llm_id": "llm_9"},
            }
        )
        llm_obj = MagicMock()
        llm_obj.model_dump_json.return_value = json.dumps(
            {"general_prompt": "You are an LLM-engine agent."}
        )
        # The view imports Retell lazily (function scope) so the slim OSS
        # image can boot without the `voice` extra — patch the source module.
        with patch("retell.Retell") as MockRetell:
            client = MagicMock()
            client.agent.retrieve.return_value = agent_obj
            client.llm.retrieve.return_value = llm_obj
            MockRetell.return_value = client

            response = auth_client.post(
                self.URL,
                {"assistant_id": "agent_abc", "api_key": "key_1", "provider": "retell"},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["result"]["name"] == "LLM Bot"
        assert data["result"]["prompt"] == "You are an LLM-engine agent."
        client.llm.retrieve.assert_called_once_with(llm_id="llm_9")

    def test_valid_retell_conversation_flow_agent(self, auth_client):
        # Conversation-flow agents carry no llm_id; the prompt lives on the
        # flow's global_prompt, fetched via conversation_flow.retrieve.
        agent_obj = MagicMock()
        agent_obj.model_dump_json.return_value = json.dumps(
            {
                "agent_name": "Flow Bot",
                "response_engine": {
                    "type": "conversation-flow",
                    "conversation_flow_id": "flow_123",
                },
            }
        )
        flow_obj = MagicMock()
        flow_obj.model_dump_json.return_value = json.dumps(
            {"global_prompt": "You are a conversation-flow agent."}
        )
        with patch("retell.Retell") as MockRetell:
            client = MagicMock()
            client.agent.retrieve.return_value = agent_obj
            client.conversation_flow.retrieve.return_value = flow_obj
            MockRetell.return_value = client

            response = auth_client.post(
                self.URL,
                {"assistant_id": "agent_abc", "api_key": "key_1", "provider": "retell"},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["result"]["name"] == "Flow Bot"
        assert data["result"]["prompt"] == "You are a conversation-flow agent."
        client.conversation_flow.retrieve.assert_called_once_with(
            conversation_flow_id="flow_123"
        )
        client.llm.retrieve.assert_not_called()

    def test_invalid_credentials(self, auth_client):
        with (
            patch("tfc.ee_gating.check_ee_feature", return_value=None),
            patch("simulate.views.agent_definition.VapiService") as MockVapi,
        ):
            mock_instance = MagicMock()
            mock_instance.get_assistant.side_effect = Exception("Invalid API key")
            MockVapi.return_value = mock_instance

            response = auth_client.post(
                self.URL,
                {
                    "assistant_id": "bad",
                    "api_key": "bad",
                    "provider": "vapi",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def _post_vapi_with_failure(self, auth_client, failure):
        with (
            patch("tfc.ee_gating.check_ee_feature", return_value=None),
            patch("simulate.views.agent_definition.VapiService") as MockVapi,
        ):
            MockVapi.return_value.get_assistant.side_effect = failure
            return auth_client.post(
                self.URL,
                {"assistant_id": "asst_123", "api_key": "key_123", "provider": "vapi"},
                format="json",
            )

    @staticmethod
    def _vapi_error(status_code):
        return agent_definition_views.VapiApiError(
            message="Failed to get assistant",
            status_code=status_code,
            action="get assistant",
            response_body="test-provider-response-detail",
        )

    @pytest.mark.parametrize(
        "failure",
        [requests.exceptions.ReadTimeout(), requests.exceptions.ConnectTimeout()],
    )
    def test_vapi_timeout_returns_provider_timeout(self, auth_client, failure):
        response = self._post_vapi_with_failure(auth_client, failure)

        assert response.status_code == status.HTTP_504_GATEWAY_TIMEOUT
        assert (
            response.json()["message"]
            == agent_definition_views.PROVIDER_TIMEOUT_MESSAGE
        )
        # The web client shows a 504 message only with this typed code.
        assert (
            response.json()["code"] == agent_definition_views.PROVIDER_FETCH_ERROR_CODE
        )

    def test_vapi_unreachable_returns_bad_gateway(self, auth_client):
        response = self._post_vapi_with_failure(
            auth_client, requests.exceptions.ConnectionError()
        )

        assert response.status_code == status.HTTP_502_BAD_GATEWAY
        assert (
            response.json()["message"]
            == agent_definition_views.PROVIDER_UNREACHABLE_MESSAGE
        )
        assert (
            response.json()["code"] == agent_definition_views.PROVIDER_FETCH_ERROR_CODE
        )

    @pytest.mark.parametrize("provider_status", [401, 403])
    def test_vapi_rejected_key_returns_invalid_key(self, auth_client, provider_status):
        response = self._post_vapi_with_failure(
            auth_client, self._vapi_error(provider_status)
        )

        # A 400, not 401/403, so the client does not treat it as its own session.
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["message"] == agent_definition_views.PROVIDER_INVALID_KEY_MESSAGE
        assert "test-provider-response-detail" not in response.content.decode()

    def test_vapi_unknown_assistant_returns_not_found_message(self, auth_client):
        response = self._post_vapi_with_failure(auth_client, self._vapi_error(404))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            response.json()["message"]
            == agent_definition_views.PROVIDER_ASSISTANT_NOT_FOUND_MESSAGE
        )

    @pytest.mark.parametrize("provider_status", [429, 503])
    def test_vapi_unavailable_returns_bad_gateway(self, auth_client, provider_status):
        response = self._post_vapi_with_failure(
            auth_client, self._vapi_error(provider_status)
        )

        assert response.status_code == status.HTTP_502_BAD_GATEWAY
        assert (
            response.json()["message"]
            == agent_definition_views.PROVIDER_UNAVAILABLE_MESSAGE
        )

    def test_vapi_other_failure_keeps_generic_message(self, auth_client):
        response = self._post_vapi_with_failure(auth_client, self._vapi_error(400))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            response.json()["message"]
            == agent_definition_views.PROVIDER_FETCH_FAILED_MESSAGE
        )

    def test_vapi_slow_provider_fails_after_one_bounded_attempt(self, auth_client):
        vapi_service = pytest.importorskip("ee.voice.services.vapi_service")
        with (
            patch("tfc.ee_gating.check_ee_feature", return_value=None),
            patch(
                "requests.get", side_effect=requests.exceptions.ReadTimeout()
            ) as upstream,
            patch("ee.voice.services.voice_engine.time.sleep") as sleep,
        ):
            response = auth_client.post(
                self.URL,
                {"assistant_id": "asst_123", "api_key": "key_123", "provider": "vapi"},
                format="json",
            )

        assert response.status_code == status.HTTP_504_GATEWAY_TIMEOUT
        assert (
            response.json()["message"]
            == agent_definition_views.PROVIDER_TIMEOUT_MESSAGE
        )
        upstream.assert_called_once()
        sleep.assert_not_called()
        assert (
            upstream.call_args.kwargs["timeout"]
            == vapi_service.VAPI_ASSISTANT_FETCH_TIMEOUT
        )

    @pytest.mark.parametrize(
        "provider_status,expected_status,expected_message",
        [
            (
                401,
                status.HTTP_400_BAD_REQUEST,
                agent_definition_views.PROVIDER_INVALID_KEY_MESSAGE,
            ),
            (
                404,
                status.HTTP_400_BAD_REQUEST,
                agent_definition_views.PROVIDER_ASSISTANT_NOT_FOUND_MESSAGE,
            ),
            (
                503,
                status.HTTP_502_BAD_GATEWAY,
                agent_definition_views.PROVIDER_UNAVAILABLE_MESSAGE,
            ),
        ],
    )
    def test_real_vapi_service_error_maps_without_provider_body(
        self, auth_client, provider_status, expected_status, expected_message
    ):
        # Drive the real VapiService: a non-200 goes through
        # _handle_error_response, its status_code reaches the view's mapper,
        # and the provider's own body never reaches the client.
        pytest.importorskip("ee.voice.services.vapi_service")
        provider_body = '{"message": "test-provider-internal-detail shard-7"}'
        upstream_response = MagicMock(status_code=provider_status, text=provider_body)
        upstream_response.json.return_value = json.loads(provider_body)
        with (
            patch("tfc.ee_gating.check_ee_feature", return_value=None),
            patch("requests.get", return_value=upstream_response) as upstream,
        ):
            response = auth_client.post(
                self.URL,
                {"assistant_id": "asst_123", "api_key": "key_123", "provider": "vapi"},
                format="json",
            )

        upstream.assert_called_once()
        assert response.status_code == expected_status
        body = response.json()
        assert body["message"] == expected_message
        # The browser reads the flattened envelope's ``result``.
        assert body["result"] == expected_message
        content = response.content.decode()
        assert "test-provider-internal-detail" not in content
        assert "shard-7" not in content
        if expected_status == status.HTTP_502_BAD_GATEWAY:
            assert body["code"] == agent_definition_views.PROVIDER_FETCH_ERROR_CODE

    def test_voice_sim_feature_unavailable_returns_402(self, auth_client):
        """Regression: voice_sim entitlement denial must surface as HTTP 402,
        not the generic 400 'recheck API key' that the bare except previously
        emitted — that message sent users to debug credentials when the real
        cause was plan entitlement.
        """
        from tfc.ee_gating import EEFeature, FeatureUnavailable

        with patch(
            "tfc.ee_gating.check_ee_feature",
            side_effect=FeatureUnavailable(EEFeature.VOICE_SIM),
        ):
            response = auth_client.post(
                self.URL,
                {
                    "assistant_id": "asst_123",
                    "api_key": "key_123",
                    "provider": "vapi",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED

    def test_missing_fields(self, auth_client):
        response = auth_client.post(
            self.URL,
            {"provider": "vapi"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_rejects_unknown_fields(self, auth_client):
        response = auth_client.post(
            self.URL,
            {
                "assistant_id": "asst_123",
                "api_key": "key_123",
                "provider": "vapi",
                "legacy_extra": "should-not-be-accepted",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["status"] is False
        assert response.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_unauthenticated(self, api_client):
        response = api_client.post(
            self.URL,
            {"assistant_id": "a", "api_key": "b", "provider": "vapi"},
            format="json",
        )
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


@pytest.mark.integration
@pytest.mark.api
class TestAgentDefinitionOperationsCRUD:
    """Regression coverage for the router-backed agent definition CRUD API."""

    URL = "/simulate/api/agent-definition-operations/"

    def test_text_agent_crud_does_not_use_read_only_serializer(self, auth_client):
        payload = {
            "agent_name": "Operations Text Bot",
            "agent_type": "text",
            "inbound": True,
            "languages": ["en"],
            "description": "Created through the operations ViewSet.",
            "model": "gpt-4o-mini",
            "model_details": {"source": "test"},
        }
        response = auth_client.post(self.URL, payload, format="json")

        assert response.status_code == status.HTTP_201_CREATED
        created = response.json()
        agent_id = created["id"]
        assert created["agent_name"] == payload["agent_name"]
        assert created["inbound"] is True

        patch_response = auth_client.patch(
            f"{self.URL}{agent_id}/",
            {"description": "Updated through the operations ViewSet."},
            format="json",
        )
        assert patch_response.status_code == status.HTTP_200_OK
        assert patch_response.json()["description"] == (
            "Updated through the operations ViewSet."
        )

        delete_response = auth_client.delete(f"{self.URL}{agent_id}/")
        assert delete_response.status_code == status.HTTP_204_NO_CONTENT

    def test_create_rejects_unknown_fields(self, auth_client):
        response = auth_client.post(
            self.URL,
            {
                "agent_name": "Operations Text Bot",
                "agent_type": "text",
                "inbound": True,
                "languages": ["en"],
                "description": "Created through the operations ViewSet.",
                "legacy_extra": "should-not-be-accepted",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        details = response.data.get("details", response.data)
        assert details["legacy_extra"] == ["Unknown field."]

    def _livekit(self, name, **overrides):
        return {
            "agent_name": name,
            "agent_type": "voice",
            "provider": "livekit_bridge",
            "inbound": True,
            "languages": ["en"],
            "description": "Greet callers.",
            "livekit_url": "wss://lk.example.com",
            "livekit_api_key": "lk-key-123456",
            "livekit_api_secret": "lk-secret-123456",
            "livekit_agent_name": "front-desk",
            **overrides,
        }

    def _phone(self, name, **overrides):
        return {
            "agent_name": name,
            "agent_type": "voice",
            "provider": "others",
            "inbound": True,
            "languages": ["en"],
            "description": "Answer the clinic line.",
            "contact_number": "+14155550100",
            **overrides,
        }

    @pytest.mark.parametrize("kind", ["livekit", "phone"])
    def test_create_keeps_the_prompt_on_the_first_version(self, auth_client, kind):
        name = f"Operations {kind} {uuid.uuid4().hex[:8]}"
        payload = getattr(self, f"_{kind}")(name)

        response = auth_client.post(self.URL, payload, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        version = AgentVersion.objects.get(agent_definition_id=response.json()["id"])
        assert version.description == payload["description"]

    @pytest.mark.parametrize("kind", ["livekit", "phone"])
    def test_create_refuses_a_livekit_or_phone_agent_with_a_prompt_past_the_limit(
        self, auth_client, kind
    ):
        # A blank description is already refused by the model field; only the
        # connect check knows the prompt limit.
        name = f"Refused {kind} {uuid.uuid4().hex[:8]}"
        payload = getattr(self, f"_{kind}")(name, description="x" * 65_537)

        response = auth_client.post(self.URL, payload, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        details = response.data.get("details", response.data)
        assert "at most 65536 characters" in str(details["description"]), details
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()

    def test_create_refuses_a_livekit_agent_without_a_dispatch_name(self, auth_client):
        name = f"Refused dispatch {uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            self.URL, self._livekit(name, livekit_agent_name=" "), format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        details = response.data.get("details", response.data)
        assert "livekit_agent_name" in details
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()

    @pytest.mark.parametrize(
        "kind,field,value",
        [
            # None: the field is left out of the request.
            ("livekit", "livekit_agent_name", None),
            ("livekit", "description", "x" * 65_537),
            ("phone", "description", "x" * 65_537),
        ],
        ids=["dispatch-name", "livekit-prompt", "phone-prompt"],
    )
    def test_create_with_no_agent_type_is_checked_as_the_voice_agent_it_stores(
        self, auth_client, kind, field, value
    ):
        # The model stores a voice agent when no type is sent.
        name = f"Untyped {kind} {uuid.uuid4().hex[:8]}"
        payload = getattr(self, f"_{kind}")(name)
        if value is None:
            del payload[field]
        else:
            payload[field] = value
        del payload["agent_type"]

        response = auth_client.post(self.URL, payload, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        details = response.data.get("details", response.data)
        assert field in details, details
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()

    def test_delete_soft_deletes_versions(self, auth_client, agent_definition):
        version = agent_definition.create_version(
            description="Version to cascade through operations API",
            commit_message="Initial",
            status=AgentVersion.StatusChoices.ACTIVE,
        )

        response = auth_client.delete(f"{self.URL}{agent_definition.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        agent_definition.refresh_from_db()
        version.refresh_from_db()
        assert agent_definition.deleted is True
        assert agent_definition.deleted_at is not None
        assert version.deleted is True
        assert version.deleted_at is not None

    # ------------------------------------------------------------------
    # list
    # ------------------------------------------------------------------

    def test_list_operations_returns_workspace_scoped_agents(
        self,
        auth_client,
        organization,
        workspace,
        user,
        agent_definition,
        agent_definition_text,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Operations Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Hidden Operations Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="Hidden from the requesting workspace",
            organization=organization,
            workspace=other_workspace,
            languages=["en"],
        )

        response = auth_client.get(self.URL)

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "results" in data
        assert "count" in data
        listed_ids = {row["id"] for row in data["results"]}
        assert str(agent_definition.id) in listed_ids
        assert str(agent_definition_text.id) in listed_ids
        assert str(hidden_agent.id) not in listed_ids
        # Detail-serializer shape: assert on a real field returned by
        # AgentDefinitionResponseSerializer.
        sample = next(
            row for row in data["results"] if row["id"] == str(agent_definition.id)
        )
        assert sample["agent_name"] == agent_definition.agent_name
        assert sample["agent_type"] == agent_definition.agent_type

    def test_list_operations_unauthenticated_returns_401(self, api_client):
        response = api_client.get(self.URL)
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    # ------------------------------------------------------------------
    # retrieve
    # ------------------------------------------------------------------

    def test_retrieve_operation_returns_agent_fields(
        self, auth_client, agent_definition
    ):
        response = auth_client.get(f"{self.URL}{agent_definition.id}/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["id"] == str(agent_definition.id)
        assert data["agent_name"] == agent_definition.agent_name
        assert data["agent_type"] == agent_definition.agent_type
        assert data["inbound"] is True
        assert data["provider"] == agent_definition.provider
        assert data["contact_number"] == agent_definition.contact_number

    def test_retrieve_operation_unauthenticated_returns_401(
        self, api_client, agent_definition
    ):
        response = api_client.get(f"{self.URL}{agent_definition.id}/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_retrieve_operation_not_found_returns_404(self, auth_client):
        response = auth_client.get(f"{self.URL}{uuid.uuid4()}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_operation_other_workspace_returns_404(
        self, auth_client, organization, user
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Retrieve Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Hidden Retrieve Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="Hidden retrieve target",
            organization=organization,
            workspace=other_workspace,
            languages=["en"],
        )

        response = auth_client.get(f"{self.URL}{hidden_agent.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        hidden_agent.refresh_from_db()
        assert hidden_agent.agent_name == "Hidden Retrieve Agent"

    # ------------------------------------------------------------------
    # update (PUT)
    # ------------------------------------------------------------------

    def test_put_update_operation_persists_changes(
        self, auth_client, agent_definition_text
    ):
        payload = {
            "agent_name": "Renamed Operations Text Bot",
            "agent_type": agent_definition_text.agent_type,
            "inbound": True,
            "languages": ["en"],
            "description": "Renamed via PUT.",
        }
        response = auth_client.put(
            f"{self.URL}{agent_definition_text.id}/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["agent_name"] == "Renamed Operations Text Bot"
        assert body["description"] == "Renamed via PUT."

        agent_definition_text.refresh_from_db()
        assert agent_definition_text.agent_name == "Renamed Operations Text Bot"
        assert agent_definition_text.description == "Renamed via PUT."

    def test_put_update_operation_unauthenticated_returns_401(
        self, api_client, agent_definition_text
    ):
        response = api_client.put(
            f"{self.URL}{agent_definition_text.id}/",
            {
                "agent_name": "Should Not Persist",
                "agent_type": agent_definition_text.agent_type,
                "inbound": True,
                "languages": ["en"],
            },
            format="json",
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]
        agent_definition_text.refresh_from_db()
        assert agent_definition_text.agent_name == "Test Text Agent"

    def test_put_update_operation_not_found_returns_404(self, auth_client):
        response = auth_client.put(
            f"{self.URL}{uuid.uuid4()}/",
            {
                "agent_name": "Ghost Bot",
                "agent_type": "text",
                "inbound": True,
                "languages": ["en"],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_put_update_operation_other_workspace_returns_404(
        self, auth_client, organization, user
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Update Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Hidden Update Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="Hidden update target",
            organization=organization,
            workspace=other_workspace,
            languages=["en"],
        )

        response = auth_client.put(
            f"{self.URL}{hidden_agent.id}/",
            {
                "agent_name": "Leaked Hidden Agent",
                "agent_type": hidden_agent.agent_type,
                "inbound": True,
                "languages": ["en"],
                "description": "Should not persist",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        hidden_agent.refresh_from_db()
        assert hidden_agent.agent_name == "Hidden Update Agent"
        assert hidden_agent.description == "Hidden update target"

    # ------------------------------------------------------------------
    # partial_update (PATCH)
    # ------------------------------------------------------------------

    def test_partial_update_operation_persists_field_change(
        self, auth_client, agent_definition_text
    ):
        original_name = agent_definition_text.agent_name
        original_type = agent_definition_text.agent_type
        original_inbound = agent_definition_text.inbound

        response = auth_client.patch(
            f"{self.URL}{agent_definition_text.id}/",
            {"description": "new-value"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["description"] == "new-value"

        agent_definition_text.refresh_from_db()
        assert agent_definition_text.description == "new-value"
        assert agent_definition_text.agent_name == original_name
        assert agent_definition_text.agent_type == original_type
        assert agent_definition_text.inbound == original_inbound

    def test_partial_update_operation_ignores_read_only_fields(
        self, auth_client, agent_definition_text, organization
    ):
        original_id = agent_definition_text.id
        original_org_id = agent_definition_text.organization_id
        other_org_id = uuid.uuid4()

        response = auth_client.patch(
            f"{self.URL}{agent_definition_text.id}/",
            {
                "id": str(uuid.uuid4()),
                "organization": str(other_org_id),
                "description": "read-only-check",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        agent_definition_text.refresh_from_db()
        assert agent_definition_text.id == original_id
        assert agent_definition_text.organization_id == original_org_id
        assert agent_definition_text.description == "read-only-check"

    def test_partial_update_operation_unauthenticated_returns_401(
        self, api_client, agent_definition_text
    ):
        response = api_client.patch(
            f"{self.URL}{agent_definition_text.id}/",
            {"description": "should-not-persist"},
            format="json",
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]
        agent_definition_text.refresh_from_db()
        assert agent_definition_text.description == "Test text agent"

    def test_partial_update_operation_not_found_returns_404(self, auth_client):
        response = auth_client.patch(
            f"{self.URL}{uuid.uuid4()}/",
            {"description": "ghost"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_partial_update_operation_other_workspace_returns_404(
        self, auth_client, organization, user
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Patch Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Hidden Patch Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="Hidden patch target",
            organization=organization,
            workspace=other_workspace,
            languages=["en"],
        )

        response = auth_client.patch(
            f"{self.URL}{hidden_agent.id}/",
            {"description": "leaked"},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        hidden_agent.refresh_from_db()
        assert hidden_agent.description == "Hidden patch target"

    # ------------------------------------------------------------------
    # destroy (DELETE)
    # ------------------------------------------------------------------

    def test_destroy_operation_soft_deletes(self, auth_client, agent_definition):
        response = auth_client.delete(f"{self.URL}{agent_definition.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        agent_definition.refresh_from_db()
        assert agent_definition.deleted is True
        assert agent_definition.deleted_at is not None

    def test_destroy_operation_unauthenticated_returns_401(
        self, api_client, agent_definition
    ):
        response = api_client.delete(f"{self.URL}{agent_definition.id}/")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]
        agent_definition.refresh_from_db()
        assert agent_definition.deleted is False
        assert agent_definition.deleted_at is None

    def test_destroy_operation_not_found_returns_404(self, auth_client):
        response = auth_client.delete(f"{self.URL}{uuid.uuid4()}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_destroy_operation_other_workspace_returns_404(
        self, auth_client, organization, user
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Destroy Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Hidden Destroy Agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="Hidden destroy target",
            organization=organization,
            workspace=other_workspace,
            languages=["en"],
        )

        response = auth_client.delete(f"{self.URL}{hidden_agent.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        hidden_agent.refresh_from_db()
        assert hidden_agent.deleted is False
        assert hidden_agent.deleted_at is None


# ============================================================================
# TestCreateAgentDefinitionObservability
# ============================================================================


def _observed_payload(name, **overrides):
    payload = {
        "agent_name": name,
        "agent_type": "voice",
        "provider": "vapi",
        "contact_number": "+12345678901",
        "inbound": True,
        "commit_message": "Initial version",
        "languages": ["en"],
        "description": "An observed bot",
        "assistant_id": "assistant_123",
        "api_key": "test-key",
        "authentication_method": "api_key",
        "observability_enabled": True,
    }
    payload.update(overrides)
    return payload


@pytest.mark.integration
@pytest.mark.api
class TestCreateAgentDefinitionObservability:
    """The create view turns observability on only through the switch."""

    URL = "/simulate/agent-definitions/create/"

    @pytest.fixture(autouse=True)
    def vapi_knows_the_assistant(self):
        with patch(GET, return_value=provider_answer(200, VAPI)) as get:
            yield get

    def test_create_refused_leaves_no_agent(
        self, auth_client, vapi_knows_the_assistant
    ):
        name = f"Refused {uuid.uuid4().hex[:8]}"
        created = _created()
        credentials = ProviderCredentials.no_workspace_objects.count()
        refusing = make_summary(missing=("credential", "provider_agent_id"))

        with seams(refusing):
            response = auth_client.post(
                self.URL, _observed_payload(name), format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        vapi_knows_the_assistant.assert_not_called()
        refusal = observability_switch.ObservabilityRefused(
            (
                observability_switch.PREREQUISITES["credential"],
                observability_switch.PREREQUISITES["provider_agent_id"],
            )
        )
        assert response.json() == observability_switch.refusal_body(refusal)
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()
        assert not AgentVersion.objects.filter(
            agent_definition__agent_name=name
        ).exists()
        assert ProviderCredentials.no_workspace_objects.count() == credentials
        assert _created() == created

    def test_create_turns_on_after_credentials_and_before_the_snapshot(
        self, auth_client
    ):
        name = f"Observed {uuid.uuid4().hex[:8]}"
        order = []
        real_sync = agent_definition_views.sync_provider_credentials
        real_switch = agent_definition_views.set_agent_observability
        real_snapshot = AgentVersion.create_snapshot

        def sync(*args, **kwargs):
            order.append("credentials")
            return real_sync(*args, **kwargs)

        def switch(*args, **kwargs):
            order.append("switch")
            return real_switch(*args, **kwargs)

        def snapshot(self, *args, **kwargs):
            order.append("snapshot")
            return real_snapshot(self, *args, **kwargs)

        with (
            seams(make_summary()),
            patch.object(agent_definition_views, "sync_provider_credentials", sync),
            patch.object(agent_definition_views, "set_agent_observability", switch),
            patch.object(AgentVersion, "create_snapshot", snapshot),
        ):
            response = auth_client.post(
                self.URL, _observed_payload(name), format="json"
            )

        assert response.status_code == status.HTTP_201_CREATED
        last_snapshot = max(i for i, step in enumerate(order) if step == "snapshot")
        assert order.index("credentials") < order.index("switch") < last_snapshot

        agent = AgentDefinition.no_workspace_objects.get(agent_name=name)
        row = agent.observability_provider
        assert (row.enabled, row.provider, row.project.name) == (True, "vapi", name)
        version = AgentVersion.objects.get(agent_definition=agent)
        assert version.configuration_snapshot["observability_enabled"] is True
        assert version.credentials.get_api_key() == "test-key"

    def test_create_keeps_its_gate_for_the_switch(self, auth_client):
        # A switch call needs the flag, an agent id, a key and a supported provider.
        cases = [
            _observed_payload(
                f"Off {uuid.uuid4().hex[:8]}", observability_enabled=False
            ),
            _observed_payload(
                f"Others {uuid.uuid4().hex[:8]}",
                provider="others",
                api_key="",
                assistant_id="",
            ),
        ]
        for payload in cases:
            created = _created()
            with patch.object(
                agent_definition_views, "set_agent_observability"
            ) as switch_call:
                response = auth_client.post(self.URL, payload, format="json")
            assert response.status_code == status.HTTP_201_CREATED
            switch_call.assert_not_called()
            assert _created() == created
            agent = AgentDefinition.no_workspace_objects.get(
                agent_name=payload["agent_name"]
            )
            assert agent.observability_provider_id is None

        # An others agent that gives both is switched on, as before.
        name = f"Others {uuid.uuid4().hex[:8]}"
        with seams(make_summary(provider="others")):
            response = auth_client.post(
                self.URL, _observed_payload(name, provider="others"), format="json"
            )
        assert response.status_code == status.HTTP_201_CREATED
        row = AgentDefinition.no_workspace_objects.get(
            agent_name=name
        ).observability_provider
        assert (row.enabled, row.provider) == (True, "others")

    def test_create_project_limit_answers_as_today(self, auth_client):
        name = f"Limited {uuid.uuid4().hex[:8]}"
        created = _created()
        with (
            seams(make_summary()),
            patch.object(
                observability_switch,
                "create_observability_provider",
                side_effect=agent_definition_views.ResourceLimitError("limit"),
            ),
        ):
            response = auth_client.post(
                self.URL, _observed_payload(name), format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "PROJECT CREATION LIMIT REACHED" in str(response.json())
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()
        assert _created() == created

    def test_provider_refusal_after_the_switch_leaves_no_project(self, auth_client):
        name = f"Unknown {uuid.uuid4().hex[:8]}"
        created = _created()
        with seams(make_summary()), patch(GET, return_value=provider_answer(404)):
            response = auth_client.post(
                self.URL, _observed_payload(name), format="json"
            )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json()["code"] == "provider_agent_not_found"
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()
        assert _created() == created

    def test_unknown_vapi_assistant_returns_422_when_collector_grants_disabled(
        self, auth_client
    ):
        from django.test import override_settings

        name = f"UnknownNoGrants {uuid.uuid4().hex[:8]}"
        created = _created()
        with (
            override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False),
            patch(GET, return_value=provider_answer(404)),
        ):
            response = auth_client.post(
                self.URL,
                _observed_payload(
                    name,
                    assistant_id="00000000-0000-0000-0000-000000000000",
                    api_key="e2e-vapi-key-not-real",
                    contact_number="",
                    description="",
                ),
                format="json",
            )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        body = response.json()
        assert body["code"] == "provider_agent_not_found"
        assert body["error"] == (
            "Vapi has no assistant with this ID; check the ID and try again"
        )
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()
        assert _created() == created

    def test_valid_vapi_assistant_refuses_observability_when_collector_grants_disabled(
        self, auth_client, vapi_knows_the_assistant
    ):
        from django.test import override_settings

        name = f"ValidNoGrants {uuid.uuid4().hex[:8]}"
        created = _created()
        credentials = ProviderCredentials.no_workspace_objects.count()
        with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
            response = auth_client.post(
                self.URL, _observed_payload(name), format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        vapi_knows_the_assistant.assert_called_once()
        refusal = observability_switch.ObservabilityRefused(
            (observability_switch.PROVIDER_IMPORT_DISABLED,)
        )
        assert response.json() == observability_switch.refusal_body(refusal)
        assert not AgentDefinition.no_workspace_objects.filter(agent_name=name).exists()
        assert not AgentVersion.objects.filter(
            agent_definition__agent_name=name
        ).exists()
        assert ProviderCredentials.no_workspace_objects.count() == credentials
        assert _created() == created

    def test_valid_vapi_assistant_without_observability_succeeds_when_grants_disabled(
        self, auth_client, vapi_knows_the_assistant
    ):
        from django.test import override_settings

        name = f"ValidObsOffNoGrants {uuid.uuid4().hex[:8]}"
        created = _created()
        with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
            response = auth_client.post(
                self.URL,
                _observed_payload(name, observability_enabled=False),
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        vapi_knows_the_assistant.assert_called_once()
        agent = AgentDefinition.no_workspace_objects.get(agent_name=name)
        assert agent.observability_provider_id is None
        assert _created() == created

    def test_self_hosted_default_creates_the_agent_with_call_import_on(
        self, auth_client, self_hosted_default
    ):
        name = f"SelfHosted {uuid.uuid4().hex[:8]}"
        response = auth_client.post(self.URL, _observed_payload(name), format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        row = AgentDefinition.no_workspace_objects.get(
            agent_name=name
        ).observability_provider
        assert (row.enabled, row.provider, row.project.name) == (True, "vapi", name)

    def test_self_hosted_default_turns_a_paused_import_back_on(
        self, auth_client, organization, workspace, self_hosted_default
    ):
        agent = _agent_with_row(organization, workspace, enabled=False)
        response = auth_client.put(
            f"/simulate/agent-definitions/{agent.id}/edit/",
            {"observability_enabled": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _stored_agent(agent).observability_provider.enabled is True


# ============================================================================
# TestEditAgentDefinitionObservabilitySnapshot
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
class TestEditAgentDefinitionObservabilitySnapshot:
    """The edit view writes the switch's final state into the stored version copies."""

    def _version(self, agent, organization, workspace, number, status_, snapshot):
        return AgentVersion.objects.create(
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            version_number=number,
            status=status_,
            configuration_snapshot=snapshot,
            commit_message="v",
        )

    def _stored(self, version):
        return AgentVersion.objects.get(pk=version.pk).configuration_snapshot

    def _put(self, auth_client, agent, payload):
        return auth_client.put(
            f"/simulate/agent-definitions/{agent.id}/edit/", payload, format="json"
        )

    def test_toggle_on_writes_the_active_versions_snapshot(
        self, auth_client, organization, workspace
    ):
        agent = _agent(organization, workspace)
        before = {
            "agent_name": "x",
            "description": "keep",
            "observability_enabled": False,
        }
        v1 = self._version(
            agent, organization, workspace, 1, AgentVersion.StatusChoices.ACTIVE, before
        )

        with seams(make_summary(agent_definition_id=agent.id)):
            response = self._put(auth_client, agent, {"observability_enabled": True})

        assert response.status_code == status.HTTP_200_OK
        assert self._stored(v1) == {**before, "observability_enabled": True}

    def test_toggle_off_writes_the_active_versions_snapshot(
        self, auth_client, organization, workspace
    ):
        agent = _agent_with_row(organization, workspace, enabled=True)
        before = {
            "agent_name": "x",
            "description": "keep",
            "language": "en",
            "observability_enabled": True,
        }
        v1 = self._version(
            agent, organization, workspace, 1, AgentVersion.StatusChoices.ACTIVE, before
        )

        response = self._put(auth_client, agent, {"observability_enabled": False})

        assert response.status_code == status.HTTP_200_OK
        assert self._stored(v1) == {**before, "observability_enabled": False}

    def test_edit_without_the_field_leaves_switch_and_snapshot(
        self, auth_client, organization, workspace
    ):
        agent = _agent_with_row(organization, workspace, enabled=True)
        before = {"agent_name": "x", "observability_enabled": False}
        v1 = self._version(
            agent, organization, workspace, 1, AgentVersion.StatusChoices.ACTIVE, before
        )

        with patch.object(
            agent_definition_views, "set_agent_observability"
        ) as switch_call:
            response = self._put(auth_client, agent, {"description": "Edited"})

        assert response.status_code == status.HTTP_200_OK
        switch_call.assert_not_called()
        assert self._stored(v1) == before
        assert _stored_agent(agent).observability_provider.enabled is True

    def test_active_and_latest_versions_are_written(
        self, auth_client, organization, workspace
    ):
        choices = AgentVersion.StatusChoices
        off = {"agent_name": "x", "observability_enabled": False}

        # The active version is older than the newest one.
        agent = _agent(organization, workspace)
        v1 = self._version(agent, organization, workspace, 1, choices.ARCHIVED, off)
        v2 = self._version(agent, organization, workspace, 2, choices.ACTIVE, off)
        v3 = self._version(agent, organization, workspace, 3, choices.ARCHIVED, off)
        with seams(make_summary(agent_definition_id=agent.id)):
            response = self._put(auth_client, agent, {"observability_enabled": True})
        assert response.status_code == status.HTTP_200_OK
        assert self._stored(v2) == {**off, "observability_enabled": True}
        assert self._stored(v3) == {**off, "observability_enabled": True}
        assert self._stored(v1) == off

        # No active version: the newest one is written.
        drafts = _agent(organization, workspace)
        d1 = self._version(drafts, organization, workspace, 1, choices.DRAFT, off)
        d2 = self._version(drafts, organization, workspace, 2, choices.DRAFT, off)
        with seams(make_summary(agent_definition_id=drafts.id)):
            response = self._put(auth_client, drafts, {"observability_enabled": True})
        assert response.status_code == status.HTTP_200_OK
        assert self._stored(d2) == {**off, "observability_enabled": True}
        assert self._stored(d1) == off

        # Active and newest are the same version.
        single = _agent(organization, workspace)
        s1 = self._version(single, organization, workspace, 1, choices.ACTIVE, off)
        with seams(make_summary(agent_definition_id=single.id)):
            response = self._put(auth_client, single, {"observability_enabled": True})
        assert response.status_code == status.HTTP_200_OK
        assert self._stored(s1) == {**off, "observability_enabled": True}

    def test_refused_turn_on_writes_nothing(self, auth_client, organization, workspace):
        agent = _agent(organization, workspace)
        before = {"agent_name": "x", "observability_enabled": False}
        v1 = self._version(
            agent, organization, workspace, 1, AgentVersion.StatusChoices.ACTIVE, before
        )

        with seams(make_summary(missing=("credential", "provider_agent_id"))):
            response = self._put(auth_client, agent, {"observability_enabled": True})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert self._stored(v1) == before

    def test_form_save_after_the_toggle_keeps_the_switch_on(
        self, auth_client, organization, workspace
    ):
        agent = _agent(organization, workspace)
        v1 = self._version(
            agent,
            organization,
            workspace,
            1,
            AgentVersion.StatusChoices.ACTIVE,
            {"agent_name": "x", "observability_enabled": False},
        )

        with seams(make_summary(agent_definition_id=agent.id)):
            toggled = self._put(auth_client, agent, {"observability_enabled": True})
            assert toggled.status_code == status.HTTP_200_OK

            # What the config form fills itself from, then what it sends back.
            detail = auth_client.get(
                f"/simulate/agent-definitions/{agent.id}/versions/{v1.id}/"
            )
            assert detail.status_code == status.HTTP_200_OK
            shown = detail.json()["configuration_snapshot"]["observability_enabled"]
            saved = auth_client.post(
                f"/simulate/agent-definitions/{agent.id}/versions/create/",
                {
                    "commit_message": "form",
                    "description": "unrelated",
                    "observability_enabled": shown,
                },
                format="json",
            )

        assert shown is True
        assert saved.status_code == status.HTTP_201_CREATED
        row = _stored_agent(agent).observability_provider
        assert row.enabled is True
        newest = (
            AgentVersion.objects.filter(agent_definition=agent)
            .order_by("-version_number")
            .first()
        )
        assert newest.pk != v1.pk
        assert newest.configuration_snapshot["observability_enabled"] is True
