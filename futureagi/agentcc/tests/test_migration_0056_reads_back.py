"""Exercise the vault move at the real migration's transaction boundary."""

import importlib
import json
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.apps import apps as django_apps
from django.db import connections, migrations
from django.db.migrations.executor import MigrationExecutor
from django.db.models import TextField
from django.db.models.functions import Cast

from accounts.models import Organization
from agentcc.migrations._integration_key_guard import IntegrationKeyRequired
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.credential_manager import decrypt_token
from integrations.services.credentials import CredentialManager

pytestmark = pytest.mark.django_db(transaction=True)

TARGET = ("prism", "0056_mcp_secrets_to_vault")
URL = "https://mcp.readback.example/mcp"
READBACK_REFUSAL = (
    "An MCP secret written to the credential vault did not read back equal, so "
    "prism.0056_mcp_secrets_to_vault changed nothing: no secret was cleared from any "
    "org config. Restore the database from the backup taken before this upgrade, with the "
    "key it was encrypted with, fix the key or the data, and run the upgrade again."
)
KEY_REFUSAL = (
    "INTEGRATION_ENCRYPTION_KEY must be set to a stable Fernet key before this "
    "update: this step encrypts stored secrets in place, and a key made up for "
    "one process cannot read them back. Set it, keep it with your database "
    "backups, and run the update again."
)


def _run():
    executor = MigrationExecutor(connections["default"])
    migration = executor.loader.get_migration(*TARGET)
    state = executor.loader.project_state(TARGET, at_end=False)
    with patch.object(executor, "record_migration"):
        executor.apply_migration(state, migration)


def _run_forwards_alone():
    move = importlib.import_module(f"agentcc.migrations.{TARGET[1]}")
    move.forwards(django_apps, None)


@pytest.fixture
def stable_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


def _version(org, version, mcp, *, active=False, deleted=False):
    return AgentccOrgConfig._base_manager.create(
        organization=org, version=version, is_active=active, deleted=deleted, mcp=mcp
    )


def _snapshot(*orgs):
    # Compare the database's own text representation of each JSONB value.
    configs = AgentccOrgConfig._base_manager.filter(organization__in=orgs)
    return dict(configs.values_list("pk", Cast("mcp", output_field=TextField())))


def _sample(name):
    return f"test-readback-not-a-real-secret-{name}"


def _ng01(value):
    blob = CredentialManager.encrypt({"v": value})
    return "enc::" + (blob.decode("utf-8") if isinstance(blob, bytes) else blob)


def _bearer(value):
    return {"url": URL, "auth": {"type": "bearer", "token": value}}


def _api_key(value, header="X-Test-Key"):
    auth = {"type": "api_key", "key": value}
    if header is not None:
        auth["header"] = header
    return {"url": URL, "auth": auth}


def _inline(value):
    return {
        "mode": "shared",
        "secret": {"type": "api_key", "value": value, "header": "X-Test-Key"},
    }


@contextmanager
def _damage_store():
    # Run the test DDL as an unrecorded schema migration so the database's
    # normal raw-SQL guard stays in place. encrypted_secret is NOT NULL.
    trigger = migrations.Migration("test_0056_vault_trigger", "prism")
    trigger.operations = [
        migrations.RunSQL(
            """
            CREATE FUNCTION test_0056_drop_vault_value() RETURNS trigger AS $$
            BEGIN
                NEW.encrypted_secret := '';
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            """,
            "DROP FUNCTION test_0056_drop_vault_value()",
        ),
        migrations.RunSQL(
            """
            CREATE TRIGGER test_0056_drop_vault_value
            BEFORE INSERT ON agentcc_mcp_credential
            FOR EACH ROW WHEN (NEW.server_id = 'rb-victim')
            EXECUTE FUNCTION test_0056_drop_vault_value()
            """,
            "DROP TRIGGER test_0056_drop_vault_value ON agentcc_mcp_credential",
        ),
    ]
    executor = MigrationExecutor(connections["default"])
    state = executor.loader.project_state(TARGET, at_end=False)
    with patch.object(executor, "record_migration"):
        executor.apply_migration(state, trigger)
    try:
        yield
    finally:
        with patch.object(executor.recorder, "record_unapplied"):
            executor.unapply_migration(state, trigger)


@pytest.mark.usefixtures("stable_key")
@pytest.mark.parametrize("entry", ["executor", "forwards"])
@pytest.mark.parametrize("damage", ["store", "encrypt"])
def test_a_vault_mismatch_leaves_every_org_unchanged(
    damage, entry, monkeypatch, capsys
):
    org_clean, org_victim = sorted(
        [Organization.objects.create(name=f"Readback org {n}") for n in (1, 2)],
        key=lambda org: str(org.pk),
    )
    values = {
        name: _sample(name) for name in ("first", "kept", "victim", "other", "old")
    }
    first_inline = _ng01(values["first"])
    old_inline = _ng01(values["old"])
    _version(
        org_clean, 1, {"servers": {"rb-first": _bearer(first_inline)}}, active=True
    )
    # The first org has a report to print on success, but not if a later org fails.
    _version(
        org_clean,
        2,
        {"servers": {"rb-kept": _api_key(values["kept"], header=None)}},
        deleted=True,
    )
    _version(org_victim, 1, {"servers": {"rb-old": _bearer(old_inline)}})
    _version(
        org_victim,
        2,
        {
            "servers": {
                "rb-victim": _bearer(values["victim"]),
                "rb-other": _bearer(values["other"]),
            },
        },
        active=True,
    )
    before = _snapshot(org_clean, org_victim)
    assert len(before) == 4

    if damage == "encrypt":
        move = importlib.import_module(f"agentcc.migrations.{TARGET[1]}")
        original_encrypter = move._encrypter

        def wrong_encrypter(manager):
            encrypt = original_encrypter(manager)

            def write(value):
                if value == values["victim"]:
                    value = _sample("replacement")
                return encrypt(value)

            return write

        monkeypatch.setattr(move, "_encrypter", wrong_encrypter)
    fault = _damage_store() if damage == "store" else nullcontext()
    # Through the atomic migration, and by forwards alone (its own
    # transaction): the org moved first must be rolled back too.
    run = _run if entry == "executor" else _run_forwards_alone
    with fault, pytest.raises(ValueError) as caught:
        run()

    assert str(caught.value) == READBACK_REFUSAL
    assert _snapshot(org_clean, org_victim) == before
    assert not AgentccMCPCredential._base_manager.filter(
        organization__in=[org_clean, org_victim]
    ).exists()
    out = capsys.readouterr().out
    for value in (*values.values(), first_inline, old_inline, _sample("replacement")):
        assert value not in out
    assert f"{TARGET[1]}: org " not in out


