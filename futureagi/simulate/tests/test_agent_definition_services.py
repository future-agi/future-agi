"""
Unit tests for AgentDefinition service layer functions.

Tests cover:
- sync_provider_credentials: creation, update, legacy adoption, provider routing
- resolve_api_key_for_version: version creds, legacy fallback, None version
- is_masked: various masking patterns
"""

from unittest.mock import patch

import pytest

from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_definition import (
    is_masked,
    resolve_api_key_for_version,
    resolve_stored_api_key,
    sync_provider_credentials,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Test Service Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        description="Test agent for service tests",
        provider="vapi",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def agent_version(db, agent_definition):
    return agent_definition.create_version(
        description="Initial version",
        commit_message="First version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )


# ============================================================================
# Tests for is_masked()
# ============================================================================


class TestIsMasked:
    def test_masked_value(self):
        assert is_masked("********") is True

    def test_short_masked(self):
        assert is_masked("****") is True

    def test_elided_format(self):
        assert is_masked("abcd...efgh") is True

    def test_empty_string(self):
        assert is_masked("") is False

    def test_none(self):
        assert is_masked(None) is False

    def test_real_api_key(self):
        assert is_masked("sk-real-key-12345") is False

    def test_random_string(self):
        assert is_masked("hello world") is False


# ============================================================================
# Tests for sync_provider_credentials()
# ============================================================================


def test_provider_keys_are_left_out_of_the_input_repr():
    text = repr(
        ProviderCredentialsInput(
            provider="livekit",
            api_key="val-api-key",
            livekit_url="wss://lk.example.test",
            livekit_api_key="val-lk-key",
            livekit_api_secret="val-lk-secret",
        )
    )

    assert "livekit" in text
    for value in ("val-api-key", "val-lk-key", "val-lk-secret"):
        assert value not in text


class TestSyncProviderCredentials:
    def test_snapshot_failure_rolls_back_the_key_edit(self, agent_version, monkeypatch):
        row = ProviderCredentials.objects.create(
            agent_version=agent_version, provider_type="vapi", api_key="original"
        )
        original_snapshot = agent_version.configuration_snapshot.copy()
        save = AgentVersion.save

        def fail_snapshot(instance, *args, **kwargs):
            if "configuration_snapshot" in kwargs.get("update_fields", ()):
                raise RuntimeError("snapshot not saved")
            return save(instance, *args, **kwargs)

        monkeypatch.setattr(AgentVersion, "save", fail_snapshot)
        with pytest.raises(RuntimeError, match="snapshot not saved"):
            sync_provider_credentials(
                agent_version,
                ProviderCredentialsInput(
                    provider="vapi", api_key="replacement", assistant_id="new-assistant"
                ),
            )
        row.refresh_from_db()
        agent_version.refresh_from_db()
        assert (row.get_api_key(), row.assistant_id) == ("original", "")
        assert agent_version.configuration_snapshot == original_snapshot

    def test_assistant_only_edit_merges_into_current_snapshot(self, agent_version):
        snapshot = {"provider": "vapi", "description": "changed after the first read"}
        AgentVersion.objects.filter(pk=agent_version.pk).update(
            configuration_snapshot=snapshot
        )
        sync_provider_credentials(
            agent_version, ProviderCredentialsInput(provider="vapi", assistant_id=None)
        )
        agent_version.refresh_from_db()
        assert agent_version.configuration_snapshot == {**snapshot, "assistant_id": ""}
        assert not ProviderCredentials.objects.filter(
            agent_version=agent_version
        ).exists()

    def test_creates_vapi_credentials(self, agent_version):
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="vapi",
                api_key="sk-vapi-key",
                assistant_id="asst_vapi",
                provider_was_provided=True,
            ),
        )
        creds = ProviderCredentials.objects.get(agent_version=agent_version)
        assert creds.provider_type == ProviderCredentials.ProviderType.VAPI
        assert creds.get_api_key() == "sk-vapi-key"
        assert creds.assistant_id == "asst_vapi"

    def test_creates_retell_credentials(self, agent_version):
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="retell",
                api_key="sk-retell-key",
                assistant_id="asst_retell",
                provider_was_provided=True,
            ),
        )
        creds = ProviderCredentials.objects.get(agent_version=agent_version)
        assert creds.provider_type == ProviderCredentials.ProviderType.RETELL
        assert creds.get_api_key() == "sk-retell-key"
        assert creds.assistant_id == "asst_retell"
        agent_version.refresh_from_db()
        assert agent_version.configuration_snapshot["provider"] == "retell"
        assert agent_version.configuration_snapshot["assistant_id"] == "asst_retell"

    def test_creates_livekit_credentials(self, agent_version):
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="livekit",
                livekit_api_key="lk-api-key",
                livekit_api_secret="lk-secret",
                livekit_url="https://livekit.example.com",
                livekit_agent_name="test-agent",
                livekit_config_json={"setting": "value"},
                livekit_max_concurrency=10,
                provider_was_provided=True,
            ),
        )
        creds = ProviderCredentials.objects.get(agent_version=agent_version)
        assert creds.provider_type == ProviderCredentials.ProviderType.LIVEKIT
        assert creds.get_api_key() == "lk-api-key"
        assert creds.server_url == "https://livekit.example.com"
        assert creds.agent_name == "test-agent"
        assert creds.max_concurrency == 10

    def test_creates_vapi_credentials_with_concurrency(self, agent_version):
        # Concurrency is generic across providers: a vapi target persists the
        # submitted max_concurrency the same way livekit does (previously the
        # vapi/retell branches discarded it).
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="vapi",
                api_key="sk-vapi-key",
                assistant_id="asst_vapi",
                livekit_max_concurrency=3,
                provider_was_provided=True,
            ),
        )
        creds = ProviderCredentials.objects.get(agent_version=agent_version)
        assert creds.provider_type == ProviderCredentials.ProviderType.VAPI
        assert creds.max_concurrency == 3

    def test_creates_retell_credentials_with_concurrency(self, agent_version):
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="retell",
                api_key="sk-retell-key",
                assistant_id="asst_retell",
                livekit_max_concurrency=4,
                provider_was_provided=True,
            ),
        )
        creds = ProviderCredentials.objects.get(agent_version=agent_version)
        assert creds.provider_type == ProviderCredentials.ProviderType.RETELL
        assert creds.max_concurrency == 4

    def test_updates_existing_credentials(self, agent_version):
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="vapi",
                api_key="original-key",
                assistant_id="asst_original",
                provider_was_provided=True,
            ),
        )
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="vapi",
                api_key="updated-key",
                assistant_id="asst_updated",
                provider_was_provided=True,
            ),
        )
        creds = ProviderCredentials.objects.get(agent_version=agent_version)
        assert creds.get_api_key() == "updated-key"
        assert creds.assistant_id == "asst_updated"
        assert (
            ProviderCredentials.objects.filter(agent_version=agent_version).count() == 1
        )

    def test_switches_provider_clears_old_secrets(self, agent_version):
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="vapi",
                api_key="sk-vapi-key",
                provider_was_provided=True,
            ),
        )
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="livekit",
                livekit_api_key="lk-new-key",
                livekit_api_secret="lk-new-secret",
                livekit_url="https://new.example.com",
                livekit_agent_name="new-agent",
                provider_was_provided=True,
            ),
        )
        creds = ProviderCredentials.objects.get(agent_version=agent_version)
        assert creds.provider_type == ProviderCredentials.ProviderType.LIVEKIT
        assert creds.server_url == "https://new.example.com"

    def test_masked_key_does_not_overwrite(self, agent_version):
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="vapi",
                api_key="sk-preserved-key",
                provider_was_provided=True,
            ),
        )
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="vapi",
                api_key="********",
                provider_was_provided=True,
            ),
        )
        creds = ProviderCredentials.objects.get(agent_version=agent_version)
        assert creds.get_api_key() == "sk-preserved-key"

    def test_noop_when_no_credential_fields(self, agent_version):
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="vapi",
                provider_was_provided=False,
            ),
        )
        assert not ProviderCredentials.objects.filter(
            agent_version=agent_version
        ).exists()

    def test_adopts_legacy_credentials(self, agent_version):
        agent = agent_version.agent_definition
        ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-legacy-key",
            assistant_id="asst_legacy",
        )
        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="vapi",
                provider_was_provided=False,
            ),
        )
        legacy = ProviderCredentials.objects.get(agent_version=agent_version)
        assert legacy.agent_definition is None
        assert legacy.get_api_key() == "sk-legacy-key"


