"""Encrypted org-config secrets survive a rotation of the encryption keys.

``agentcc_encrypt_org_config_secrets --apply`` and every config save replace
clear secrets with ciphertext, so the encryption keys become the only way to
read them. ``integrations_reencrypt`` is what an operator runs before removing
an old key: it must move these leaves to the newest key in every config
version, and must not report success while one is left behind.
"""

import copy
import json
from io import StringIO
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.models.organization import Organization
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import _build_payload
from agentcc.services.org_config_secrets import (
    INLINE_SECTIONS,
    SECRET_SECTIONS,
    _encrypt,
    encrypt_stored_org_config_secrets,
    is_ciphertext,
    iter_secret_slots,
)
from agentcc.services.org_config_writer import write_config_version_with
from agentcc.tests.gateway_secret_fixtures import encrypted_sections
from agentcc.tests.test_org_config_stored_ciphertext import (
    ENCRYPTED_LEAVES,
    SECTIONS,
    _leaf,
)
from integrations.services import reencrypt
from integrations.services.credentials import CredentialManager

pytestmark = pytest.mark.django_db

OLD_KEY = Fernet.generate_key().decode("ascii")
NEW_KEY = Fernet.generate_key().decode("ascii")


@pytest.fixture
def use_keys(settings, monkeypatch):
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", raising=False)
    settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False

    def use(*keys):
        settings.INTEGRATION_ENCRYPTION_KEYS = ",".join(keys)
        settings.INTEGRATION_ENCRYPTION_KEY = keys[0]

    use(OLD_KEY)
    return use


@pytest.fixture
def org(db, use_keys):
    return Organization.objects.create(name="Key rotation org")


def _create(org, version, sections=SECTIONS, *, is_active=False, deleted=False):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=version,
        is_active=is_active,
        deleted=deleted,
        **copy.deepcopy(sections),
    )


@pytest.fixture
def versions(org):
    """An inactive, an active and a soft-deleted version, saved in clear."""
    return [
        _create(org, 1),
        _create(org, 2, is_active=True),
        _create(org, 3, deleted=True),
    ]


def _row(config):
    return AgentccOrgConfig._base_manager.get(pk=config.pk)


def _stored(config, names=SECRET_SECTIONS):
    row = _row(config)
    return {name: getattr(row, name) for name in names}


def _payloads(configs):
    # The version number is all that tells the payloads of the versions apart.
    return [_build_payload(c.organization_id, _row(c)) for c in configs]


def _tokens(config):
    return [
        slot.value
        for slot in iter_secret_slots(_stored(config))
        if is_ciphertext(slot.value)
    ]


def _reencrypt(*args):
    out = StringIO()
    if "--dry-run" not in args:
        args = (*args, "--external-readers-updated")
    call_command("integrations_reencrypt", *args, stdout=out)
    return out.getvalue()


def _org_config_counts(status):
    prefix = "agentcc_org_config."
    return {
        name.removeprefix(prefix): count
        for name, count in status.items()
        if name.startswith(prefix)
    }


def test_backfilled_secrets_reach_the_gateway_after_the_old_key_is_removed(
    versions, use_keys
):
    sent = _payloads(versions)
    call_command("agentcc_encrypt_org_config_secrets", "--apply", stdout=StringIO())
    assert _payloads(versions) == sent

    use_keys(NEW_KEY, OLD_KEY)
    # Three versions, each with 4 cache, 1 a2a, 1 audit and 3 alerting secrets.
    dry = reencrypt.run(dry_run=True)
    assert _org_config_counts(dry["remaining_by_column"]) == {
        "cache": 12,
        "a2a": 3,
        "audit": 3,
        "alerting": 9,
        "mcp": 0,
    }
    with pytest.raises(CommandError, match="do NOT remove the previous"):
        _reencrypt("--dry-run")

    report = _reencrypt("--chunk", "2")
    assert f"migrated {3 * len(ENCRYPTED_LEAVES)}; remaining 0;" in report
    for name in SECRET_SECTIONS:
        assert f"agentcc_org_config.{name}" in report
    assert "clear-1" not in report

    use_keys(NEW_KEY)
    assert _payloads(versions) == sent
    for payload in sent:
        for path in ENCRYPTED_LEAVES:
            assert _leaf(payload, path) == _leaf(SECTIONS, path), path
    for config in versions:
        assert len(_tokens(config)) == len(ENCRYPTED_LEAVES)


def test_without_the_reencryption_the_removed_key_takes_the_secrets_with_it(
    versions, use_keys
):
    encrypt_stored_org_config_secrets()

    use_keys(NEW_KEY)

    payload = _payloads(versions)[1]
    assert "password" not in payload["cache"]["redis"]
    # The rotation command says so rather than reporting success.
    with pytest.raises(CommandError, match="cannot be decrypted"):
        _reencrypt()
    status = reencrypt.count_status()
    assert _org_config_counts(status["undecryptable"]) == {
        "cache": 12,
        "a2a": 3,
        "audit": 3,
        "alerting": 9,
        "mcp": 0,
    }


