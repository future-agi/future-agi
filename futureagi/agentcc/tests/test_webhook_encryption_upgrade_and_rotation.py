"""Upgrade-safe dual-read, encrypted-only writes and key-rotation coverage for AgentccWebhook."""

import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from django.test import override_settings
from rest_framework.exceptions import ValidationError

from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.serializers.webhook import AgentccWebhookSerializer
from agentcc.services import webhook_credential_storage as codec
from agentcc.services.secret_mask import MASKED_SECRET
from agentcc.services.webhook_credential_access import (
    WEBHOOK_CREDENTIALS_UNAVAILABLE,
    is_legacy_plaintext_row,
    load_delivery_material,
    masked_headers,
    read_delivery_material,
    read_masked_headers,
)
from agentcc.services.webhook_credential_updates import (
    WEBHOOK_SECRETS_REQUIRED,
    create_webhook,
    update_webhook,
)
from agentcc.services.webhook_delivery import deliver_webhook_events
from integrations.services import reencrypt
from integrations.services.credentials import CredentialManager

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture
def key_pair():
    old_key = Fernet.generate_key().decode()
    new_key = Fernet.generate_key().decode()
    return old_key, new_key


def test_legacy_plaintext_webhook_delivers_zero_dropped_events_during_upgrade(
    organization,
):
    """Pre-upgrade rows (version 0, empty encrypted columns) still deliver with headers & HMAC."""
    hook = AgentccWebhook.objects.create(
        organization=organization,
        name="legacy-hook",
        url="https://hooks.example.com/legacy",
        secret="legacy-signing-secret",
        headers={"X-Legacy-Token": "legacy-tok-value"},
        events=["request.completed"],
        is_active=True,
    )
    assert is_legacy_plaintext_row(hook) is True
    assert hook.credential_storage_version == 0
    assert bytes(hook.encrypted_headers) == b""
    assert bytes(hook.encrypted_secret) == b""

    assert read_masked_headers(hook) == {"X-Legacy-Token": MASKED_SECRET}
    material = read_delivery_material(hook)
    assert material.headers == {"X-Legacy-Token": "legacy-tok-value"}
    assert material.secret == "legacy-signing-secret"

    event = AgentccWebhookEvent.objects.create(
        organization=organization,
        webhook=hook,
        event_type="request.completed",
        payload={"request_id": "req-1"},
        status=AgentccWebhookEvent.PENDING,
    )

    mock_resp = MagicMock(status_code=200)
    mock_session = MagicMock()
    mock_session.post.return_value = mock_resp

    with (
        patch("agentcc.services.webhook_delivery.ensure_public_http_url"),
        patch(
            "agentcc.services.webhook_delivery.build_ssrf_safe_session",
            return_value=mock_session,
        ),
    ):
        result = deliver_webhook_events(event_ids=[event.id])

    assert result == {"delivered": 1, "failed": 0}
    event.refresh_from_db()
    assert event.status == AgentccWebhookEvent.DELIVERED
    call_kwargs = mock_session.post.call_args.kwargs
    assert call_kwargs["headers"]["X-Legacy-Token"] == "legacy-tok-value"
    expected_sig = hmac.new(
        b"legacy-signing-secret",
        json.dumps({"request_id": "req-1"}).encode(),
        hashlib.sha256,
    ).hexdigest()
    assert call_kwargs["headers"]["X-Agentcc-Signature"] == f"sha256={expected_sig}"