def _seed_twelve_leaves(org):
    active = ("bearer", "api", "inline", "fagi.snake", "fagi.camel", "refused")
    older = ("older-bearer", "older-api", "fagi.older")
    deleted = ("deleted-bearer", "deleted-inline", "fagi.deleted")
    encrypted = {"bearer", "inline", "fagi.camel", "older-api", "fagi.deleted"}
    clear = {key: _sample(key) for key in (*active, *older, *deleted)}
    leaf = {
        key: _ng01(value) if key in encrypted else value for key, value in clear.items()
    }
    _version(
        org,
        1,
        {
            "servers": {
                "older-bearer": _bearer(leaf["older-bearer"]),
                "older-api": _api_key(leaf["older-api"]),
            },
            "managed_tools": {
                "credentials": {"fagi.older": _inline(leaf["fagi.older"])}
            },
        },
    )
    _version(
        org,
        2,
        {
            "servers": {
                "deleted-bearer": _bearer(leaf["deleted-bearer"]),
                "deleted-inline": {
                    "url": URL,
                    "credential": _inline(leaf["deleted-inline"]),
                },
            },
            "managedTools": {
                "credentials": {"fagi.deleted": _inline(leaf["fagi.deleted"])}
            },
        },
        deleted=True,
    )
    _version(
        org,
        3,
        {
            "servers": {
                "bearer": _bearer(leaf["bearer"]),
                "api": _api_key(leaf["api"]),
                "inline": {"url": URL, "credential": _inline(leaf["inline"])},
                "refused": _api_key(leaf["refused"], header=None),
            },
            "managed_tools": {
                "credentials": {"fagi.snake": _inline(leaf["fagi.snake"])}
            },
            "managedTools": {
                "credentials": {"fagi.camel": _inline(leaf["fagi.camel"])}
            },
        },
        active=True,
    )
    expected = {
        key: (value, "active" if key in active and key != "refused" else "revoked")
        for key, value in clear.items()
    }
    return expected, leaf


@pytest.mark.usefixtures("stable_key")
def test_all_twelve_inline_leaves_read_back_from_the_vault():
    org = Organization.objects.create(name="Twelve readback leaves")
    expected, leaves = _seed_twelve_leaves(org)

    _run()

    vault = list(AgentccMCPCredential._base_manager.filter(organization=org))
    assert len(vault) == 12
    by_id = {row.server_id: row for row in vault}
    assert {
        key: (decrypt_token(row.encrypted_secret), row.status)
        for key, row in by_id.items()
    } == expected
    assert "not accepted" in by_id["refused"].label
    configs = list(
        AgentccOrgConfig._base_manager.filter(organization=org).order_by("version")
    )
    assert [(row.version, row.is_active, row.deleted) for row in configs] == [
        (1, False, False),
        (2, False, True),
        (3, True, False),
    ]
    scrubbed = json.dumps([row.mcp for row in configs])
    for key, (value, _) in expected.items():
        assert value not in scrubbed, key
        assert leaves[key] not in scrubbed, key


@pytest.mark.parametrize("shape", ["unset", "ephemeral", "malformed"])
@pytest.mark.parametrize("has_config", [True, False], ids=["with-config", "empty"])
def test_an_invalid_key_is_refused_before_reading_any_config(
    shape, has_config, settings
):
    orgs = []
    configs = AgentccOrgConfig._base_manager
    if has_config:
        orgs = [Organization.objects.create(name="Readback key refusal org")]
        _version(
            orgs[0], 1, {"servers": {"rb-key": _bearer(_sample("key"))}}, active=True
        )
    else:
        assert not configs.exists()
    before = _snapshot(*orgs)

    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = shape == "ephemeral"
    settings.INTEGRATION_ENCRYPTION_KEY = {
        "unset": "",
        "ephemeral": Fernet.generate_key().decode(),
        "malformed": "not-a-fernet-key",
    }[shape]
    touched = []

    def observe(execute, sql, params, many, context):
        for table in ("agentcc_org_config", "agentcc_mcp_credential"):
            if table in sql.lower():
                touched.append(table)
        return execute(sql, params, many, context)

    with (
        connections["default"].execute_wrapper(observe),
        pytest.raises(IntegrationKeyRequired) as caught,
    ):
        _run()

    assert str(caught.value) == KEY_REFUSAL
    assert not touched
    assert configs.count() == len(before)
    assert _snapshot(*orgs) == before
    assert not AgentccMCPCredential._base_manager.exists()