# ============================================================================
# Tests for resolve_api_key_for_version()
# ============================================================================


class TestResolveApiKeyForVersion:
    def test_returns_none_for_no_version(self):
        assert resolve_api_key_for_version(None) is None

    def test_returns_none_when_no_credentials(self, agent_version):
        assert resolve_api_key_for_version(agent_version) is None

    def test_returns_key_from_direct_credentials(self, agent_version):
        ProviderCredentials.objects.create(
            agent_version=agent_version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-direct-key",
        )
        assert resolve_api_key_for_version(agent_version) == "sk-direct-key"

    def test_falls_back_to_legacy_credentials(self, agent_version):
        agent = agent_version.agent_definition
        ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-legacy-fallback-key",
        )
        assert resolve_api_key_for_version(agent_version) == "sk-legacy-fallback-key"


# ============================================================================
# Tests for resolve_stored_api_key()
# ============================================================================


class TestResolveStoredApiKey:
    @pytest.mark.parametrize(
        "path",
        [
            "/tracer/observability-provider/verify_api_key/",
            "/tracer/observability-provider/verify_assistant_id/",
            "/simulate/api/agent-definition-operations/fetch_assistant_from_provider/",
        ],
    )
    def test_mask_cannot_move_between_providers(self, agent_version, auth_client, path):
        row = ProviderCredentials.objects.create(
            agent_version=agent_version, provider_type="vapi", api_key="test-saved-key"
        )
        payload = {
            "agent_id": str(agent_version.agent_definition_id),
            "provider": "bland",
            "api_key": row.get_masked_api_key(),
        }
        if not path.endswith("/verify_api_key/"):
            payload["assistant_id"] = "test-pathway"
        with patch("requests.get") as upstream:
            response = auth_client.post(path, payload, format="json")
        assert response.status_code == 400
        upstream.assert_not_called()

    @pytest.mark.parametrize(
        ("authored", "source", "expected"),
        [
            ("bland", "version", True),
            (None, "version", False),
            ("bland", "matching-assistant", True),
            ("bland", "other-assistant", False),
            ("bland", "vapi-owner", False),
            ("bland", "bland-owner", True),
            ("bland", "retell-row", False),
        ],
    )
    def test_bland_mask_checks_key_origin(
        self, agent_definition, agent_version, auth_client, authored, source, expected
    ):
        # The editable provider alone cannot identify a vapi-encoded key.
        agent_definition.provider = "bland"
        agent_definition.save(update_fields=["provider"])
        agent_version.configuration_snapshot = {
            "provider": authored,
            "assistant_id": "test-pathway",
        }
        agent_version.save(update_fields=["configuration_snapshot"])
        owner = agent_version if source == "version" else None
        if source in ("vapi-owner", "bland-owner"):
            owner = agent_definition.create_version(
                description="Other", commit_message="Other"
            )
            owner.configuration_snapshot = {"provider": source.removesuffix("-owner")}
            owner.save(update_fields=["configuration_snapshot"])
        row = ProviderCredentials.objects.create(
            agent_definition=agent_definition if source != "version" else None,
            agent_version=owner,
            provider_type="retell" if source == "retell-row" else "vapi",
            assistant_id="other" if source == "other-assistant" else "test-pathway",
            api_key="test-saved-key",
        )
        with patch("requests.get") as upstream:
            upstream.return_value.status_code = 200
            response = auth_client.post(
                "/tracer/observability-provider/verify_api_key/",
                {
                    "agent_id": str(agent_definition.id),
                    "provider": "bland",
                    "api_key": row.get_masked_api_key(),
                },
                format="json",
            )
        if expected:
            assert response.status_code == 200
            headers = upstream.call_args.kwargs["headers"]
            assert headers["authorization"] == "test-saved-key"
        else:
            assert response.status_code == 400
            upstream.assert_not_called()

    def test_returns_none_for_none_org(self):
        assert resolve_stored_api_key(organization=None, provider="vapi") is None

    def test_returns_none_when_agent_not_found(self, organization):
        assert (
            resolve_stored_api_key(
                organization=organization,
                provider="vapi",
                agent_id="00000000-0000-0000-0000-000000000000",
            )
            is None
        )

    def test_returns_key_when_no_masked_value(self, organization, agent_definition):
        version = agent_definition.create_version(
            description="v1",
            commit_message="v1",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-real-key-12345",
        )
        key = resolve_stored_api_key(
            organization=organization,
            provider="vapi",
            agent_id=str(agent_definition.id),
        )
        assert key == "sk-real-key-12345"

    def test_returns_key_when_masked_value_matches(
        self, organization, agent_definition
    ):
        version = agent_definition.create_version(
            description="v1",
            commit_message="v1",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-real-key-12345",
        )
        key = resolve_stored_api_key(
            organization=organization,
            provider="vapi",
            agent_id=str(agent_definition.id),
            masked_value="sk-r...2345",
        )
        assert key == "sk-real-key-12345"

    def test_returns_none_when_masked_value_mismatches(
        self, organization, agent_definition
    ):
        version = agent_definition.create_version(
            description="v1",
            commit_message="v1",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="sk-real-key-12345",
        )
        key = resolve_stored_api_key(
            organization=organization,
            provider="vapi",
            agent_id=str(agent_definition.id),
            masked_value="sk-r...9999",
        )
        assert key is None

    def test_returns_none_when_no_key_and_masked_value_provided(
        self, organization, agent_definition
    ):
        agent_definition.create_version(
            description="v1",
            commit_message="v1",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
        key = resolve_stored_api_key(
            organization=organization,
            provider="vapi",
            agent_id=str(agent_definition.id),
            masked_value="sk-r...2345",
        )
        assert key is None


# ============================================================================
# Tests for AgentVersionResponseSerializer LiveKit credential surfacing
# ============================================================================


@pytest.mark.integration
class TestAgentVersionResponseLiveKitCreds:
    """The edit form reads LiveKit creds from the version-detail snapshot.

    ``create_snapshot`` deliberately omits secrets, so the serializer surfaces
    display-only masked values without persisting them.
    """

    def test_livekit_creds_surfaced_masked_in_snapshot(self, agent_version):
        from simulate.serializers.response.agent_version import (
            AgentVersionResponseSerializer,
        )

        sync_provider_credentials(
            agent_version,
            ProviderCredentialsInput(
                provider="livekit",
                livekit_api_key="APIabcdef123456",
                livekit_api_secret="lk-secret-value",
                livekit_url="https://livekit.example.com",
                livekit_agent_name="test-agent",
            ),
        )
        # The create/edit views re-snapshot after credentials sync so the
        # non-secret LiveKit fields land in the snapshot.
        agent_version.configuration_snapshot = agent_version.create_snapshot(
            commit_message=""
        )
        agent_version.save(update_fields=["configuration_snapshot"])

        data = AgentVersionResponseSerializer(agent_version).data
        snapshot = data["configuration_snapshot"]

        assert snapshot["livekit_url"] == "https://livekit.example.com"
        assert snapshot["livekit_agent_name"] == "test-agent"
        # Key is masked, secret is the "********" sentinel — never plaintext.
        assert snapshot["livekit_api_key"] not in ("", "APIabcdef123456")
        assert is_masked(snapshot["livekit_api_key"])
        assert snapshot["livekit_api_secret"] == "********"
        # The persisted snapshot must stay free of secrets (refactor invariant).
        agent_version.refresh_from_db()
        assert "livekit_api_key" not in agent_version.configuration_snapshot
        assert "livekit_api_secret" not in agent_version.configuration_snapshot
