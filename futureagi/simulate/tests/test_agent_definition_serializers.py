"""
Unit tests for Agent Definition and Agent Version request/response serializers.

Tests cover:
- AgentDefinitionCreateRequestSerializer: field-level + cross-field validation
- AgentDefinitionEditRequestSerializer: partial update validation
- AgentDefinitionBulkDeleteRequestSerializer: agent_ids list validation
- AgentDefinitionFilterSerializer: query param validation
- FetchAssistantRequestSerializer: provider fetch validation
- AgentVersionCreateRequestSerializer: version creation validation
- AgentDefinitionResponseSerializer: output shape verification
- AgentVersionResponseSerializer: output shape verification
"""

import uuid

import pytest

from simulate.serializers.requests.agent_definition import (
    AgentDefinitionBulkDeleteRequestSerializer,
    AgentDefinitionCreateRequestSerializer,
    AgentDefinitionEditRequestSerializer,
    AgentDefinitionFilterSerializer,
    FetchAssistantRequestSerializer,
)
from simulate.serializers.requests.agent_version import (
    AgentVersionCreateRequestSerializer,
)

# ============================================================================
# Helper: minimal valid payloads
# ============================================================================


def _voice_agent_payload(**overrides):
    """Return a minimal valid payload for creating a voice agent."""
    data = {
        "agent_name": "Test Voice Agent",
        "agent_type": "voice",
        "commit_message": "Initial version",
        "provider": "vapi",
        "contact_number": "+12345678901",
        "inbound": True,
        "languages": ["en"],
    }
    data.update(overrides)
    return data


def _text_agent_payload(**overrides):
    """Return a minimal valid payload for creating a text agent."""
    data = {
        "agent_name": "Test Text Agent",
        "agent_type": "text",
        "commit_message": "Initial version",
        "inbound": True,
    }
    data.update(overrides)
    return data


# ============================================================================
# TestAgentDefinitionCreateRequestSerializer
# ============================================================================


@pytest.mark.unit
class TestAgentDefinitionCreateRequestSerializer:
    """Tests for POST /agent-definitions/create/ request validation."""

    def test_valid_voice_agent(self):
        serializer = AgentDefinitionCreateRequestSerializer(data=_voice_agent_payload())
        assert serializer.is_valid(), serializer.errors

    def test_valid_text_agent(self):
        serializer = AgentDefinitionCreateRequestSerializer(data=_text_agent_payload())
        assert serializer.is_valid(), serializer.errors

    def test_valid_bland_inbound_voice_agent(self):
        # Bland has no web bridge, so an inbound Bland agent is reached over the
        # phone path — a contact_number is the only provider-specific requirement.
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(provider="bland")
        )
        assert serializer.is_valid(), serializer.errors

    def test_missing_agent_name(self):
        data = _voice_agent_payload()
        del data["agent_name"]
        serializer = AgentDefinitionCreateRequestSerializer(data=data)
        assert not serializer.is_valid()
        assert "agent_name" in serializer.errors

    def test_blank_agent_name(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(agent_name="   ")
        )
        assert not serializer.is_valid()
        assert "agent_name" in serializer.errors

    def test_missing_commit_message(self):
        data = _voice_agent_payload()
        del data["commit_message"]
        serializer = AgentDefinitionCreateRequestSerializer(data=data)
        assert not serializer.is_valid()
        assert "commit_message" in serializer.errors

    def test_blank_commit_message(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(commit_message="   ")
        )
        assert not serializer.is_valid()
        assert "commit_message" in serializer.errors

    def test_invalid_agent_type(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(agent_type="invalid")
        )
        assert not serializer.is_valid()
        assert "agent_type" in serializer.errors

    def test_voice_agent_missing_provider(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(provider=None)
        )
        assert not serializer.is_valid()
        assert "provider" in serializer.errors

    def test_voice_agent_missing_contact_number(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(contact_number=None)
        )
        assert not serializer.is_valid()
        assert "contact_number" in serializer.errors

    def test_provider_identity_without_secret_accepts_missing_contact_number(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(
                contact_number=None,
                assistant_id="assistant_123",
                api_key=None,
            )
        )

        assert serializer.is_valid(), serializer.errors

    def test_invalid_contact_number_format(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(contact_number="+123abc456")
        )
        assert not serializer.is_valid()
        assert "contact_number" in serializer.errors

    def test_contact_number_too_short(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(contact_number="+123456")
        )
        assert not serializer.is_valid()
        assert "contact_number" in serializer.errors

    @pytest.mark.parametrize("provider", ["livekit", "livekit_bridge"])
    @pytest.mark.parametrize(
        "bad_number", ["not-e164", "+447911123456", "+18765551234"]
    )
    def test_livekit_rejects_non_blank_invalid_or_disallowed_contact_number(
        self, settings, provider, bad_number
    ):
        settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
        settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1876", "+1900"]
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(
                provider=provider,
                contact_number=bad_number,
                livekit_url="wss://example.livekit.cloud",
                livekit_api_key="APIexamplekey",
                livekit_api_secret="example-secret",
                livekit_agent_name="test-agent",
            )
        )
        assert not serializer.is_valid()
        assert "contact_number" in serializer.errors

    @pytest.mark.parametrize("provider", ["livekit", "livekit_bridge"])
    def test_livekit_accepts_blank_contact_number_under_dial_policy(
        self, settings, provider
    ):
        settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
        settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1876", "+1900"]
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(
                provider=provider,
                contact_number="",
                description="You help callers.",
                livekit_url="wss://example.livekit.cloud",
                livekit_api_key="APIexamplekey",
                livekit_api_secret="example-secret",
                livekit_agent_name="test-agent",
            )
        )
        assert serializer.is_valid(), serializer.errors

    def test_outbound_missing_api_key(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(
                inbound=False,
                assistant_id="asst_123",
                authentication_method="api_key",
            )
        )
        assert not serializer.is_valid()
        assert "api_key" in serializer.errors

    def test_outbound_missing_assistant_id(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(
                inbound=False,
                api_key="key_123",
                authentication_method="api_key",
            )
        )
        assert not serializer.is_valid()
        assert "assistant_id" in serializer.errors

    def test_outbound_livekit_does_not_require_api_key_or_assistant_id(self):
        # Outbound WebRTC via LiveKit reaches the target by managed dispatch —
        # no Bearer api_key/assistant_id and no phone number. The provider-blind
        # outbound check must not reject it.
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(
                provider="livekit_bridge",
                inbound=False,
                contact_number="",
                livekit_url="wss://example.livekit.cloud",
                livekit_api_key="APIexamplekey",
                livekit_api_secret="example-secret",
                livekit_agent_name="test-agent",
                system_prompt="Greet callers.",
            )
        )
        assert serializer.is_valid(), serializer.errors

    def test_observability_requires_api_key(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(
                observability_enabled=True,
                provider="vapi",
                assistant_id="asst_123",
                authentication_method="api_key",
            )
        )
        assert not serializer.is_valid()
        assert "api_key" in serializer.errors

    def test_invalid_language(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(language="xx")
        )
        assert not serializer.is_valid()
        assert "language" in serializer.errors

    def test_invalid_languages_item(self):
        serializer = AgentDefinitionCreateRequestSerializer(
            data=_voice_agent_payload(languages=["en", "xx"])
        )
        assert not serializer.is_valid()
        assert "languages" in serializer.errors