def test_create_and_update_encrypt_credentials_without_clear_copies(
    organization, key_pair
):
    old_key, _ = key_pair
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=old_key,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
    ):
        hook = create_webhook(
            {
                "organization": organization,
                "name": "encrypted-hook",
                "url": "https://hooks.example.com/v2",
                "headers": {"X-Api-Key": "tok-1"},
                "secret": "sig-1",
                "events": ["request.completed"],
            }
        )
        hook.refresh_from_db()
        assert hook.credential_storage_version == codec.STORAGE_VERSION
        assert bytes(hook.encrypted_headers)
        assert bytes(hook.encrypted_secret)
        # Nothing is saved in clear text.
        assert hook.headers == {}
        assert hook.secret == ""
        assert is_legacy_plaintext_row(hook) is False

        assert masked_headers(hook) == {"X-Api-Key": MASKED_SECRET}
        serialized = AgentccWebhookSerializer(hook).data
        assert serialized["headers"] == {"X-Api-Key": MASKED_SECRET}
        assert "secret" not in serialized

        material = load_delivery_material(hook)
        assert material.headers == {"X-Api-Key": "tok-1"}
        assert material.secret == "sig-1"

        # Changing URL without re-entering credentials is refused.
        with pytest.raises(ValidationError) as exc_info:
            update_webhook(hook, {"url": "https://hooks.example.com/moved"})
        assert WEBHOOK_SECRETS_REQUIRED in str(exc_info.value)

        # Updating header with masked value keeps stored value on same URL.
        updated = update_webhook(
            hook,
            {"headers": {"X-Api-Key": MASKED_SECRET, "X-Extra": "extra-val"}},
        )
        mat2 = load_delivery_material(updated)
        assert mat2.headers == {"X-Api-Key": "tok-1", "X-Extra": "extra-val"}
        assert mat2.secret == "sig-1"


def test_legacy_row_transitions_cleanly_to_encrypted_on_update(organization, key_pair):
    old_key, _ = key_pair
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=old_key,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
    ):
        hook = AgentccWebhook.objects.create(
            organization=organization,
            name="upgrade-me",
            url="https://hooks.example.com/upgrade",
            secret="old-plain-secret",
            headers={"Authorization": "Bearer plain"},
            events=["request.completed"],
        )
        assert is_legacy_plaintext_row(hook) is True

        updated = update_webhook(
            hook,
            {"headers": {"Authorization": MASKED_SECRET, "X-New": "val"}},
        )
        updated.refresh_from_db()
        assert updated.credential_storage_version == codec.STORAGE_VERSION
        assert is_legacy_plaintext_row(updated) is False
        material = load_delivery_material(updated)
        assert material.headers == {"Authorization": "Bearer plain", "X-New": "val"}
        assert material.secret == "old-plain-secret"
        # The clear copies are blanked once the row reads from encrypted storage.
        assert updated.headers == {}
        assert updated.secret == ""


def test_while_an_older_release_may_run_writes_keep_the_columns_it_delivers_from(
    organization, key_pair
):
    old_key, _ = key_pair
    headers = {"Authorization": "Bearer plain"}
    keys = {
        "INTEGRATION_ENCRYPTION_KEY": old_key,
        "INTEGRATION_ENCRYPTION_KEYS": "",
        "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": "",
    }
    with override_settings(**keys, FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=False):
        created = create_webhook(
            {
                "organization": organization,
                "name": "made-in-the-rollout",
                "url": "https://hooks.example.com/new",
                "headers": headers,
                "secret": "sig-1",
                "events": ["request.completed"],
            }
        )
        old = AgentccWebhook.objects.create(
            organization=organization,
            name="edited-in-the-rollout",
            url="https://hooks.example.com/old",
            secret="sig-1",
            headers=headers,
            events=["request.completed"],
        )
        # The edit page sends the masked headers with every change.
        update_webhook(
            old, {"name": "renamed", "headers": {"Authorization": MASKED_SECRET}}
        )
        for hook in (created, old):
            hook.refresh_from_db()
            # v1.68.0 reads these two columns only.
            assert (hook.headers, hook.secret) == (headers, "sig-1")
            # This release reads the encrypted ones.
            assert hook.credential_storage_version == codec.STORAGE_VERSION
            material = load_delivery_material(hook)
            assert (material.headers, material.secret) == (headers, "sig-1")

        update_webhook(created, {"secret": "sig-2"})
        created.refresh_from_db()
        assert (created.headers, created.secret) == (headers, "sig-2")
        assert load_delivery_material(created).secret == "sig-2"

    # Without the setting, the next change of a credential drops the clear copy.
    with override_settings(**keys):
        update_webhook(created, {"secret": "sig-3"})
        created.refresh_from_db()
        assert (created.headers, created.secret) == ({}, "")
        material = load_delivery_material(created)
        assert (material.headers, material.secret) == (headers, "sig-3")


