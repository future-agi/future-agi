"""Tests for provider credential save-time validation and idempotent sync retries."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from agentcc.models import AgentccOrgConfig, AgentccProviderCredential
from agentcc.serializers.provider_credential import (
    AgentccProviderCredentialCreateSerializer,
    AgentccProviderCredentialUpdateSerializer,
)
from agentcc.services import config_push
from agentcc.services.config_push import (
    _normalize_provider_credentials,
    clear_last_bulk_sync,
    provider_left_out_reason,
    provider_row_error,
    push_active_org_config_activity,
    push_org_config,
    remember_last_bulk_sync,
)
from agentcc.services.gateway_client import GatewayClientError
from integrations.services.credentials import CredentialManager

CREDENTIALS_URL = "/agentcc/provider-credentials/"
RAW_SECRET = "sk-synthetic-super-secret-value-987654321"
RAW_EXTRA_SECRET = "raw-unsupported-secret-value-123456789"


@pytest.fixture(autouse=True)
def _clean_sync_cache():
    cache.clear()
    clear_last_bulk_sync()
    yield
    cache.clear()
    clear_last_bulk_sync()


@pytest.fixture
def active_org_config(organization):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
    )


def _make_credential(
    organization, *, provider_name="openai", credentials=None, **extra
):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name=provider_name,
        display_name=extra.pop("display_name", "OpenAI"),
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": RAW_SECRET} if credentials is None else credentials
        ),
        base_url=extra.pop("base_url", "https://api.provider.example/v1"),
        api_format=extra.pop("api_format", "openai"),
        models_list=extra.pop("models_list", ["gpt-4o"]),
        **extra,
    )


# --- Part 1: Save-time validation & credential normalization ----------------


class TestProviderSaveValidationAndNormalization:
    def test_provider_row_error_rejects_unsupported_credential_keys_without_secret_echo(
        self, db, organization
    ):
        cred = _make_credential(
            organization,
            provider_name="custom-unsup",
            credentials={"api_key": RAW_SECRET, "api_secret": RAW_EXTRA_SECRET},
        )

        error = provider_row_error(cred)

        assert error is not None
        assert "api_secret" in str(error)
        assert RAW_SECRET not in str(error)
        assert RAW_EXTRA_SECRET not in str(error)
        assert provider_row_error(cred, allow_legacy_unsupported=True) is None

    def test_provider_row_error_rejects_non_utf8_provider_name(self, db, organization):
        cred = SimpleNamespace(
            provider_name="bad-\ud800-provider",
            is_active=True,
            deleted=False,
            encrypted_credentials=CredentialManager.encrypt({"api_key": RAW_SECRET}),
            extra_config={},
            base_url="https://api.provider.example/v1",
            api_format="openai",
            models_list=["gpt-4o"],
            default_timeout_seconds=60,
            max_concurrent=100,
            conn_pool_size=100,
        )

        error = provider_row_error(cred)

        assert error is not None
        assert "provider_name" in str(error)
        assert RAW_SECRET not in str(error)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("provider_name", "bad-\ud800"),
            ("provider_name", "bad-\x00name"),
            ("display_name", "Bad\ud800Name"),
            ("display_name", "Bad\x00Name"),
            ("api_format", "openai\ud800"),
            ("api_format", "openai\x00"),
            ("models_list", ["gpt-4\ud800"]),
            ("models_list", ["gpt-4\x00"]),
        ],
    )
    def test_create_serializer_rejects_non_utf8_and_nul_text_fields_up_front(
        self, field, value
    ):
        payload = {
            "provider_name": "custom-text-check",
            "credentials": {"api_key": RAW_SECRET},
            "base_url": "https://api.provider.example/v1",
            "api_format": "openai",
            "models_list": ["gpt-4o"],
            field: value,
        }
        ser = AgentccProviderCredentialCreateSerializer(data=payload)

        assert not ser.is_valid()
        assert field in ser.errors
        assert RAW_SECRET not in str(ser.errors)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("display_name", "Bad\ud800Name"),
            ("display_name", "Bad\x00Name"),
            ("api_format", "openai\ud800"),
            ("api_format", "openai\x00"),
            ("models_list", ["gpt-4\ud800"]),
            ("models_list", ["gpt-4\x00"]),
        ],
    )
    def test_update_serializer_rejects_non_utf8_and_nul_text_fields_up_front(
        self, field, value
    ):
        instance = SimpleNamespace(
            provider_name="custom-update-check",
            display_name="Good",
            api_format="openai",
            base_url="https://api.provider.example/v1",
            models_list=["gpt-4o"],
            default_timeout_seconds=60,
            max_concurrent=100,
            conn_pool_size=100,
            extra_config={},
            encrypted_credentials=CredentialManager.encrypt({"api_key": RAW_SECRET}),
            is_active=True,
        )
        ser = AgentccProviderCredentialUpdateSerializer(instance, data={field: value})

        assert not ser.is_valid()
        assert field in ser.errors
        assert RAW_SECRET not in str(ser.errors)

    def test_update_serializer_handles_unreadable_systemone_row_without_crashing(self):
        instance = SimpleNamespace(
            provider_name="custom-systemone",
            display_name="Broken",
            api_format="systemone",
            base_url="https://api.provider.example/v1",
            models_list=["model-a"],
            default_timeout_seconds=60,
            max_concurrent=100,
            conn_pool_size=100,
            extra_config={},
            encrypted_credentials=b"not-a-valid-fernet-token",
            is_active=True,
        )
        ser = AgentccProviderCredentialUpdateSerializer(
            instance, data={"is_active": False}
        )

        assert ser.is_valid(), ser.errors

    def test_normalize_provider_credentials_accepts_camel_case_contract_aliases(
        self, db, organization
    ):
        normalized, unsupported = _normalize_provider_credentials(
            "bedrock",
            {
                "apiKey": RAW_SECRET,
                "awsAccessKeyID": "AKIAEXAMPLE123",
                "awsSecretAccessKey": "aws-secret-value-456",
                "awsRegion": "us-east-1",
                "awsSessionToken": "session-tok-789",
            },
        )

        assert unsupported == []
        assert normalized == {
            "api_key": RAW_SECRET,
            "aws_access_key_id": "AKIAEXAMPLE123",
            "aws_secret_access_key": "aws-secret-value-456",
            "aws_region": "us-east-1",
            "aws_session_token": "session-tok-789",
        }

        # Canonical snake_case takes precedence when both spellings exist.
        preferred, unsupported_pref = _normalize_provider_credentials(
            "openai",
            {"api_key": "canonical-key", "apiKey": "legacy-camel-key"},
        )
        assert unsupported_pref == []
        assert preferred == {"api_key": "canonical-key"}

        # End-to-end: legacy row holding camelCase apiKey is pushed, not left out.
        cred = _make_credential(
            organization,
            provider_name="legacy-camel",
            credentials={"apiKey": RAW_SECRET},
        )
        assert provider_left_out_reason(cred) is None

    @pytest.mark.integration
    @pytest.mark.api
    def test_create_api_rejects_non_utf8_provider_name_without_persisting(
        self, auth_client, organization, provider_dns
    ):
        provider_dns({})
        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
            return_value=True,
        ) as mock_push:
            resp = auth_client.post(
                CREDENTIALS_URL,
                data=json.dumps(
                    {
                        "provider_name": "broken-\ud800",
                        "credentials": {"api_key": RAW_SECRET},
                        "base_url": "https://api.provider.example/v1",
                        "api_format": "openai",
                    },
                    ensure_ascii=True,
                ),
                content_type="application/json",
            )

        assert resp.status_code == 400, resp.json()
        assert RAW_SECRET not in resp.content.decode()
        mock_push.assert_not_called()
        assert (
            AgentccProviderCredential.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 0
        )

    def test_serializers_accept_legacy_aws_credential_aliases_for_bedrock(self):
        create_ser = AgentccProviderCredentialCreateSerializer(
            data={
                "provider_name": "bedrock",
                "credentials": {
                    "access_key": "AKIAEXAMPLE123",
                    "secret_key": RAW_SECRET,
                    "region": "us-east-1",
                },
                "api_format": "bedrock",
            }
        )
        assert create_ser.is_valid(), create_ser.errors

        instance = SimpleNamespace(
            provider_name="bedrock",
            display_name="Bedrock",
            api_format="bedrock",
            base_url="",
            models_list=["anthropic.claude-3-5-sonnet"],
            default_timeout_seconds=60,
            max_concurrent=100,
            conn_pool_size=100,
            extra_config={},
            encrypted_credentials=CredentialManager.encrypt(
                {"access_key": "AKIAOLD", "secret_key": RAW_EXTRA_SECRET}
            ),
            is_active=True,
        )
        update_ser = AgentccProviderCredentialUpdateSerializer(
            instance,
            data={
                "credentials": {
                    "access_key": "AKIANEW123",
                    "secret_key": RAW_SECRET,
                    "region": "us-west-2",
                }
            },
        )
        assert update_ser.is_valid(), update_ser.errors

    @pytest.mark.integration
    @pytest.mark.api
    def test_patch_blocks_unsupported_credentials_while_legacy_metadata_edit_stays_allowed(
        self, auth_client, organization, provider_dns
    ):
        provider_dns({})
        cred = _make_credential(
            organization,
            provider_name="legacy-unsup",
            credentials={"api_key": RAW_SECRET, "api_secret": RAW_EXTRA_SECRET},
        )
        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
            return_value=True,
        ):
            bad_patch = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {
                    "credentials": {
                        "api_key": RAW_SECRET,
                        "api_secret": RAW_EXTRA_SECRET,
                    }
                },
                format="json",
            )
            metadata_patch = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"models_list": ["gpt-4.1"]},
                format="json",
            )
            healed_patch = auth_client.patch(
                f"{CREDENTIALS_URL}{cred.id}/",
                {"credentials": {"api_key": "sk-healed-valid-key"}},
                format="json",
            )

        assert bad_patch.status_code == 400, bad_patch.json()
        assert RAW_SECRET not in bad_patch.content.decode()
        assert RAW_EXTRA_SECRET not in bad_patch.content.decode()
        assert metadata_patch.status_code == 200, metadata_patch.json()
        assert healed_patch.status_code == 200, healed_patch.json()
        cred.refresh_from_db()
        assert provider_left_out_reason(cred) is None


# --- Part 2: Idempotent sync retries & async / self-hosted healing ----------


class TestIdempotentGatewayConfigSyncRetries:
    def test_push_org_config_retries_transient_gateway_errors_idempotently(
        self, transactional_db, organization, active_org_config
    ):
        _make_credential(organization)
        client = MagicMock()
        client.set_org_config.side_effect = [
            GatewayClientError("Gateway returned 503", status_code=503),
            GatewayClientError("Gateway request timed out"),
            {"status": "ok", "applied": True},
        ]

        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep") as mock_sleep,
            patch("agentcc.services.config_push.logger") as mock_logger,
            patch.object(
                config_push.push_active_org_config_activity, "apply_async"
            ) as mock_enqueue,
        ):
            synced = push_org_config(str(organization.id), active_org_config)

        assert synced is True
        assert client.set_org_config.call_count == 3
        assert mock_sleep.call_count == 2
        mock_enqueue.assert_not_called()
        assert config_push.is_org_config_sync_pending(organization.id) is False
        assert RAW_SECRET not in str(mock_logger.mock_calls)

    def test_push_org_config_does_not_retry_non_retryable_4xx_or_stale_not_applied(
        self, db, organization, active_org_config
    ):
        _make_credential(organization)
        client = MagicMock()
        client.set_org_config.side_effect = GatewayClientError(
            f"bad config {RAW_SECRET}", status_code=400
        )

        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep") as mock_sleep,
            patch.object(
                config_push.push_active_org_config_activity, "apply_async"
            ) as mock_enqueue,
        ):
            synced_400 = push_org_config(str(organization.id), active_org_config)

        assert synced_400 is False
        assert client.set_org_config.call_count == 1
        mock_sleep.assert_not_called()
        mock_enqueue.assert_not_called()
        assert config_push.is_org_config_sync_pending(organization.id) is False

        # Gateway returning applied=False (newer config already active) must not retry.
        client.reset_mock()
        client.set_org_config.side_effect = None
        client.set_org_config.return_value = {"status": "ok", "applied": False}
        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep") as mock_sleep,
            patch.object(
                config_push.push_active_org_config_activity, "apply_async"
            ) as mock_enqueue,
        ):
            synced_stale = push_org_config(str(organization.id), active_org_config)

        assert synced_stale is False
        assert client.set_org_config.call_count == 1
        mock_sleep.assert_not_called()
        mock_enqueue.assert_not_called()

    def test_transient_push_failure_marks_pending_and_enqueues_deduplicated_retry_without_secrets(
        self, transactional_db, organization, active_org_config
    ):
        _make_credential(organization)
        client = MagicMock()
        client.set_org_config.side_effect = GatewayClientError(
            "Gateway returned 503", status_code=503
        )

        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep"),
            patch.object(
                config_push.push_active_org_config_activity, "apply_async"
            ) as mock_enqueue,
        ):
            first = push_org_config(str(organization.id), active_org_config)
            second = push_org_config(str(organization.id), active_org_config)

        assert first is False
        assert second is False
        assert config_push.is_org_config_sync_pending(organization.id) is True
        # Deduplicated within cooldown window: only one async workflow dispatched.
        mock_enqueue.assert_called_once()
        kwargs = mock_enqueue.call_args.kwargs
        assert kwargs["args"] == (str(organization.id),)
        assert kwargs["task_id"] == f"agentcc-org-config-sync-{organization.id}"
        assert RAW_SECRET not in repr(mock_enqueue.call_args)

    def test_push_active_org_config_activity_raises_secret_free_error_on_transient_failure(
        self, transactional_db, organization, active_org_config
    ):
        assert push_active_org_config_activity._metadata["max_retries"] == 5
        assert push_active_org_config_activity._metadata["retry_delay"] == 5

        _make_credential(organization)
        client = MagicMock()
        client.set_org_config.side_effect = GatewayClientError(
            f"503 upstream failed with {RAW_SECRET}", status_code=503
        )

        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep"),
            pytest.raises(config_push.TransientConfigPushError) as exc_info,
        ):
            push_active_org_config_activity._original_func(str(organization.id))

        assert str(organization.id) in str(exc_info.value)
        assert RAW_SECRET not in str(exc_info.value)

        # Non-transient 400 must not raise (no useless Temporal retries).
        client.set_org_config.side_effect = GatewayClientError(
            "bad request", status_code=400
        )
        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep"),
        ):
            push_active_org_config_activity._original_func(str(organization.id))

        # Recovery clears pending and retry-cooldown markers so a later failure
        # can enqueue a fresh retry without waiting out an old cooldown.
        config_push.mark_org_config_sync_pending(organization.id)
        client.set_org_config.side_effect = None
        client.set_org_config.return_value = {"status": "ok", "applied": True}
        with patch(
            "agentcc.services.config_push.get_gateway_client", return_value=client
        ):
            push_active_org_config_activity._original_func(str(organization.id))
        assert config_push.is_org_config_sync_pending(organization.id) is False

        # Subsequent failure right after recovery enqueues cleanly again.
        client.set_org_config.side_effect = GatewayClientError(
            "Gateway returned 503", status_code=503
        )
        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep"),
            patch.object(
                config_push.push_active_org_config_activity, "apply_async"
            ) as mock_enqueue,
        ):
            assert push_org_config(str(organization.id), active_org_config) is False
        mock_enqueue.assert_called_once()

    @pytest.mark.integration
    @pytest.mark.api
    def test_self_hosted_reconcile_heals_pending_sync_on_read_when_temporal_unavailable(
        self,
        transactional_db,
        auth_client,
        organization,
        active_org_config,
        provider_dns,
    ):
        provider_dns({})
        failing_client = MagicMock()
        failing_client.set_org_config.side_effect = GatewayClientError(
            "Cannot connect to gateway"
        )

        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=failing_client,
            ),
            patch("agentcc.services.config_push.time.sleep"),
            patch.object(
                config_push.push_active_org_config_activity,
                "apply_async",
                side_effect=RuntimeError("temporal unavailable"),
            ),
        ):
            created = auth_client.post(
                CREDENTIALS_URL,
                {
                    "provider_name": "openai",
                    "display_name": "OpenAI",
                    "credentials": {"api_key": RAW_SECRET},
                    "base_url": "https://api.provider.example/v1",
                    "api_format": "openai",
                    "models_list": ["gpt-4o"],
                },
                format="json",
            )

        assert created.status_code == 201, created.json()
        assert created.json()["result"]["gateway_synced"] is False
        assert config_push.is_org_config_sync_pending(organization.id) is True

        # Gateway recovers; next read heals the pending sync without Temporal.
        healthy_client = MagicMock()
        healthy_client.set_org_config.return_value = {"status": "ok", "applied": True}
        with patch(
            "agentcc.services.config_push.get_gateway_client",
            return_value=healthy_client,
        ):
            listed = auth_client.get(CREDENTIALS_URL)
            listed_again = auth_client.get(CREDENTIALS_URL)

        assert listed.status_code == 200, listed.json()
        assert listed_again.status_code == 200, listed_again.json()
        assert healthy_client.set_org_config.call_count == 1
        pushed_payload = healthy_client.set_org_config.call_args.args[1]
        assert "openai" in pushed_payload["providers"]
        assert config_push.is_org_config_sync_pending(organization.id) is False

    def test_bulk_sync_served_clears_pending_sync_marker(self, organization):
        config_push.mark_org_config_sync_pending(organization.id)
        assert config_push.is_org_config_sync_pending(organization.id) is True

        remember_last_bulk_sync([organization.id])

        assert config_push.is_org_config_sync_pending(organization.id) is False


# --- Part 3: Concurrency, lock safety, exception isolation, and snapshot ordering ---


class TestSyncRetryConcurrencyAndSafety:
    def test_stale_retry_rebuilds_fresh_provider_state_instead_of_resending_frozen_payload(
        self, transactional_db, organization
    ):
        cfg = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
        )
        cred = _make_credential(
            organization, provider_name="openai", credentials={"api_key": RAW_SECRET}
        )
        rotated_secret = "sk-synthetic-rotated-newer-secret-999"
        seen_keys: list[str] = []

        def side_effect(org_id, payload, **kwargs):
            seen_keys.append(payload["providers"]["openai"]["api_key"])
            if len(seen_keys) == 1:
                cred.encrypted_credentials = CredentialManager.encrypt(
                    {"api_key": rotated_secret}
                )
                cred.save(update_fields=["encrypted_credentials", "updated_at"])
                raise GatewayClientError("Gateway returned 503", status_code=503)
            return {"status": "ok", "applied": True}

        client = MagicMock()
        client.set_org_config.side_effect = side_effect

        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep") as mock_sleep,
        ):
            synced = push_org_config(str(organization.id), cfg)

        assert synced is True
        assert seen_keys == [RAW_SECRET, rotated_secret]
        assert mock_sleep.call_count == 1

    def test_push_inside_atomic_block_makes_single_attempt_and_defers_enqueue_to_on_commit(
        self, transactional_db, organization
    ):
        from django.db import transaction

        cfg = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
        )
        _make_credential(organization)
        client = MagicMock()
        client.set_org_config.side_effect = GatewayClientError(
            "Gateway returned 503", status_code=503
        )

        # Rollback: 1 attempt, 0 sleeps, on_commit enqueue never runs.
        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep") as mock_sleep,
            patch.object(
                config_push.push_active_org_config_activity, "apply_async"
            ) as mock_enqueue,
        ):
            with transaction.atomic():
                synced_rb = push_org_config(str(organization.id), cfg)
                assert synced_rb is False
                assert client.set_org_config.call_count == 1
                mock_sleep.assert_not_called()
                mock_enqueue.assert_not_called()
                transaction.set_rollback(True)

            mock_enqueue.assert_not_called()
            assert config_push.is_org_config_sync_pending(organization.id) is False

        # Commit: 1 attempt, 0 sleeps inside tx, enqueue fires once after commit.
        client.reset_mock()
        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep") as mock_sleep,
            patch.object(
                config_push.push_active_org_config_activity, "apply_async"
            ) as mock_enqueue,
        ):
            with transaction.atomic():
                synced_ok = push_org_config(str(organization.id), cfg)
                assert synced_ok is False
                assert client.set_org_config.call_count == 1
                mock_sleep.assert_not_called()
                mock_enqueue.assert_not_called()

            mock_enqueue.assert_called_once()
            assert config_push.is_org_config_sync_pending(organization.id) is True

    def test_reconcile_pending_sync_uses_non_blocking_try_lock_short_timeout_and_60s_throttle(
        self, transactional_db, organization
    ):
        assert config_push._ORG_SYNC_RECONCILE_LOCK_SECONDS == 60
        assert config_push._ORG_SYNC_RECONCILE_TIMEOUT_SECONDS <= 2.0

        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
        )
        _make_credential(organization)
        config_push.mark_org_config_sync_pending(organization.id)

        # Busy advisory try-lock skips immediately without touching the gateway.
        client = MagicMock()
        with (
            patch(
                "agentcc.services.config_push._try_lock_org_config_writer",
                return_value=False,
            ) as mock_try_lock,
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
        ):
            assert (
                config_push.reconcile_pending_org_config_sync(organization.id) is False
            )
        mock_try_lock.assert_called_once()
        client.set_org_config.assert_not_called()

        # Clear throttle to test acquired try-lock + short timeout + single attempt + 60s throttle.
        cache.clear()
        config_push.mark_org_config_sync_pending(organization.id)
        client.set_org_config.side_effect = GatewayClientError(
            "Gateway returned 503", status_code=503
        )
        with (
            patch(
                "agentcc.services.config_push._try_lock_org_config_writer",
                return_value=True,
            ),
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep") as mock_sleep,
        ):
            first = config_push.reconcile_pending_org_config_sync(organization.id)
            second = config_push.reconcile_pending_org_config_sync(organization.id)

        assert first is False
        assert second is False
        assert client.set_org_config.call_count == 1
        assert client.set_org_config.call_args.kwargs["timeout"] <= 2.0
        mock_sleep.assert_not_called()

    def test_temporal_enqueue_runs_with_cleared_exc_info_outside_gateway_except(
        self, transactional_db, organization
    ):
        import sys

        cfg = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
        )
        _make_credential(organization)
        client = MagicMock()
        client.set_org_config.side_effect = GatewayClientError(
            f"503 response body leaked {RAW_SECRET}", status_code=503
        )
        observed_exc_infos: list[tuple] = []
        captured_dispatch_exc: list[BaseException] = []

        def fake_apply_async(**kwargs):
            observed_exc_infos.append(sys.exc_info())
            err = RuntimeError("temporal unavailable")
            captured_dispatch_exc.append(err)
            raise err

        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=client,
            ),
            patch("agentcc.services.config_push.time.sleep"),
            patch.object(
                config_push.push_active_org_config_activity,
                "apply_async",
                side_effect=fake_apply_async,
            ),
        ):
            assert push_org_config(str(organization.id), cfg) is False

        assert observed_exc_infos == [(None, None, None)]
        assert len(captured_dispatch_exc) == 1
        assert captured_dispatch_exc[0].__context__ is None
        assert captured_dispatch_exc[0].__cause__ is None

    def test_bulk_sync_snapshot_does_not_clear_newer_pending_marker(
        self, transactional_db, organization
    ):
        snapshot_before_failure = config_push.current_sync_token()
        config_push.mark_org_config_sync_pending(organization.id)
        assert config_push.is_org_config_sync_pending(organization.id) is True

        # Bulk sync that started before the failure must not clear the newer marker.
        remember_last_bulk_sync(
            [organization.id], snapshot_token=snapshot_before_failure
        )
        assert config_push.is_org_config_sync_pending(organization.id) is True

        # A subsequent bulk sync snapshot taken after the failure clears it.
        snapshot_after_failure = config_push.current_sync_token()
        remember_last_bulk_sync(
            [organization.id], snapshot_token=snapshot_after_failure
        )
        assert config_push.is_org_config_sync_pending(organization.id) is False