# ============================================================================
# TestAgentDefinitionEditRequestSerializer
# ============================================================================


@pytest.mark.unit
class TestAgentDefinitionEditRequestSerializer:
    """Tests for PUT /agent-definitions/{id}/edit/ request validation."""

    def test_valid_partial_update(self):
        serializer = AgentDefinitionEditRequestSerializer(
            data={"agent_name": "Updated Name"}
        )
        assert serializer.is_valid(), serializer.errors

    def test_all_fields_optional(self):
        serializer = AgentDefinitionEditRequestSerializer(data={})
        assert serializer.is_valid(), serializer.errors

    def test_blank_agent_name(self):
        serializer = AgentDefinitionEditRequestSerializer(data={"agent_name": "   "})
        assert not serializer.is_valid()
        assert "agent_name" in serializer.errors

    def test_invalid_language(self):
        serializer = AgentDefinitionEditRequestSerializer(data={"language": "xx"})
        assert not serializer.is_valid()
        assert "language" in serializer.errors

    def test_invalid_websocket_headers(self):
        serializer = AgentDefinitionEditRequestSerializer(
            data={"websocket_headers": "not-a-dict"}
        )
        assert not serializer.is_valid()
        assert "websocket_headers" in serializer.errors

    def test_valid_with_knowledge_base(self):
        serializer = AgentDefinitionEditRequestSerializer(
            data={"knowledge_base": str(uuid.uuid4())}
        )
        assert serializer.is_valid(), serializer.errors


# ============================================================================
# TestAgentDefinitionBulkDeleteRequestSerializer
# ============================================================================


@pytest.mark.unit
class TestAgentDefinitionBulkDeleteRequestSerializer:
    """Tests for DELETE /agent-definitions/ request validation."""

    def test_valid_agent_ids(self):
        serializer = AgentDefinitionBulkDeleteRequestSerializer(
            data={"agent_ids": [str(uuid.uuid4()), str(uuid.uuid4())]}
        )
        assert serializer.is_valid(), serializer.errors

    def test_empty_list(self):
        serializer = AgentDefinitionBulkDeleteRequestSerializer(data={"agent_ids": []})
        assert not serializer.is_valid()
        assert "agent_ids" in serializer.errors

    def test_missing_field(self):
        serializer = AgentDefinitionBulkDeleteRequestSerializer(data={})
        assert not serializer.is_valid()
        assert "agent_ids" in serializer.errors

    def test_invalid_uuid(self):
        serializer = AgentDefinitionBulkDeleteRequestSerializer(
            data={"agent_ids": ["not-a-uuid"]}
        )
        assert not serializer.is_valid()


