"""Tests ensuring client-supplied ``enc::`` values are never trusted as ciphertext."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status

from agentcc.services.credential_manager import (
    ENCRYPTED_PREFIX,
    STORED_PREFIX_ERROR,
    StoredCiphertext,
    decrypt_token,
    encrypt_token,
    has_encrypted_prefix,
    mask_key,
    reject_encrypted_prefix,
)
from simulate.credential_validation import (
    check_credential_values,
    check_variable_values,
)
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
    HostedHarnessSecret,
    ProviderCredentials,
    RlSession,
)
from simulate.serializers.agent_definition import (
    AgentDefinitionOperationSerializer,
    AgentDefinitionSerializer,
    AgentDefinitionUpdateSerializer,
)
from simulate.serializers.harness_release import HarnessReleaseAgentRequestSerializer
from simulate.serializers.requests.test_execution import CallExecutionRerunSerializer
from simulate.serializers.rl_evaluations import RlEvaluationPolicySerializer
from simulate.serializers.rl_runs import RlPolicySerializer
from simulate.services.agent_definition import sync_provider_credentials
from simulate.services.harness_credentials import mint_secret_refs
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.tests.test_harness_provider import _v1_payload
from simulate.tests.test_provider_sync import GET, VAPI, provider_answer

pytestmark = pytest.mark.django_db

OTHER_ORG_SECRET = "sk-other-tenant-secret-99887766"
CREATE_AGENT_URL = "/simulate/agent-definitions/create/"
FETCH_ASSISTANT_URL = (
    "/simulate/api/agent-definition-operations/fetch_assistant_from_provider/"
)
HARNESS_JOBS_URL = "/simulate/api/harness-jobs/"
HARNESS_SECRET_VALUES_URL = "/simulate/api/harness-jobs/secret-values/"


def _other_org_ciphertext() -> str:
    """Produce a valid stored ciphertext belonging to another organization."""
    token = encrypt_token(OTHER_ORG_SECRET)
    assert token.startswith(ENCRYPTED_PREFIX)
    assert type(token) is str
    return token


def _assert_fixed_prefix_error(response_text: str, submitted: str) -> None:
    assert STORED_PREFIX_ERROR in response_text
    assert submitted not in response_text
    assert OTHER_ORG_SECRET not in response_text


def _livekit_create_payload(name: str, **overrides) -> dict:
    return {
        "agent_type": "voice",
        "agent_name": name,
        "provider": "livekit_bridge",
        "languages": ["en"],
        "commit_message": "Initial version",
        "inbound": True,
        "target_speaks_first": True,
        "description": "Greet callers.",
        "livekit_agent_name": "front-desk",
        "livekit_url": "wss://lk.example.com",
        "livekit_api_key": "APIlivekit-valid-key-1234",
        "livekit_api_secret": "livekit-valid-secret-5678",
        "livekit_config_json": {},
        "livekit_max_concurrency": 5,
        **overrides,
    }


def _vapi_create_payload(name: str, **overrides) -> dict:
    return {
        "agent_name": name,
        "agent_type": "voice",
        "provider": "vapi",
        "contact_number": "+14155550199",
        "inbound": True,
        "commit_message": "Initial version",
        "languages": ["en"],
        "description": "Voice assistant",
        "api_key": "sk-vapi-valid-key-123456",
        "assistant_id": "asst_valid_1",
        "authentication_method": "api_key",
        **overrides,
    }


@pytest.fixture
def voice_agent_with_version(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Existing Voice Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+14155550199",
        inbound=True,
        description="Existing voice agent",
        provider="vapi",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(
        description="Initial version",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    return agent, version


class TestTokenAndHelperLayer:
    def test_encrypt_token_always_wraps_enc_prefixed_input(self):
        other_blob = _other_org_ciphertext()

        wrapped = encrypt_token(other_blob)

        assert wrapped.startswith(ENCRYPTED_PREFIX)
        assert wrapped != other_blob
        assert decrypt_token(wrapped) == other_blob
        assert decrypt_token(wrapped) != OTHER_ORG_SECRET

    def test_encrypt_token_round_trips_normal_plaintext(self):
        plain = "sk-normal-api-key-1234"
        encrypted = encrypt_token(plain)

        assert encrypted.startswith(ENCRYPTED_PREFIX)
        assert plain not in encrypted
        assert decrypt_token(encrypted) == plain
        assert encrypt_token("") == ""

    def test_prefix_helpers_detect_and_reject_stored_prefix(self):
        other_blob = _other_org_ciphertext()

        assert has_encrypted_prefix(other_blob) is True
        assert has_encrypted_prefix(f"  {other_blob}") is True
        assert has_encrypted_prefix("sk-normal-1234") is False
        assert has_encrypted_prefix("") is False
        assert has_encrypted_prefix(None) is False

        with pytest.raises(ValueError, match=STORED_PREFIX_ERROR):
            reject_encrypted_prefix(other_blob)
        reject_encrypted_prefix("sk-normal-1234")


@pytest.mark.integration
@pytest.mark.api
class TestAgentHttpEndpointsRejectStoredPrefix:
    @pytest.mark.parametrize("leading", ["", "  "])
    def test_create_vapi_agent_rejects_enc_api_key(self, auth_client, leading):
        submitted = f"{leading}{_other_org_ciphertext()}"
        before_agents = AgentDefinition.no_workspace_objects.count()
        before_creds = ProviderCredentials.no_workspace_objects.count()

        response = auth_client.post(
            CREATE_AGENT_URL,
            _vapi_create_payload("Rejected Vapi Agent", api_key=submitted),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_fixed_prefix_error(response.content.decode(), submitted.strip())
        assert AgentDefinition.no_workspace_objects.count() == before_agents
        assert ProviderCredentials.no_workspace_objects.count() == before_creds

    @pytest.mark.parametrize("field", ["livekit_api_key", "livekit_api_secret"])
    def test_create_livekit_agent_rejects_enc_fields(self, auth_client, field):
        other_blob = _other_org_ciphertext()
        before_agents = AgentDefinition.no_workspace_objects.count()
        before_creds = ProviderCredentials.no_workspace_objects.count()

        response = auth_client.post(
            CREATE_AGENT_URL,
            _livekit_create_payload("Rejected LiveKit Agent", **{field: other_blob}),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_fixed_prefix_error(response.content.decode(), other_blob)
        assert AgentDefinition.no_workspace_objects.count() == before_agents
        assert ProviderCredentials.no_workspace_objects.count() == before_creds

    def test_create_livekit_agent_stores_normal_secrets_encrypted(self, auth_client):
        raw_key = "APIlivekit-plain-key-9999"
        raw_secret = "livekit-plain-secret-8888"

        response = auth_client.post(
            CREATE_AGENT_URL,
            _livekit_create_payload(
                "Valid LiveKit Agent",
                livekit_api_key=raw_key,
                livekit_api_secret=raw_secret,
            ),
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        agent_id = response.json()["agent"]["id"]
        agent = AgentDefinition.no_workspace_objects.get(id=agent_id)
        creds = agent.latest_version.credentials
        assert creds.api_key.startswith(ENCRYPTED_PREFIX)
        assert creds.api_secret.startswith(ENCRYPTED_PREFIX)
        assert raw_key not in creds.api_key
        assert raw_secret not in creds.api_secret
        assert creds.get_api_key() == raw_key
        assert creds.get_api_secret() == raw_secret

    @pytest.mark.parametrize(
        "field", ["api_key", "livekit_api_key", "livekit_api_secret"]
    )
    def test_edit_agent_rejects_enc_and_preserves_existing_secret(
        self, auth_client, field
    ):
        raw_api_key = "sk-vapi-existing-secret-112233"
        with patch(GET, return_value=provider_answer(200, VAPI)):
            created = auth_client.post(
                CREATE_AGENT_URL,
                _vapi_create_payload("Edit Target Bot", api_key=raw_api_key),
                format="json",
            )
        assert created.status_code == status.HTTP_201_CREATED, created.content
        agent_id = created.json()["agent"]["id"]
        masked_api_key = created.json()["agent"]["api_key"]
        other_blob = _other_org_ciphertext()

        rejected = auth_client.put(
            f"/simulate/agent-definitions/{agent_id}/edit/",
            {field: other_blob},
            format="json",
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        _assert_fixed_prefix_error(rejected.content.decode(), other_blob)

        preserved = auth_client.put(
            f"/simulate/agent-definitions/{agent_id}/edit/",
            {
                "description": "Updated description without key rotation",
                "api_key": masked_api_key,
            },
            format="json",
        )
        assert preserved.status_code == status.HTTP_200_OK, preserved.content
        agent = AgentDefinition.no_workspace_objects.get(id=agent_id)
        assert agent.latest_version.credentials.get_api_key() == raw_api_key

    @pytest.mark.parametrize(
        "field", ["api_key", "livekit_api_key", "livekit_api_secret"]
    )
    def test_create_version_rejects_enc_and_preserves_masked_copy(
        self, auth_client, voice_agent_with_version, field
    ):
        agent, version = voice_agent_with_version
        raw_key = "APIlivekit-version-key-4455"
        raw_secret = "livekit-version-secret-6677"
        sync_provider_credentials(
            version,
            ProviderCredentialsInput(
                provider="livekit",
                livekit_api_key=raw_key,
                livekit_api_secret=raw_secret,
                livekit_url="https://lk.example.com",
                livekit_agent_name="desk-1",
                provider_was_provided=True,
            ),
        )
        other_blob = _other_org_ciphertext()

        rejected = auth_client.post(
            f"/simulate/agent-definitions/{agent.id}/versions/create/",
            {"commit_message": "Bad key", field: other_blob},
            format="json",
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        _assert_fixed_prefix_error(rejected.content.decode(), other_blob)
        assert agent.version_count == 1

        copied = auth_client.post(
            f"/simulate/agent-definitions/{agent.id}/versions/create/",
            {
                "commit_message": "Keep stored LiveKit credentials",
                "provider": "livekit",
                "livekit_url": "https://lk.example.com",
                "livekit_agent_name": "desk-1",
                "livekit_api_key": mask_key(raw_key),
                "livekit_api_secret": "********",
            },
            format="json",
        )
        assert copied.status_code == status.HTTP_201_CREATED, copied.content
        latest = agent.latest_version
        assert latest.id != version.id
        assert latest.credentials.get_api_key() == raw_key
        assert latest.credentials.get_api_secret() == raw_secret

    def test_fetch_assistant_rejects_enc_api_key(self, auth_client):
        other_blob = _other_org_ciphertext()
        with (
            patch("tfc.ee_gating.check_ee_feature", return_value=None),
            patch("simulate.views.agent_definition.VapiService") as mock_vapi,
        ):
            response = auth_client.post(
                FETCH_ASSISTANT_URL,
                {
                    "assistant_id": "asst_123",
                    "api_key": other_blob,
                    "provider": "vapi",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_fixed_prefix_error(response.content.decode(), other_blob)
        mock_vapi.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestHarnessHttpEndpointsAndMintSecretRefs:
    def test_harness_job_create_rejects_enc_credential_values(
        self, auth_client, workspace
    ):
        other_blob = _other_org_ciphertext()
        payload = _v1_payload(scenario_count=1)
        payload["credential_values"] = {"OPENAI_API_KEY": other_blob}

        response = auth_client.post(
            HARNESS_JOBS_URL,
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_fixed_prefix_error(response.content.decode(), other_blob)
        assert HostedHarnessJob.no_workspace_objects.count() == 0
        assert HostedHarnessSecret.no_workspace_objects.count() == 0

    def test_harness_job_create_rejects_enc_source_environment_values(
        self, auth_client, workspace
    ):
        other_blob = _other_org_ciphertext()
        payload = _v1_payload(scenario_count=1)
        payload["source"] = {
            **payload["source"],
            "environment_values": {"OPENAI_API_KEY": other_blob},
        }

        response = auth_client.post(
            HARNESS_JOBS_URL,
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_fixed_prefix_error(response.content.decode(), other_blob)
        assert HostedHarnessJob.no_workspace_objects.count() == 0
        assert HostedHarnessSecret.no_workspace_objects.count() == 0

    def test_harness_secret_values_endpoint_rejects_enc_value(self, auth_client):
        other_blob = _other_org_ciphertext()

        response = auth_client.post(
            HARNESS_SECRET_VALUES_URL,
            {
                "environment_id": str(uuid.uuid4()),
                "environment_values": {"OPENAI_API_KEY": other_blob},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_fixed_prefix_error(response.content.decode(), other_blob)
        assert HostedHarnessSecret.no_workspace_objects.count() == 0

    def test_mint_secret_refs_rejects_enc_atomically_and_stores_normal(
        self, organization
    ):
        other_blob = _other_org_ciphertext()
        created: list[str] = []

        with pytest.raises(ValueError, match=STORED_PREFIX_ERROR) as exc_info:
            mint_secret_refs(
                organization,
                {
                    "FIRST_VALID_KEY": "sk-normal-first",
                    "SECOND_STOLEN_KEY": other_blob,
                },
                created=created,
            )

        assert other_blob not in str(exc_info.value)
        assert OTHER_ORG_SECRET not in str(exc_info.value)
        assert created == []
        assert HostedHarnessSecret.no_workspace_objects.count() == 0

        refs = mint_secret_refs(
            organization,
            {"OPENAI_API_KEY": "sk-normal-minted-value"},
            created=created,
        )
        assert len(created) == 1
        secret = HostedHarnessSecret.no_workspace_objects.get(
            organization=organization,
            name=refs["OPENAI_API_KEY"]["key"],
        )
        assert secret.encrypted_value.startswith(ENCRYPTED_PREFIX)
        assert "sk-normal-minted-value" not in secret.encrypted_value
        assert secret.get_value() == "sk-normal-minted-value"


class TestModelSaveDefenseInDepth:
    def test_provider_credentials_encrypts_raw_enc_and_preserves_loaded_copy(
        self, voice_agent_with_version
    ):
        agent, first_version = voice_agent_with_version
        other_blob = _other_org_ciphertext()

        raw_row = ProviderCredentials.objects.create(
            agent_version=first_version,
            provider_type=ProviderCredentials.ProviderType.LIVEKIT,
            api_key=other_blob,
            api_secret=other_blob,
            server_url="wss://lk.example.com",
        )
        raw_row.refresh_from_db()
        assert raw_row.api_key != other_blob
        assert raw_row.api_secret != other_blob
        assert isinstance(raw_row.api_key, StoredCiphertext)
        assert raw_row.get_api_key() == other_blob
        assert raw_row.get_api_secret() == other_blob
        assert raw_row.get_api_key() != OTHER_ORG_SECRET

        second_version = agent.create_version(
            description="v2",
            commit_message="v2",
            status=AgentVersion.StatusChoices.DRAFT,
        )
        normal_row = ProviderCredentials.objects.create(
            agent_version=second_version,
            provider_type=ProviderCredentials.ProviderType.LIVEKIT,
            api_key="sk-normal-key",
            api_secret="sk-normal-secret",
            server_url="wss://lk.example.com",
        )
        stored_key = str(normal_row.api_key)
        stored_secret = str(normal_row.api_secret)

        loaded = ProviderCredentials.objects.get(pk=normal_row.pk)
        loaded.assistant_id = "updated-asst"
        loaded.save()
        loaded.refresh_from_db()
        assert str(loaded.api_key) == stored_key
        assert str(loaded.api_secret) == stored_secret
        assert loaded.get_api_key() == "sk-normal-key"
        assert loaded.get_api_secret() == "sk-normal-secret"

        deferred = ProviderCredentials.objects.only("id", "assistant_id").get(
            pk=normal_row.pk
        )
        deferred.assistant_id = "deferred-asst"
        deferred.save(update_fields=["assistant_id"])
        normal_row.refresh_from_db()
        assert str(normal_row.api_key) == stored_key
        assert normal_row.get_api_key() == "sk-normal-key"

        third_version = agent.create_version(
            description="v3",
            commit_message="v3",
            status=AgentVersion.StatusChoices.DRAFT,
        )
        copied_row = ProviderCredentials.objects.create(
            agent_version=third_version,
            provider_type=loaded.provider_type,
            api_key=loaded.api_key,
            api_secret=loaded.api_secret,
            server_url=loaded.server_url,
        )
        copied_row.refresh_from_db()
        assert str(copied_row.api_key) == stored_key
        assert str(copied_row.api_secret) == stored_secret
        assert copied_row.get_api_key() == "sk-normal-key"
        assert copied_row.get_api_secret() == "sk-normal-secret"

    def test_hosted_harness_secret_encrypts_raw_enc_and_rolls_back_on_error(
        self, organization
    ):
        other_blob = _other_org_ciphertext()
        secret = HostedHarnessSecret.objects.create(
            organization=organization,
            name="raw-enc-secret",
            version="1",
            encrypted_value=other_blob,
        )
        secret.refresh_from_db()
        assert secret.encrypted_value != other_blob
        assert secret.get_value() == other_blob
        assert secret.get_value() != OTHER_ORG_SECRET

        stored = str(secret.encrypted_value)
        secret.save()
        secret.refresh_from_db()
        assert str(secret.encrypted_value) == stored
        assert secret.get_value() == other_blob

        duplicate = HostedHarnessSecret(
            organization=organization,
            name="raw-enc-secret",
            version="1",
            encrypted_value="sk-plain-before-conflict",
        )
        with pytest.raises(IntegrityError), transaction.atomic():
            duplicate.save()
        assert duplicate.encrypted_value == "sk-plain-before-conflict"
        assert not isinstance(duplicate.encrypted_value, StoredCiphertext)

    def test_harness_agent_version_runtime_encrypts_raw_enc_and_re_saves_cleanly(
        self, voice_agent_with_version
    ):
        agent, version = voice_agent_with_version
        other_blob = _other_org_ciphertext()

        runtime = HarnessAgentVersionRuntime.objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=agent.organization,
            workspace=agent.workspace,
            hash="sha256:" + "a" * 64,
            source_kind="github",
            trigger="creation",
            credential_blob=other_blob,
        )
        runtime.refresh_from_db()
        assert runtime.credential_blob != other_blob
        assert runtime.get_credentials() == other_blob
        assert runtime.get_credentials() != OTHER_ORG_SECRET

        stored = str(runtime.credential_blob)
        runtime.summary = "updated"
        runtime.save()
        runtime.refresh_from_db()
        assert str(runtime.credential_blob) == stored
        assert runtime.get_credentials() == other_blob

    def test_rl_session_encrypts_raw_enc_and_re_saves_cleanly(
        self, organization, workspace
    ):
        other_blob = _other_org_ciphertext()
        now = timezone.now()

        session = RlSession.objects.create(
            organization=organization,
            workspace=workspace,
            sandbox_token=other_blob,
            last_seen_at=now,
            expires_at=now + timedelta(hours=1),
        )
        session.refresh_from_db()
        assert session.sandbox_token != other_blob
        assert session.bearer() == other_blob
        assert session.bearer() != OTHER_ORG_SECRET

        stored = str(session.sandbox_token)
        session.provider_ref = "sbx-1"
        session.save()
        session.refresh_from_db()
        assert str(session.sandbox_token) == stored
        assert session.bearer() == other_blob


class TestAdditionalSerializerBoundaries:
    def test_validation_helpers_reject_enc_without_echoing_value(self):
        other_blob = _other_org_ciphertext()

        for fn in (check_variable_values, check_credential_values):
            problems = fn({"OPENAI_API_KEY": other_blob})
            assert problems == [STORED_PREFIX_ERROR]
            assert other_blob not in " ".join(problems)
            assert fn({"OPENAI_API_KEY": "sk-normal-1234"}) == []

    def test_serializers_reject_enc_and_accept_plaintext(self):
        other_blob = _other_org_ciphertext()

        op_bad = AgentDefinitionOperationSerializer(
            data={"assistant_id": "asst-1", "api_key": other_blob, "provider": "vapi"}
        )
        assert not op_bad.is_valid()
        _assert_fixed_prefix_error(str(op_bad.errors), other_blob)
        assert AgentDefinitionOperationSerializer(
            data={"assistant_id": "asst-1", "api_key": "sk-ok", "provider": "vapi"}
        ).is_valid()

        for model_ser_cls in (
            AgentDefinitionSerializer,
            AgentDefinitionUpdateSerializer,
        ):
            ser = model_ser_cls(
                data={
                    "agent_name": "Bot",
                    "api_key": other_blob,
                    "livekit_api_key": other_blob,
                    "livekit_api_secret": other_blob,
                },
                partial=True,
            )
            assert not ser.is_valid()
            for field in ("api_key", "livekit_api_key", "livekit_api_secret"):
                assert field in ser.errors
                _assert_fixed_prefix_error(str(ser.errors[field]), other_blob)

        release_bad = HarnessReleaseAgentRequestSerializer(
            data={
                "suite_id": str(uuid.uuid4()),
                "agent_version_id": str(uuid.uuid4()),
                "name": "Run release",
                "idempotency_key": "idem-release-1",
                "credential_values": {"OPENAI_API_KEY": other_blob},
            }
        )
        assert not release_bad.is_valid()
        _assert_fixed_prefix_error(str(release_bad.errors), other_blob)
        assert HarnessReleaseAgentRequestSerializer(
            data={
                "suite_id": str(uuid.uuid4()),
                "agent_version_id": str(uuid.uuid4()),
                "name": "Run release",
                "idempotency_key": "idem-release-2",
                "credential_values": {"OPENAI_API_KEY": "sk-release-ok"},
            }
        ).is_valid()

        for policy_cls in (RlPolicySerializer, RlEvaluationPolicySerializer):
            bad = policy_cls(
                data={"base_url": "https://policy.example.test", "api_key": other_blob}
            )
            assert not bad.is_valid()
            _assert_fixed_prefix_error(str(bad.errors), other_blob)
            assert policy_cls(
                data={"base_url": "https://policy.example.test", "api_key": "sk-ok"}
            ).is_valid()

        rerun_bad = CallExecutionRerunSerializer(
            data={
                "rerun_type": "call_and_eval",
                "select_all": True,
                "environment_values": {"OPENAI_API_KEY": other_blob},
            }
        )
        assert not rerun_bad.is_valid()
        _assert_fixed_prefix_error(str(rerun_bad.errors), other_blob)
        assert CallExecutionRerunSerializer(
            data={
                "rerun_type": "call_and_eval",
                "select_all": True,
                "environment_values": {"OPENAI_API_KEY": "sk-rerun-ok"},
            }
        ).is_valid()
