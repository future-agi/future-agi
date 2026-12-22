"""Backfill of webhook credentials saved before encrypted storage."""

import json
from io import StringIO

import pytest
from cryptography.fernet import Fernet
from django.core.management import CommandError, call_command
from django.test import override_settings

from agentcc.models.webhook import AgentccWebhook
from agentcc.services import webhook_credential_backfill as backfill
from agentcc.services import webhook_credential_storage as codec
from agentcc.services.secret_mask import MASKED_SECRET
from agentcc.services.webhook_credential_access import (
    is_legacy_plaintext_row,
    load_delivery_material,
    read_delivery_material,
    read_masked_headers,
)
from agentcc.services.webhook_credential_updates import create_webhook, update_webhook
from tfc.management.commands.reconcile_oss_upgrade_data import (
    reconcile_all,
    reconcile_webhook_credentials,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

FAKE_SECRET = "fake-signing-value-for-tests"
FAKE_HEADER_VALUE = "fake-header-value-for-tests"


@pytest.fixture
def stable_key():
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        yield


def _legacy(organization, name, **fields):
    values = {
        "url": f"https://hooks.example.com/{name}",
        "secret": FAKE_SECRET,
        "headers": {"X-Fake-Auth": FAKE_HEADER_VALUE},
        "events": ["request.completed"],
    }
    values.update(fields)
    row = AgentccWebhook.objects.create(organization=organization, name=name, **values)
    assert is_legacy_plaintext_row(row)
    return row


def _run():
    return backfill.encrypt_legacy_webhook_credentials()


def _reload(row):
    return AgentccWebhook._base_manager.get(pk=row.pk)


def _assert_no_values(result, *rows):
    text = json.dumps(result)
    for forbidden in (FAKE_SECRET, FAKE_HEADER_VALUE, "X-Fake-Auth", "hooks.example"):
        assert forbidden not in text
    for row in rows:
        assert str(row.pk) not in text


def _edited_by_v1_68(row, **fields):
    """What a v1.68.0 pod writes: it knows only the clear columns."""
    AgentccWebhook._base_manager.filter(pk=row.pk).update(**fields)


def test_dict_headers_and_secret_are_encrypted_and_still_deliver(
    organization, stable_key
):
    row = _legacy(organization, "dict-shape")

    counts = _run()

    stored = _reload(row)
    assert counts["converted"] == 1
    assert stored.credential_storage_version == codec.STORAGE_VERSION
    assert not is_legacy_plaintext_row(stored)
    material = load_delivery_material(stored)
    assert material.headers == {"X-Fake-Auth": FAKE_HEADER_VALUE}
    assert material.secret == FAKE_SECRET
    assert read_masked_headers(stored) == {"X-Fake-Auth": MASKED_SECRET}
    # The clear columns are left for the later drop migration.
    assert stored.secret == FAKE_SECRET
    _assert_no_values(counts, row)


def test_pair_list_headers_encrypt_as_the_mapping_delivery_sends(
    organization, stable_key
):
    row = _legacy(
        organization,
        "pair-shape",
        headers=[["X-Fake-Auth", "first"], ["X-Fake-Auth", FAKE_HEADER_VALUE]],
    )

    _run()

    material = load_delivery_material(_reload(row))
    assert material.headers == {"X-Fake-Auth": FAKE_HEADER_VALUE}


def test_unsupported_header_shape_is_kept_and_still_needs_reentry(
    organization, stable_key
):
    row = _legacy(organization, "odd-shape", headers="not-a-header-map")
    with pytest.raises(codec.WebhookCredentialStorageError) as before:
        read_delivery_material(row)
    assert before.value.code == codec.ErrorCode.NEEDS_REENTRY

    counts = _run()

    stored = _reload(row)
    assert counts["converted"] == 1
    assert counts["needs_reentry"] == 1
    with pytest.raises(codec.WebhookCredentialStorageError) as after:
        read_delivery_material(stored)
    assert after.value.code == codec.ErrorCode.NEEDS_REENTRY
    assert read_masked_headers(stored) == {}


def test_empty_values_are_encrypted_as_empty(organization, stable_key):
    row = _legacy(organization, "empty-values", headers={}, secret="")

    _run()

    material = load_delivery_material(_reload(row))
    assert material.headers == {}
    assert material.secret == ""


def test_row_with_no_address_is_skipped(organization, stable_key):
    row = _legacy(organization, "no-address", url="")

    counts = _run()

    assert counts["skipped_no_address"] == 1
    assert is_legacy_plaintext_row(_reload(row))
    _assert_no_values(counts, row)


def test_soft_deleted_rows_are_encrypted_too(organization, stable_key):
    row = _legacy(organization, "soft-deleted")
    AgentccWebhook._base_manager.filter(pk=row.pk).update(deleted=True)

    counts = _run()

    assert counts["converted"] == 1
    assert not is_legacy_plaintext_row(_reload(row))


def test_already_encrypted_and_mixed_rows_are_not_touched(organization, stable_key):
    current = create_webhook(
        {
            "organization": organization,
            "name": "already-encrypted",
            "url": "https://hooks.example.com/current",
            "headers": {"X-Fake-Auth": FAKE_HEADER_VALUE},
            "secret": FAKE_SECRET,
            "events": ["request.completed"],
        }
    )
    before = _reload(current)
    mixed = _legacy(organization, "mixed-state")
    AgentccWebhook._base_manager.filter(pk=mixed.pk).update(
        encrypted_headers=b"not-empty"
    )

    counts = _run()

    after = _reload(current)
    assert counts["converted"] == 0
    assert bytes(after.encrypted_headers) == bytes(before.encrypted_headers)
    assert bytes(after.encrypted_secret) == bytes(before.encrypted_secret)
    left = _reload(mixed)
    assert left.credential_storage_version == 0
    assert bytes(left.encrypted_secret) == b""


def test_rerun_changes_nothing(organization, stable_key):
    row = _legacy(organization, "rerun")
    _run()
    first = _reload(row)

    counts = _run()

    second = _reload(row)
    assert counts["converted"] == 0
    assert bytes(second.encrypted_headers) == bytes(first.encrypted_headers)
    assert bytes(second.encrypted_secret) == bytes(first.encrypted_secret)


def test_more_rows_than_one_batch(organization, stable_key, monkeypatch):
    monkeypatch.setattr(backfill, "BATCH_SIZE", 2)
    rows = [_legacy(organization, f"batch-{index}") for index in range(5)]

    counts = _run()

    assert counts["converted"] == 5
    for row in rows:
        assert load_delivery_material(_reload(row)).secret == FAKE_SECRET
    _assert_no_values(counts, *rows)


def test_row_converted_by_a_live_write_meanwhile_is_left_alone(
    organization, stable_key
):
    row = _legacy(organization, "live-write")
    stale = _reload(row)
    update_webhook(row, {"secret": "fake-newer-signing-value"})
    counts = backfill.Counter()

    backfill._convert(AgentccWebhook._base_manager.all(), stale, counts)

    assert counts["changed_meanwhile"] == 1
    material = load_delivery_material(_reload(row))
    assert material.secret == "fake-newer-signing-value"


def test_one_row_that_fails_does_not_stop_the_others(
    organization, stable_key, monkeypatch
):
    rows = [_legacy(organization, f"fails-{index}") for index in range(3)]
    bad = sorted(rows, key=lambda row: row.pk)[0]
    real = codec.decrypt_for_delivery

    def fail_one(context, **kwargs):
        if context.webhook_id == str(bad.pk):
            raise codec.WebhookCredentialStorageError(codec.ErrorCode.CRYPTO_FAILURE)
        return real(context, **kwargs)

    monkeypatch.setattr(codec, "decrypt_for_delivery", fail_one)
    result = reconcile_webhook_credentials()

    assert result["status"] == "partial"
    assert result["webhooks_encrypted"] == 2
    assert result["failed_rows"] == 1
    assert is_legacy_plaintext_row(_reload(bad))
    assert read_delivery_material(_reload(bad)).secret == FAKE_SECRET
    _assert_no_values(result, *rows)


@pytest.mark.parametrize(
    ("key_settings", "status"),
    [
        ({"INTEGRATION_ENCRYPTION_KEY": ""}, "skipped_no_key"),
        (
            {
                "INTEGRATION_ENCRYPTION_KEY": Fernet.generate_key().decode(),
                "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL": True,
            },
            "skipped_ephemeral_key",
        ),
        ({"INTEGRATION_ENCRYPTION_KEY": "not-a-fernet-key"}, "skipped_invalid_key"),
    ],
    ids=["no-key", "ephemeral-key", "malformed-key"],
)
def test_without_a_stable_key_nothing_is_written(organization, key_settings, status):
    row = _legacy(organization, "no-stable-key")
    settings = {
        "INTEGRATION_ENCRYPTION_KEYS": "",
        "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": "",
        "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL": False,
        **key_settings,
    }
    with override_settings(**settings):
        result = reconcile_webhook_credentials()

    assert result == {"webhooks_encrypted": 0, "pending_rows": 1, "status": status}
    assert is_legacy_plaintext_row(_reload(row))
    assert read_delivery_material(_reload(row)).secret == FAKE_SECRET


def test_malformed_key_fails_the_command_after_the_summary(organization):
    _legacy(organization, "malformed-command")
    out = StringIO()
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY="not-a-fernet-key",
        INTEGRATION_ENCRYPTION_KEYS="",
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        with pytest.raises(CommandError, match="webhook_credentials"):
            call_command(
                "reconcile_oss_upgrade_data", phase="post-rollout", stdout=out
            )
    assert "webhook_credentials" in json.loads(out.getvalue())["skipped_steps"]


def test_nothing_to_do_needs_no_key(organization):
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY="", INTEGRATION_ENCRYPTION_KEYS=""
    ):
        result = reconcile_webhook_credentials()
    assert result == {"webhooks_encrypted": 0, "status": "clean"}