# ============================================================================
# TestAgentDefinitionFilterSerializer
# ============================================================================


@pytest.mark.unit
class TestAgentDefinitionFilterSerializer:
    """Tests for GET /agent-definitions/ query param validation."""

    def test_valid_filters(self):
        serializer = AgentDefinitionFilterSerializer(
            data={"search": "bot", "agent_type": "voice", "page": 2}
        )
        assert serializer.is_valid(), serializer.errors

    def test_defaults(self):
        serializer = AgentDefinitionFilterSerializer(data={})
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["search"] == ""
        assert serializer.validated_data["page"] == 1

    def test_invalid_agent_type(self):
        serializer = AgentDefinitionFilterSerializer(data={"agent_type": "invalid"})
        assert not serializer.is_valid()
        assert "agent_type" in serializer.errors

    def test_invalid_page(self):
        serializer = AgentDefinitionFilterSerializer(data={"page": 0})
        assert not serializer.is_valid()
        assert "page" in serializer.errors

    def test_agent_definition_id_valid_uuid(self):
        serializer = AgentDefinitionFilterSerializer(
            data={"agent_definition_id": str(uuid.uuid4())}
        )
        assert serializer.is_valid(), serializer.errors


# ============================================================================
# TestFetchAssistantRequestSerializer
# ============================================================================


@pytest.mark.unit
class TestFetchAssistantRequestSerializer:
    """Tests for POST fetch_assistant_from_provider request validation."""

    def test_valid_request(self):
        serializer = FetchAssistantRequestSerializer(
            data={
                "assistant_id": "asst_123",
                "api_key": "key_123",
                "provider": "vapi",
            }
        )
        assert serializer.is_valid(), serializer.errors

    def test_missing_api_key(self):
        serializer = FetchAssistantRequestSerializer(
            data={"assistant_id": "asst_123", "provider": "vapi"}
        )
        assert not serializer.is_valid()
        assert "api_key" in serializer.errors

    def test_missing_assistant_id(self):
        serializer = FetchAssistantRequestSerializer(
            data={"api_key": "key_123", "provider": "vapi"}
        )
        assert not serializer.is_valid()
        assert "assistant_id" in serializer.errors

    def test_invalid_provider(self):
        serializer = FetchAssistantRequestSerializer(
            data={
                "assistant_id": "asst_123",
                "api_key": "key_123",
                "provider": "invalid_provider",
            }
        )
        assert not serializer.is_valid()
        assert "provider" in serializer.errors

    def test_bland_provider_accepted(self):
        # Bland is a supported voice provider; assistant_id carries the pathway id.
        serializer = FetchAssistantRequestSerializer(
            data={
                "assistant_id": "a0f0d4ed-f5f5-4f16-b3f9-22166594d7a7",
                "api_key": "bland_key_123",
                "provider": "bland",
            }
        )
        assert serializer.is_valid(), serializer.errors


# ============================================================================
# TestAgentVersionCreateRequestSerializer
# ============================================================================


