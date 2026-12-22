"""Backfill of webhook credentials saved before encrypted storage (migration 0058)."""

import importlib
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from django.apps import apps as global_apps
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
    lines = []
    counts = backfill.encrypt_legacy_webhook_credentials(
        AgentccWebhook, write=lines.append
    )
    return counts, lines


def _reload(row):
    return AgentccWebhook._base_manager.get(pk=row.pk)


def _assert_no_values(lines, *rows):
    text = "\n".join(lines)
    for forbidden in (FAKE_SECRET, FAKE_HEADER_VALUE, "X-Fake-Auth", "hooks.example"):
        assert forbidden not in text
    for row in rows:
        assert str(row.pk) not in text


def test_dict_headers_and_secret_are_encrypted_and_still_deliver(
    organization, stable_key
):
    row = _legacy(organization, "dict-shape")

    counts, lines = _run()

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
    _assert_no_values(lines, row)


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

    counts, _ = _run()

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

    counts, lines = _run()

    assert counts["skipped_no_address"] == 1
    assert is_legacy_plaintext_row(_reload(row))
    _assert_no_values(lines, row)


def test_soft_deleted_rows_are_encrypted_too(organization, stable_key):
    row = _legacy(organization, "soft-deleted")
    AgentccWebhook._base_manager.filter(pk=row.pk).update(deleted=True)

    counts, _ = _run()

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

    counts, _ = _run()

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

    counts, _ = _run()

    second = _reload(row)
    assert counts["converted"] == 0
    assert bytes(second.encrypted_headers) == bytes(first.encrypted_headers)
    assert bytes(second.encrypted_secret) == bytes(first.encrypted_secret)


def test_more_rows_than_one_batch(organization, stable_key, monkeypatch):
    monkeypatch.setattr(backfill, "BATCH_SIZE", 2)
    rows = [_legacy(organization, f"batch-{index}") for index in range(5)]

    counts, lines = _run()

    assert counts["converted"] == 5
    for row in rows:
        assert load_delivery_material(_reload(row)).secret == FAKE_SECRET
    _assert_no_values(lines, *rows)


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


@pytest.mark.parametrize(
    "key_settings",
    [
        {"INTEGRATION_ENCRYPTION_KEY": ""},
        {
            "INTEGRATION_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL": True,
        },
        {"INTEGRATION_ENCRYPTION_KEY": "not-a-fernet-key"},
    ],
    ids=["no-key", "ephemeral-key", "malformed-key"],
)
def test_without_a_stable_key_nothing_is_written(organization, key_settings):
    row = _legacy(organization, "no-stable-key")
    settings = {
        "INTEGRATION_ENCRYPTION_KEYS": "",
        "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": "",
        "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL": False,
        **key_settings,
    }
    with override_settings(**settings):
        counts, lines = _run()
        with pytest.raises(CommandError):
            call_command("agentcc_encrypt_webhook_credentials")

    assert counts["left_without_key"] == 1
    assert "converted" not in counts
    assert is_legacy_plaintext_row(_reload(row))
    assert read_delivery_material(_reload(row)).secret == FAKE_SECRET
    _assert_no_values(lines, row)


def test_nothing_to_do_needs_no_key(organization):
    with override_settings(
        INTEGRATION_ENCRYPTION_KEY="", INTEGRATION_ENCRYPTION_KEYS=""
    ):
        counts, lines = _run()
    assert not counts
    assert lines == []


def test_migration_function_converts_with_the_historical_model(
    organization, stable_key, capsys
):
    row = _legacy(organization, "via-migration")
    migration = importlib.import_module(
        "agentcc.migrations.0058_encrypt_legacy_webhook_credentials"
    )
    editor = SimpleNamespace(connection=SimpleNamespace(alias="default"))

    migration.encrypt_legacy_webhook_credentials(global_apps, editor)

    assert load_delivery_material(_reload(row)).secret == FAKE_SECRET
    _assert_no_values([capsys.readouterr().out], row)


def test_management_command_converts_and_prints_counts_only(
    organization, stable_key, capsys
):
    row = _legacy(organization, "via-command")

    call_command("agentcc_encrypt_webhook_credentials")
    call_command("agentcc_encrypt_webhook_credentials")

    out = capsys.readouterr().out
    assert "converted 1" in out
    assert "nothing left to encrypt" in out
    assert load_delivery_material(_reload(row)).secret == FAKE_SECRET
    _assert_no_values([out], row)
