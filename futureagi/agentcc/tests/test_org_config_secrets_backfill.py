"""Org-config secrets saved in clear are encrypted in every stored version.

The config writer encrypts the secrets of each version it saves; a version
saved before it did, and every inactive or soft-deleted version, keeps them in
clear. ``encrypt_stored_org_config_secrets`` (run by the post-rollout
reconcile and by ``agentcc_encrypt_org_config_secrets --apply``) encrypts
them as the writer would, leaves everything else as it was, and changes
nothing on a second run.
"""

import copy
import json
from io import StringIO

import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.models.organization import Organization
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.org_config_secrets import (
    INLINE_SECTIONS,
    _decrypt,
    _encrypt,
    decrypt_payload_secrets,
    encrypt_stored_org_config_secrets,
    is_ciphertext,
    iter_secret_slots,
)
from agentcc.tests.gateway_secret_fixtures import secret_sections

SECTIONS = (*INLINE_SECTIONS, "mcp")
PLAIN_ALERT_URL = "https://sink.invalid/hooks/on-call"


@pytest.fixture
def encryption_key(settings, monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEYS", raising=False)
    settings.INTEGRATION_ENCRYPTION_KEYS = key
    settings.INTEGRATION_ENCRYPTION_KEY = key
    settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
    return key


def _sections(value="synthetic-transition-value"):
    sections = json.loads(
        json.dumps(secret_sections()).replace("synthetic-transition-value", value)
    )
    return {name: sections.get(name, {}) for name in SECTIONS}


def _config(org, version, sections, *, is_active=False, deleted=False):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=version,
        is_active=is_active,
        deleted=deleted,
        **copy.deepcopy(sections),
    )


def _stored(config):
    row = AgentccOrgConfig._base_manager.get(pk=config.pk)
    return {name: getattr(row, name) for name in SECTIONS}


def _clear_slot_values(sections):
    inline = {name: copy.deepcopy(sections[name]) for name in INLINE_SECTIONS}
    return {
        slot.pointer: slot.value
        for slot in iter_secret_slots(inline)
        if isinstance(slot.value, str) and slot.value
    }


def _value_at(sections, pointer):
    node = sections
    for part in pointer.strip("/").split("/"):
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node


@pytest.fixture
def stored_versions(db, encryption_key):
    org = Organization.objects.create(name="Backfill org A")
    other = Organization.objects.create(name="Backfill org B")
    sections = _sections()
    return {
        "sections": sections,
        "other_sections": _sections("other-org-value"),
        "old": _config(org, 1, sections),
        "active": _config(org, 2, sections, is_active=True),
        "deleted": _config(org, 3, sections, deleted=True),
        "other": _config(other, 1, _sections("other-org-value"), is_active=True),
    }


@pytest.mark.django_db
def test_every_version_is_encrypted_and_the_rest_left_as_it_was(stored_versions):
    sections = stored_versions["sections"]
    clear = _clear_slot_values(sections)
    assert PLAIN_ALERT_URL not in clear.values()
    assert len(clear) > 10

    counts = encrypt_stored_org_config_secrets()

    assert counts["rows_encrypted"] == 4
    assert counts["values_encrypted"] == 4 * len(clear)
    for name in ("old", "active", "deleted", "other"):
        original = stored_versions["other_sections"] if name == "other" else sections
        stored = _stored(stored_versions[name])
        for pointer, value in _clear_slot_values(original).items():
            leaf = _value_at(stored, pointer)
            assert leaf != value
            assert is_ciphertext(leaf)
            assert _decrypt(leaf) == value
        # The mcp section is the vault's: never touched here.
        assert stored["mcp"] == original["mcp"]
        # Non-secret fields and a URL that carries no credential stay.
        assert stored["cache"]["redis"]["address"] == "127.0.0.1:9"
        assert stored["alerting"]["channels"][1]["url"] == PLAIN_ALERT_URL
        # The push sends the same clear values as before.
        pushed = decrypt_payload_secrets(copy.deepcopy(stored))
        for section in INLINE_SECTIONS:
            assert pushed[section] == original[section]


@pytest.mark.django_db
def test_one_org_stores_one_ciphertext_per_value(stored_versions):
    encrypt_stored_org_config_secrets(batch_size=1)

    pointer = "/cache/redis/password"
    org_a = {
        _value_at(_stored(stored_versions[name]), pointer)
        for name in ("old", "active", "deleted")
    }
    assert len(org_a) == 1
    # Within one version, every leaf holding the same value holds one blob.
    active = _stored(stored_versions["active"])
    same_value = [
        p
        for p, value in _clear_slot_values(stored_versions["sections"]).items()
        if value == "synthetic-transition-value"
    ]
    assert len(same_value) > 5
    assert {_value_at(active, p) for p in same_value} == org_a
    other = _value_at(_stored(stored_versions["other"]), pointer)
    assert other not in org_a


@pytest.mark.django_db
def test_second_run_changes_nothing(stored_versions):
    encrypt_stored_org_config_secrets(batch_size=2)
    names = ("old", "active", "deleted", "other")
    before = {name: _stored(stored_versions[name]) for name in names}

    counts = encrypt_stored_org_config_secrets(batch_size=2)

    assert counts == {"rows_scanned": 4, "rows_encrypted": 0, "values_encrypted": 0}
    after = {name: _stored(stored_versions[name]) for name in before}
    assert after == before