def test_a_version_a_config_save_encrypted_is_moved_too(versions, use_keys):
    org = versions[1].organization
    with patch("agentcc.services.config_push.get_gateway_client"):
        config, _ = write_config_version_with(
            org, lambda cfg: None, ledger_status="unknown"
        )
    sent = _payloads([config])
    assert len(_tokens(config)) == len(ENCRYPTED_LEAVES)

    use_keys(NEW_KEY, OLD_KEY)
    assert "remaining 0; undecryptable 0" in _reencrypt()

    use_keys(NEW_KEY)
    assert _payloads([config]) == sent


def test_every_kind_of_secret_leaf_is_moved(org, use_keys):
    # Both spellings of each key, every vector store, and MCP leaves an older
    # release stored encrypted.
    config = _create(org, 1, encrypted_sections(OLD_KEY), is_active=True)
    before = _tokens(config)
    assert len(before) > 20

    use_keys(NEW_KEY, OLD_KEY)
    _reencrypt()

    after = _tokens(config)
    assert len(after) == len(before)
    for token in after:
        assert CredentialManager.on_newest_key(token.removeprefix("enc::").encode())


def test_a_second_run_moves_nothing(versions, use_keys):
    encrypt_stored_org_config_secrets()
    use_keys(NEW_KEY, OLD_KEY)
    _reencrypt()
    stored = [_stored(config) for config in versions]

    assert "migrated 0; remaining 0; undecryptable 0" in _reencrypt()

    assert [_stored(config) for config in versions] == stored


def test_leaves_that_shared_one_ciphertext_still_share_one(versions, use_keys):
    # A read-back mask is a fingerprint of the ciphertext.
    encrypt_stored_org_config_secrets()
    before = [_tokens(config) for config in versions]
    assert before[0] == before[1] == before[2]

    use_keys(NEW_KEY, OLD_KEY)
    _reencrypt("--chunk", "1")

    after = [_tokens(config) for config in versions]
    assert after[0] == after[1] == after[2]
    assert not set(after[0]) & set(before[0])


def test_clear_values_and_unreadable_tokens_are_left_as_they_are(org, use_keys):
    foreign = (
        "enc::"
        + Fernet(Fernet.generate_key())
        .encrypt(json.dumps({"v": "other key"}).encode())
        .decode()
    )
    config = _create(
        org,
        1,
        {
            "cache": {
                "redis": {"address": "127.0.0.1:9", "password": _encrypt("kept")},
                "s3": {"bucket": "b", "secret_access_key": foreign},
            },
            # In clear, though it starts like stored ciphertext.
            "a2a": {
                "agents": [
                    {"url": "https://sink.invalid", "auth": {"token": "enc::hunter2"}}
                ]
            },
            "audit": {
                "sinks": [
                    {
                        "url": "https://sink.invalid",
                        "headers": {"Authorization": "clear-value"},
                    }
                ]
            },
        },
        is_active=True,
    )
    before = _stored(config, INLINE_SECTIONS)

    use_keys(NEW_KEY, OLD_KEY)
    with pytest.raises(CommandError, match="cannot be decrypted"):
        _reencrypt()

    after = _stored(config, INLINE_SECTIONS)
    password = after["cache"]["redis"].pop("password")
    assert password != before["cache"]["redis"].pop("password")
    assert CredentialManager.on_newest_key(password.removeprefix("enc::").encode())
    assert after == before
    status = reencrypt.count_status()
    assert _org_config_counts(status["remaining"]) == dict.fromkeys(SECRET_SECTIONS, 0)
    assert _org_config_counts(status["undecryptable"]) == {
        **dict.fromkeys(SECRET_SECTIONS, 0),
        "cache": 1,
    }


def test_a_version_locked_by_a_save_is_reported_as_remaining(
    versions, use_keys, monkeypatch
):
    # A row another session holds is skipped (SELECT ... FOR UPDATE SKIP LOCKED).
    encrypt_stored_org_config_secrets()
    use_keys(NEW_KEY, OLD_KEY)
    locked = versions[1].pk
    rows = reencrypt._rows

    def rows_not_locked(*args, **kwargs):
        return [row for row in rows(*args, **kwargs) if row.pk != locked]

    monkeypatch.setattr(reencrypt, "_rows", rows_not_locked)
    with pytest.raises(CommandError, match="do NOT remove the previous"):
        _reencrypt()
    remaining = reencrypt.count_status()["remaining"]
    assert sum(_org_config_counts(remaining).values()) == len(ENCRYPTED_LEAVES)

    monkeypatch.setattr(reencrypt, "_rows", rows)
    assert f"migrated {len(ENCRYPTED_LEAVES)}; remaining 0" in _reencrypt()