def test_corrupted_encrypted_row_fails_closed_without_plaintext_fallback(
    organization, key_pair
):
    old_key, _ = key_pair
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=old_key,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
    ):
        hook = create_webhook(
            {
                "organization": organization,
                "name": "tampered-hook",
                "url": "https://hooks.example.com/tampered",
                "headers": {"X-Secret": "real"},
                "secret": "real-sig",
                "events": ["request.completed"],
            }
        )
        AgentccWebhook.no_workspace_objects.filter(pk=hook.pk).update(
            encrypted_headers=b"corrupted-ciphertext"
        )
        hook.refresh_from_db()
        assert is_legacy_plaintext_row(hook) is False

        with pytest.raises(codec.WebhookCredentialStorageError):
            read_delivery_material(hook)

        event = AgentccWebhookEvent.objects.create(
            organization=organization,
            webhook=hook,
            event_type="request.completed",
            payload={"id": "evt-fail"},
            status=AgentccWebhookEvent.PENDING,
        )
        with patch(
            "agentcc.services.webhook_delivery.build_ssrf_safe_session"
        ) as mock_session:
            result = deliver_webhook_events(event_ids=[event.id])
        assert result == {"delivered": 0, "failed": 1}
        mock_session.assert_not_called()
        event.refresh_from_db()
        assert event.last_error == WEBHOOK_CREDENTIALS_UNAVAILABLE


def test_integrations_reencrypt_rotates_webhook_encrypted_columns(
    organization, key_pair
):
    """Key rotation re-encrypts encrypted_headers & encrypted_secret cleanly before key retirement."""
    old_key, new_key = key_pair

    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=old_key,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
    ):
        hook = create_webhook(
            {
                "organization": organization,
                "name": "rotate-hook",
                "url": "https://hooks.example.com/rotate",
                "headers": {"X-Rotate-Auth": "rot-header-secret"},
                "secret": "rot-signing-secret",
                "events": ["request.completed"],
            }
        )
        old_headers_blob = bytes(hook.encrypted_headers)
        old_secret_blob = bytes(hook.encrypted_secret)

    # Rotate with new key first, old key second.
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY="",
        INTEGRATION_ENCRYPTION_KEYS=f"{new_key},{old_key}",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
    ):
        columns = ((AgentccWebhook, ("encrypted_headers", "encrypted_secret")),)
        before = reencrypt.count_status(columns=columns)
        assert before["remaining"]["total"] == 2
        assert before["undecryptable"]["total"] == 0

        summary = reencrypt.run(columns=columns)
        assert summary["migrated"] == 2
        assert summary["remaining"] == 0
        assert summary["undecryptable"] == 0

        hook.refresh_from_db()
        assert bytes(hook.encrypted_headers) != old_headers_blob
        assert bytes(hook.encrypted_secret) != old_secret_blob
        assert CredentialManager.on_newest_key(bytes(hook.encrypted_headers))
        assert CredentialManager.on_newest_key(bytes(hook.encrypted_secret))

    # Retire the old key completely; delivery material must still authenticate & deliver.
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=new_key,
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
    ):
        hook.refresh_from_db()
        material = load_delivery_material(hook)
        assert material.headers == {"X-Rotate-Auth": "rot-header-secret"}
        assert material.secret == "rot-signing-secret"

        event = AgentccWebhookEvent.objects.create(
            organization=organization,
            webhook=hook,
            event_type="request.completed",
            payload={"rotated": True},
            status=AgentccWebhookEvent.PENDING,
        )
        mock_resp = MagicMock(status_code=200)
        mock_session = MagicMock()
        mock_session.post.return_value = mock_resp
        with (
            patch("agentcc.services.webhook_delivery.ensure_public_http_url"),
            patch(
                "agentcc.services.webhook_delivery.build_ssrf_safe_session",
                return_value=mock_session,
            ),
        ):
            res = deliver_webhook_events(event_ids=[event.id])
        assert res == {"delivered": 1, "failed": 0}
        sent_headers = mock_session.post.call_args.kwargs["headers"]
        assert sent_headers["X-Rotate-Auth"] == "rot-header-secret"