@pytest.mark.django_db
def test_dry_run_counts_and_writes_nothing(stored_versions):
    before = _stored(stored_versions["old"])

    counts = encrypt_stored_org_config_secrets(dry_run=True)

    clear = _clear_slot_values(stored_versions["sections"])
    assert counts == {
        "rows_scanned": 4,
        "rows_encrypted": 4,
        "values_encrypted": 4 * len(clear),
    }
    assert _stored(stored_versions["old"]) == before


@pytest.mark.django_db
def test_stored_ciphertext_kept_and_enc_prefixed_clear_value_encrypted(
    db, encryption_key
):
    org = Organization.objects.create(name="Backfill org C")
    readable = _encrypt("kept")
    foreign = (
        "enc::"
        + Fernet(Fernet.generate_key())
        .encrypt(json.dumps({"v": "other key"}).encode())
        .decode()
    )
    config = _config(
        org,
        1,
        {
            "cache": {
                "redis": {"address": "127.0.0.1:9", "password": readable},
                "s3": {"secret_access_key": foreign},
            },
            "a2a": {
                "agents": [
                    {"url": "https://sink.invalid", "auth": {"token": "enc::hunter2"}}
                ]
            },
        },
        is_active=True,
    )

    counts = encrypt_stored_org_config_secrets()

    assert counts["values_encrypted"] == 1
    stored = _stored(config)
    assert stored["cache"]["redis"]["password"] == readable
    assert stored["cache"]["s3"]["secret_access_key"] == foreign
    token = stored["a2a"]["agents"][0]["auth"]["token"]
    assert token != "enc::hunter2"
    assert _decrypt(token) == "enc::hunter2"


@pytest.mark.django_db
def test_command_dry_run_then_apply(stored_versions):
    out = StringIO()
    call_command("agentcc_encrypt_org_config_secrets", stdout=out)
    report = json.loads(out.getvalue())
    assert report["mode"] == "dry_run"
    assert report["rows_encrypted"] == 4
    assert "synthetic-transition-value" not in out.getvalue()
    assert not is_ciphertext(
        _stored(stored_versions["active"])["cache"]["redis"]["password"]
    )

    out = StringIO()
    call_command("agentcc_encrypt_org_config_secrets", "--apply", stdout=out)
    report = json.loads(out.getvalue())
    assert report["mode"] == "apply"
    assert report["rows_encrypted"] == 4
    assert is_ciphertext(
        _stored(stored_versions["active"])["cache"]["redis"]["password"]
    )

    out = StringIO()
    call_command("agentcc_encrypt_org_config_secrets", "--apply", stdout=out)
    assert json.loads(out.getvalue())["values_encrypted"] == 0


@pytest.mark.django_db
def test_command_apply_without_a_key_writes_nothing(stored_versions, settings):
    settings.INTEGRATION_ENCRYPTION_KEYS = ""
    settings.INTEGRATION_ENCRYPTION_KEY = ""
    before = _stored(stored_versions["active"])

    with pytest.raises(CommandError, match="nothing was encrypted"):
        call_command("agentcc_encrypt_org_config_secrets", "--apply", stdout=StringIO())

    assert _stored(stored_versions["active"]) == before


@pytest.mark.django_db
def test_post_rollout_reconcile_encrypts_then_reports_clean(stored_versions):
    from tfc.management.commands.reconcile_oss_upgrade_data import reconcile_all

    expand = reconcile_all(phase="expand")
    assert "org_config_secrets" not in expand
    assert not is_ciphertext(
        _stored(stored_versions["old"])["cache"]["redis"]["password"]
    )

    summary = reconcile_all(phase="post-rollout")
    assert summary["org_config_secrets"]["status"] == "encrypted"
    assert summary["org_config_secrets"]["rows_encrypted"] == 4
    assert "org_config_secrets" not in summary["skipped_steps"]
    assert is_ciphertext(_stored(stored_versions["old"])["cache"]["redis"]["password"])

    again = reconcile_all(phase="post-rollout")
    assert again["org_config_secrets"] == {
        "status": "clean",
        "rows_encrypted": 0,
        "values_encrypted": 0,
    }


@pytest.mark.django_db
def test_reconcile_skips_without_a_persistent_key(
    stored_versions, settings, monkeypatch
):
    from tfc.management.commands import reconcile_oss_upgrade_data as reconcile_mod

    before = _stored(stored_versions["old"])
    monkeypatch.setattr(reconcile_mod, "_is_ephemeral_integration_key", lambda: True)
    result = reconcile_mod.reconcile_org_config_secrets()
    assert result["status"] == "skipped_ephemeral_key"
    assert result["pending_rows"] == 4
    assert _stored(stored_versions["old"]) == before

    monkeypatch.setattr(reconcile_mod, "_is_ephemeral_integration_key", lambda: False)
    settings.INTEGRATION_ENCRYPTION_KEYS = ""
    settings.INTEGRATION_ENCRYPTION_KEY = ""
    result = reconcile_mod.reconcile_org_config_secrets()
    assert result["status"] == "skipped_no_encryption_key"
    assert result["values_encrypted"] == 0
    assert _stored(stored_versions["old"]) == before


def test_command_may_run_in_an_operator_job():
    from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS

    assert "agentcc_encrypt_org_config_secrets" in OPERATOR_STARTUP_MUTATION_COMMANDS