def test_a_database_without_the_encrypted_columns_is_skipped(monkeypatch):
    monkeypatch.setattr(AgentccWebhook._meta, "db_table", "agentcc_webhook_absent")
    assert reconcile_webhook_credentials() == {
        "webhooks_encrypted": 0,
        "status": "skipped_schema_not_migrated",
    }


def test_edit_by_an_old_pod_during_the_rollout_is_kept(organization, stable_key):
    row = _legacy(organization, "rolling")

    # Pre-upgrade job: older pods may still serve, so nothing is converted.
    assert "webhook_credentials" not in reconcile_all(phase="expand")
    assert is_legacy_plaintext_row(_reload(row))
    _edited_by_v1_68(
        row,
        url="https://hooks.example.com/moved",
        secret="fake-rotated-by-old-pod",
        headers={"X-Fake-Auth": "fake-header-by-old-pod"},
    )
    assert read_delivery_material(_reload(row)).secret == "fake-rotated-by-old-pod"

    # Post-rollout job: the old pod's edit is what gets encrypted.
    summary = reconcile_all(phase="post-rollout")

    assert summary["webhook_credentials"]["webhooks_encrypted"] == 1
    assert summary["webhook_credentials"]["status"] == "encrypted"
    material = load_delivery_material(_reload(row))
    assert material.secret == "fake-rotated-by-old-pod"
    assert material.headers == {"X-Fake-Auth": "fake-header-by-old-pod"}
    assert read_masked_headers(_reload(row)) == {"X-Fake-Auth": MASKED_SECRET}
    _assert_no_values(summary["webhook_credentials"], row)


def test_standalone_upgrade_converts_and_a_rerun_is_clean(organization, stable_key):
    row = _legacy(organization, "standalone")

    first = reconcile_all(phase="all")
    second = reconcile_all(phase="all")

    assert first["webhook_credentials"]["webhooks_encrypted"] == 1
    assert second["webhook_credentials"] == {
        "webhooks_encrypted": 0,
        "status": "clean",
    }
    assert load_delivery_material(_reload(row)).secret == FAKE_SECRET