@pytest.mark.unit
class TestAgentVersionCreateRequestSerializer:
    """Tests for POST /agent-definitions/{id}/versions/create/ request validation."""

    def test_valid_version_create(self):
        serializer = AgentVersionCreateRequestSerializer(
            data={
                "agent_name": "Updated Bot",
                "commit_message": "Improved prompts",
                "languages": ["en", "es"],
            }
        )
        assert serializer.is_valid(), serializer.errors

    def test_all_fields_optional(self):
        serializer = AgentVersionCreateRequestSerializer(data={})
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["commit_message"] == ""

    def test_blank_agent_name(self):
        serializer = AgentVersionCreateRequestSerializer(data={"agent_name": "   "})
        assert not serializer.is_valid()
        assert "agent_name" in serializer.errors

    def test_invalid_language(self):
        serializer = AgentVersionCreateRequestSerializer(data={"language": "xx"})
        assert not serializer.is_valid()
        assert "language" in serializer.errors

    def test_invalid_languages_item(self):
        serializer = AgentVersionCreateRequestSerializer(
            data={"languages": ["en", "zz"]}
        )
        assert not serializer.is_valid()
        assert "languages" in serializer.errors

    def test_valid_with_observability(self):
        serializer = AgentVersionCreateRequestSerializer(
            data={"observability_enabled": True, "commit_message": "Enable tracing"}
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["observability_enabled"] is True

    def test_livekit_max_concurrency_capped(self):
        # This path had no concurrency cap before it started carrying vapi/retell
        # values; the field must reject anything above DEFAULT_ORG_LIMIT.
        from simulate.temporal.constants import DEFAULT_ORG_LIMIT

        serializer = AgentVersionCreateRequestSerializer(
            data={"livekit_max_concurrency": DEFAULT_ORG_LIMIT + 1}
        )
        assert not serializer.is_valid()
        assert "livekit_max_concurrency" in serializer.errors

    def test_livekit_max_concurrency_at_cap_allowed(self):
        from simulate.temporal.constants import DEFAULT_ORG_LIMIT

        serializer = AgentVersionCreateRequestSerializer(
            data={"livekit_max_concurrency": DEFAULT_ORG_LIMIT}
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["livekit_max_concurrency"] == DEFAULT_ORG_LIMIT


# ============================================================================
# TestAgentDefinitionResponseSerializer (needs DB)
# ============================================================================


@pytest.mark.integration
class TestAgentDefinitionResponseSerializer:
    """Tests for AgentDefinitionResponseSerializer output shape."""

    def test_serializes_all_fields(self, db, organization, workspace):
        from simulate.models import AgentDefinition
        from simulate.serializers.response.agent_definition import (
            AgentDefinitionResponseSerializer,
        )

        agent = AgentDefinition.objects.create(
            agent_name="Test Agent",
            agent_type="voice",
            contact_number="+12345678901",
            inbound=True,
            description="A test agent",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )

        data = AgentDefinitionResponseSerializer(agent).data

        expected_fields = {
            "id",
            "agent_name",
            "agent_type",
            "contact_number",
            "inbound",
            "target_speaks_first",
            "description",
            "assistant_id",
            "provider",
            "language",
            "languages",
            "authentication_method",
            "websocket_url",
            "websocket_headers",
            "workspace",
            "knowledge_base",
            "organization",
            "api_key",
            "observability_provider",
            "created_at",
            "updated_at",
            "model",
            "model_details",
            "livekit_url",
            "livekit_api_key",
            "livekit_agent_name",
            "livekit_config_json",
            "livekit_max_concurrency",
            "has_vapi_public_key",
            "epoch_constraints",
        }
        assert set(data.keys()) == expected_fields

    def test_read_only(self, db, organization, workspace):
        from simulate.serializers.response.agent_definition import (
            AgentDefinitionResponseSerializer,
        )

        serializer = AgentDefinitionResponseSerializer()
        for field_name, field in serializer.fields.items():
            assert field.read_only, f"Field '{field_name}' should be read-only"

    def test_uuid_fields_are_strings(self, db, organization, workspace):
        from simulate.models import AgentDefinition
        from simulate.serializers.response.agent_definition import (
            AgentDefinitionResponseSerializer,
        )

        agent = AgentDefinition.objects.create(
            agent_name="Test Agent",
            agent_type="voice",
            inbound=True,
            description="Test",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )

        data = AgentDefinitionResponseSerializer(agent).data
        # id is always a string (UUID serialized by DRF)
        assert isinstance(data["id"], str)
        # organization is a PK — may be UUID object or int depending on DRF version
        assert data["organization"] is not None


# ============================================================================
# TestAgentVersionResponseSerializer (needs DB)
# ============================================================================


@pytest.mark.integration
class TestAgentVersionResponseSerializer:
    """Tests for AgentVersionResponseSerializer output shape."""

    def test_serializes_all_fields(self, db, organization, workspace):
        from simulate.models import AgentDefinition
        from simulate.serializers.response.agent_version import (
            AgentVersionResponseSerializer,
        )

        agent = AgentDefinition.objects.create(
            agent_name="Test Agent",
            agent_type="voice",
            inbound=True,
            description="Test",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        version = agent.create_version(
            description="First version",
            commit_message="Initial",
            status="active",
        )

        data = AgentVersionResponseSerializer(version).data

        expected_fields = {
            "id",
            "version_number",
            "version_name",
            "version_name_display",
            "status",
            "status_display",
            "score",
            "test_count",
            "pass_rate",
            "description",
            "commit_message",
            "release_notes",
            "agent_definition",
            "organization",
            "configuration_snapshot",
            "is_active",
            "is_latest",
            "library_skills",
            "agent_kind",
            "source",
            "origin",
            "preflight_status",
            "check_step",
            "check_failure",
            "check_started_at",
            "can_settle_connector",
            "reading_environment",
            "environments_count",
            "no_code_changes_from",
            "api_key",
            "created_at",
            "updated_at",
        }
        assert set(data.keys()) == expected_fields

    def test_configuration_snapshot_uuid_safe(self, db, organization, workspace):
        from simulate.models import AgentDefinition
        from simulate.serializers.response.agent_version import (
            AgentVersionResponseSerializer,
        )

        agent = AgentDefinition.objects.create(
            agent_name="Test Agent",
            agent_type="voice",
            inbound=True,
            description="Test",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        version = agent.create_version(
            description="Test", commit_message="Test", status="active"
        )

        data = AgentVersionResponseSerializer(version).data
        snapshot = data["configuration_snapshot"]
        assert isinstance(snapshot, dict)
        # No raw UUID objects — all values should be JSON-serializable primitives
        for key, value in snapshot.items():
            assert not hasattr(value, "hex"), (
                f"Snapshot key '{key}' contains a UUID object instead of a string"
            )

    def test_version_name_display(self, db, organization, workspace):
        from simulate.models import AgentDefinition
        from simulate.serializers.response.agent_version import (
            AgentVersionResponseSerializer,
        )

        agent = AgentDefinition.objects.create(
            agent_name="Test Agent",
            agent_type="voice",
            inbound=True,
            description="Test",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        version = agent.create_version(
            description="Test", commit_message="Test", status="active"
        )

        data = AgentVersionResponseSerializer(version).data
        assert data["version_name_display"] == "v1"

    def test_old_snapshot_reads_off_once_the_link_is_dead(
        self, db, organization, workspace
    ):
        from simulate.serializers.response.agent_version import (
            AgentVersionResponseSerializer,
        )
        from tracer.tests.test_observability_switch import (
            _agent_with_row,
            _delete_project,
        )

        agent = _agent_with_row(organization, workspace, enabled=True)
        version = agent.create_version(
            description="Test", commit_message="While on", status="active"
        )
        live = AgentVersionResponseSerializer(version).data
        assert live["configuration_snapshot"]["observability_enabled"] is True

        _delete_project(agent)
        version = type(version).objects.get(pk=version.pk)
        assert version.configuration_snapshot["observability_enabled"] is True
        dead = AgentVersionResponseSerializer(version).data
        assert dead["configuration_snapshot"]["observability_enabled"] is False
        # What is stored is left as it was.
        assert version.configuration_snapshot["observability_enabled"] is True

    def test_old_snapshot_that_says_off_stays_off_while_the_link_is_on(
        self, db, organization, workspace
    ):
        from simulate.serializers.response.agent_version import (
            AgentVersionResponseSerializer,
        )
        from tracer.models.observability_provider import ObservabilityProvider
        from tracer.tests.test_observability_switch import (
            _agent_with_row,
            _stored_agent,
        )

        # The override only turns an on into an off. It never turns an off on.
        agent = _agent_with_row(organization, workspace, enabled=False)
        version = agent.create_version(
            description="Test", commit_message="While off", status="active"
        )
        assert version.configuration_snapshot["observability_enabled"] is False
        ObservabilityProvider.no_workspace_objects.filter(
            pk=agent.observability_provider_id
        ).update(enabled=True)
        stored = _stored_agent(agent)
        assert stored.observability_provider.enabled
        assert not stored.observability_provider.project.deleted

        version = type(version).objects.get(pk=version.pk)
        data = AgentVersionResponseSerializer(version).data
        assert data["configuration_snapshot"]["observability_enabled"] is False


@pytest.mark.integration
class TestAgentDefinitionSerializerObservability:
    """An update that does not say reads the agent's switch from its link."""

    def _errors(self, agent):
        from simulate.serializers.agent_definition import AgentDefinitionSerializer

        serializer = AgentDefinitionSerializer(
            agent, data={"description": "Edited"}, partial=True
        )
        serializer.is_valid()
        return serializer.errors

    def test_live_link_that_is_on_needs_the_key(self, db, organization, workspace):
        from tracer.tests.test_observability_switch import _agent_with_row

        agent = _agent_with_row(organization, workspace, enabled=True, api_key="")
        assert "api_key" in self._errors(agent)

    def test_deleted_project_reads_as_off(self, db, organization, workspace):
        from tracer.tests.test_observability_switch import (
            _agent_with_row,
            _delete_project,
            _stored_agent,
        )

        agent = _agent_with_row(organization, workspace, enabled=True, api_key="")
        _delete_project(agent)
        assert "api_key" not in self._errors(_stored_agent(agent))


@pytest.mark.unit
class TestAgentConnectRequestSerializer:
    def _connect(self, **fields):
        from simulate.serializers.requests.agent_connect import (
            AgentConnectRequestSerializer,
        )

        body = {"kind": "github", "repository": "acme/agent", "name": "Support"}
        return AgentConnectRequestSerializer(data={**body, **fields})

    @pytest.mark.parametrize(
        "commit_sha", ["a" * 40, "0123456789ABCDEFabcdef0123456789abcdef01"]
    )
    def test_a_scanned_commit_is_taken(self, commit_sha):
        serializer = self._connect(commit_sha=commit_sha)

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["commit_sha"] == commit_sha

    @pytest.mark.parametrize(
        "commit_sha", ["a" * 39, "a" * 41, "g" * 40, "main", "a" * 7]
    )
    def test_anything_but_a_full_commit_is_refused(self, commit_sha):
        serializer = self._connect(commit_sha=commit_sha)

        assert not serializer.is_valid()
        assert "commit_sha" in serializer.errors

    def test_an_upload_names_no_commit(self):
        from simulate.serializers.requests.agent_connect import (
            AgentConnectRequestSerializer,
        )

        serializer = AgentConnectRequestSerializer(
            data={
                "kind": "archive",
                "archive_artifact_id": str(uuid.uuid4()),
                "name": "Support",
                "commit_sha": "a" * 40,
            }
        )

        assert not serializer.is_valid()
        assert serializer.errors["commit_sha"] == [
            "only a github source names a commit"
        ]

    def _upload(self, **fields):
        from simulate.serializers.requests.agent_connect import (
            AgentConnectRequestSerializer,
        )

        body = {
            "kind": "archive",
            "archive_artifact_id": str(uuid.uuid4()),
            "name": "Support",
        }
        return AgentConnectRequestSerializer(data={**body, **fields})

    @pytest.mark.parametrize("entry", ["src/server.ts", "server.py", "a/b-c/d_e.js"])
    def test_an_upload_takes_the_entry_picked(self, entry):
        serializer = self._upload(entry=entry)

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["entry"] == entry

    def test_a_github_source_takes_the_entry_picked(self):
        serializer = self._connect(subfolder="agents", entry="agents/server.py")

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["entry"] == "agents/server.py"

    @pytest.mark.parametrize(
        "entry",
        [
            "../server.ts",
            "src/../server.ts",
            "/src/server.ts",
            "src/",
            "src//server.ts",
            "./server.ts",
            "src/my server.ts",
            "a" * 513,
        ],
    )
    def test_an_entry_that_is_not_a_relative_file_path_is_refused(self, entry):
        serializer = self._upload(entry=entry)

        assert not serializer.is_valid()
        assert "entry" in serializer.errors

    def test_staged_credential_files_are_accepted(self):
        ref = {
            "manager": "platform-vault",
            "key": "harness-google-adc-1234",
            "version": "1",
            "purpose": "target_provider",
        }
        serializer = self._connect(files=[ref])

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["files"] == [ref]

    def test_required_env_names_drop_reserved_and_invalid_names_and_repeats(self):
        serializer = self._connect(
            required_env_names=[
                "B_KEY",
                "SIMULATOR_TOKEN",
                "1BAD",
                "A_KEY",
                "ALK_RUN_ID",
                "a-b",
                "B_KEY",
            ]
        )

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["required_env_names"] == ["B_KEY", "A_KEY"]

    def test_required_env_names_are_optional(self):
        serializer = self._connect()

        assert serializer.is_valid(), serializer.errors
        assert "required_env_names" not in serializer.validated_data

    def test_too_many_credential_files_are_refused(self):
        ref = {
            "manager": "platform-vault",
            "key": "harness-google-adc-1234",
            "version": "1",
            "purpose": "target_provider",
        }
        serializer = self._connect(files=[ref] * 11)

        assert not serializer.is_valid()
        assert "files" in serializer.errors

    def test_connect_agent_passes_secret_files_to_connect_checked_source(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from simulate.services import agent_connect

        org = SimpleNamespace(id="org-1")
        ws = SimpleNamespace(id="ws-1")
        user = SimpleNamespace(pk="user-1")
        staged = [SimpleNamespace(alias="GOOGLE_APPLICATION_CREDENTIALS_JSON")]
        sentinel = object()

        with (
            patch.object(agent_connect, "_require_reading"),
            patch.object(
                agent_connect,
                "_check_source",
                side_effect=lambda _org, _ws, cleaned: cleaned,
            ),
            patch.object(agent_connect, "_claimed_lookup", return_value=None),
            patch(
                "simulate.services.agent_versions.branch_head_of",
                return_value="a" * 40,
            ),
            patch.object(agent_connect, "uploaded_fingerprint", return_value="fp-1"),
            patch.object(
                agent_connect,
                "connect_checked_source",
                return_value=sentinel,
            ) as mock_checked,
        ):
            result = agent_connect.connect_agent(
                organization=org,
                workspace=ws,
                user=user,
                source={"kind": "github", "repository": "acme/agent"},
                name="Vertex agent",
                env_values={"OPENAI_API_KEY": "sk-test"},
                secret_files=staged,
            )

        assert result is sentinel
        assert mock_checked.call_args.kwargs["secret_files"] == staged

    def test_agent_connect_view_resolves_staged_files(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from rest_framework.test import APIRequestFactory, force_authenticate

        from simulate.views.agent_connect import AgentConnectView

        ref = {
            "manager": "platform-vault",
            "key": "harness-google-adc-1234",
            "version": "1",
            "purpose": "target_provider",
        }
        org = SimpleNamespace(id="org-1")
        ws = SimpleNamespace(id="ws-1")
        user = SimpleNamespace(
            pk="user-1",
            is_authenticated=True,
            organization=org,
            workspace=ws,
            role="admin",
        )
        resolved = [SimpleNamespace(alias="GOOGLE_APPLICATION_CREDENTIALS_JSON")]
        connected = SimpleNamespace(
            definition=SimpleNamespace(id=uuid.uuid4()),
            version=SimpleNamespace(id=uuid.uuid4()),
            created=True,
        )
        raw = APIRequestFactory().post(
            "/simulate/agents/connect/",
            {
                "kind": "github",
                "repository": "acme/agent",
                "name": "Vertex agent",
                "files": [ref],
            },
            format="json",
        )
        force_authenticate(raw, user=user)
        raw.organization = org
        raw.workspace = ws

        with (
            patch(
                "simulate.services.harness_credentials.request_scope",
                return_value=(org, ws),
            ),
            patch(
                "simulate.services.harness_agent_versions.staged_credential_files",
                return_value=resolved,
            ) as mock_staged,
            patch(
                "simulate.services.agent_connect.connect_agent",
                return_value=connected,
            ) as mock_connect,
        ):
            response = AgentConnectView.as_view()(raw)

        assert response.status_code == 201, response.data
        mock_staged.assert_called_once_with(org, [ref], workspace=ws)
        assert mock_connect.call_args.kwargs["secret_files"] == resolved


@pytest.mark.integration
class TestAgentVersionSource:
    def test_an_upload_version_shows_its_artifact(
        self, db, settings, organization, workspace
    ):
        from simulate.models import AgentDefinition
        from simulate.serializers.response.agent_version import (
            AgentVersionResponseSerializer,
        )
        from simulate.services.harness_agent_versions import create_agent_version

        settings.HARNESS_VERSIONING_ENABLED = True
        artifact = str(uuid.uuid4())
        agent = AgentDefinition.objects.create(
            agent_name="Uploaded agent",
            agent_type="text",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = create_agent_version(
            agent,
            parent=None,
            env=None,
            source={"kind": "archive", "archive_artifact_id": artifact},
            agent_payload={"connector": "auto", "config": {}},
            trigger="connect",
        )

        data = AgentVersionResponseSerializer(version).data

        assert data["source"] == {"kind": "archive", "archive_artifact_id": artifact}


@pytest.mark.unit
class TestAgentTracingSetupUnit:
    def test_instrumentor_packages_for_setup_maps_and_deduplicates(self):
        from types import SimpleNamespace

        from simulate.services.agent_tracing_pr import instrumentor_packages_for_setup

        setup = SimpleNamespace(
            model_provider="anthropic",
            raw_setup={"framework": {"name": "langgraph", "label": None}},
        )
        assert instrumentor_packages_for_setup(setup) == [
            "traceAI-langchain",
            "traceAI-anthropic",
        ]

        other_setup = SimpleNamespace(
            model_provider="openai",
            raw_setup={"framework": {"name": "other", "label": "Agno"}},
        )
        assert instrumentor_packages_for_setup(other_setup) == [
            "traceAI-agno",
            "traceAI-openai",
        ]

        dup_setup = SimpleNamespace(
            model_provider="litellm",
            raw_setup={"framework": {"name": "other", "label": "litellm"}},
        )
        assert instrumentor_packages_for_setup(dup_setup) == ["traceAI-litellm"]

        claude_setup = SimpleNamespace(
            model_provider="anthropic",
            raw_setup={"framework": {"name": "claude_agent_sdk", "label": None}},
        )
        assert instrumentor_packages_for_setup(claude_setup) == [
            "traceAI-claude-agent-sdk",
            "traceAI-anthropic",
        ]

        assert instrumentor_packages_for_setup(None) == []

    def test_entry_language_strips_symbol_suffix(self):
        from simulate.services.agent_tracing_pr import _entry_language

        assert _entry_language("src/main.py:app") == "python"
        assert _entry_language("src/server.ts:handler") == "node"

    def test_agent_tracing_setup_serializer_accepts_null_entry(self):
        from simulate.serializers.response.agent_definition import (
            AgentTracingSetupSerializer,
        )

        payload = {
            "entry": None,
            "instrumentor_packages": ["traceAI-openai"],
            "github_write_access": False,
            "github_app_configured": False,
        }
        assert AgentTracingSetupSerializer(payload).data == payload


@pytest.mark.unit
class TestAgentWebsocketUrlSchemeValidation:
    """Validate allowed URL schemes for websocket_url across create, edit, and model serializers."""

    @pytest.mark.parametrize(
        "bad_url",
        [
            "ftp://agent.example.com/chat",
            "ftps://agent.example.com/chat",
            "file:///etc/passwd",
            "gopher://agent.example.com/chat",
            "javascript:alert(1)",
        ],
    )
    def test_rejects_disallowed_schemes_on_create_edit_and_model(self, bad_url):
        from simulate.serializers.agent_definition import AgentDefinitionSerializer

        create_serializer = AgentDefinitionCreateRequestSerializer(
            data={
                "agent_name": "Chat Agent",
                "agent_type": "text",
                "provider": "others",
                "description": "Helpful assistant.",
                "commit_message": "Initial version",
                "websocket_url": bad_url,
            }
        )
        assert not create_serializer.is_valid()
        assert "websocket_url" in create_serializer.errors

        edit_serializer = AgentDefinitionEditRequestSerializer(
            data={"websocket_url": bad_url}
        )
        assert not edit_serializer.is_valid()
        assert "websocket_url" in edit_serializer.errors

        model_serializer = AgentDefinitionSerializer(
            data={
                "agent_name": "Chat Agent",
                "agent_type": "text",
                "provider": "others",
                "websocket_url": bad_url,
            }
        )
        assert not model_serializer.is_valid()
        assert "websocket_url" in model_serializer.errors

    @pytest.mark.parametrize(
        ("url", "chat_transport"),
        [
            ("http://agent.example.com/chat", None),
            ("https://agent.example.com/chat", None),
            ("ws://agent.example.com/ws", {"transport": "websocket"}),
            ("wss://agent.example.com/ws", {"transport": "websocket"}),
        ],
    )
    def test_allows_http_and_websocket_schemes_on_create_and_edit(
        self, url, chat_transport
    ):
        create_payload = {
            "agent_name": "Chat Agent",
            "agent_type": "text",
            "provider": "others",
            "description": "Helpful assistant.",
            "commit_message": "Initial version",
            "websocket_url": url,
        }
        if chat_transport is not None:
            create_payload["chat_transport"] = chat_transport
        create_serializer = AgentDefinitionCreateRequestSerializer(data=create_payload)
        assert create_serializer.is_valid(), create_serializer.errors

        edit_serializer = AgentDefinitionEditRequestSerializer(
            data={"websocket_url": url}
        )
        assert edit_serializer.is_valid(), edit_serializer.errors

    @pytest.mark.parametrize("empty_value", ["", None])
    def test_edit_allows_blank_and_null_websocket_url(self, empty_value):
        edit_serializer = AgentDefinitionEditRequestSerializer(
            data={"websocket_url": empty_value}
        )
        assert edit_serializer.is_valid(), edit_serializer.errors

    def test_mask_websocket_url_masks_unreadable_url_without_raising(self):
        from simulate.services.agent_definition import MASKED_VALUE, mask_websocket_url

        unreadable = "https://user:secret@[::1/v1/chat/completions?token=abc"
        masked = mask_websocket_url(unreadable)
        assert masked == MASKED_VALUE
        assert "secret" not in masked
        assert "abc" not in masked

    @pytest.mark.parametrize(
        ("stored_url", "valid_url", "invalid_url"),
        [
            (
                "https://[::1/v1/chat/completions",
                "https://elsewhere.example.test/v1/chat/completions",
                "wss://elsewhere.example.test/chat",
            ),
            (
                "wss://[::1/chat",
                "wss://elsewhere.example.test/chat",
                "https://elsewhere.example.test/chat",
            ),
        ],
    )
    def test_edit_change_validation_handles_unreadable_stored_websocket_url(
        self, stored_url, valid_url, invalid_url
    ):
        from types import SimpleNamespace

        from rest_framework import serializers as drf_serializers

        from simulate.serializers.requests.agent_definition import (
            validate_agent_edit_changes,
        )
        from simulate.services.agent_definition import MASKED_VALUE

        agent = SimpleNamespace(
            provider="others",
            agent_type="text",
            websocket_url=stored_url,
            active_version=None,
            latest_version=None,
        )

        validate_agent_edit_changes(agent, {"websocket_url": valid_url})

        with pytest.raises(drf_serializers.ValidationError) as exc:
            validate_agent_edit_changes(agent, {"websocket_url": invalid_url})
        assert "websocket_url" in exc.value.detail

        if stored_url.startswith("wss://"):
            with pytest.raises(drf_serializers.ValidationError) as masked_exc:
                validate_agent_edit_changes(agent, {"websocket_url": MASKED_VALUE})
            assert "websocket_url" in masked_exc.value.detail
