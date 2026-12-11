"""Unit tests for integration credential key rotation and ``integrations_reencrypt``.

Proves:
- Write stored integration credentials under key A -> rotate configuration to [B, A] ->
  run ``manage.py integrations_reencrypt`` (reports exact migrated count and 0 remaining) ->
  remove key A (keep only [B]) -> every read still succeeds cleanly.
- Bad/missing encryption key fails closed (``UnreadableCredentials`` /
  ``EncryptionKeyNotConfigured`` / ``CommandError``).
- Resumability across chunks, mid-run interruptions, and ``SKIP LOCKED`` contention.
- Undecryptable rows are counted, left untouched, and fail the command; empty
  disconnected credentials (``b""``) are safely ignored.
- No key material or plaintext credential value appears in stdout or logs.
- ``integrations_reencrypt`` is registered in ``OPERATOR_STARTUP_MUTATION_COMMANDS``
  and enforced by ``ModelHubConfig.ready()`` startup DB mutation guards.
"""

from __future__ import annotations

import logging
import sys
import uuid
from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet, InvalidToken
from django.core.management import CommandError, call_command, get_commands

from integrations.models import IntegrationConnection
from integrations.services import reencrypt
from integrations.services.credentials import (
    CredentialManager,
    EncryptionKeyNotConfigured,
    UnreadableCredentials,
)
from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    STARTUP_SAFE_MANAGEMENT_COMMANDS,
    ModelHubConfig,
    explicit_management_mutation_authorized,
    guarded_management_command,
    operator_startup_mutation_authorized,
)


class _InMemoryQuerySet:
    """Faithful in-memory QuerySet for IntegrationConnection._base_manager unit tests."""

    def __init__(self, store: _InMemoryConnectionStore, rows: list[SimpleNamespace]):
        self._store = store
        self._rows = list(rows)
        self._skip_locked = False
        self._values_field: str | None = None

    def using(self, alias: str):
        return self

    def select_for_update(self, *, skip_locked: bool = False):
        clone = self._clone()
        clone._skip_locked = skip_locked
        return clone

    def filter(self, **kwargs):
        rows = self._rows
        for key, value in kwargs.items():
            if key == "pk":
                rows = [r for r in rows if r.pk == value]
            elif key == "pk__gt":
                rows = [r for r in rows if r.pk > value]
            elif key.endswith("__isnull"):
                field = key[: -len("__isnull")]
                if value:
                    rows = [r for r in rows if getattr(r, field) is None]
                else:
                    rows = [r for r in rows if getattr(r, field) is not None]
            else:
                raise AssertionError(f"Unsupported filter kwarg in test store: {key}")
        clone = self._clone(rows)
        return clone

    def order_by(self, field: str):
        assert field == "pk"
        return self._clone(sorted(self._rows, key=lambda r: r.pk))

    def only(self, *fields):
        return self._clone()

    def values_list(self, field: str, flat: bool = False):
        assert flat is True
        clone = self._clone()
        clone._values_field = field
        return clone

    def iterator(self, chunk_size: int = 500):
        assert chunk_size >= 1
        assert self._values_field is not None
        for row in self._rows:
            yield getattr(row, self._values_field)

    def update(self, **fields) -> int:
        self._store.update_calls += 1
        updated = 0
        for row in self._rows:
            for k, v in fields.items():
                setattr(row, k, v)
            updated += 1
        return updated

    def __getitem__(self, item):
        rows = self._rows
        if self._skip_locked and self._store.locked_pks:
            rows = [r for r in rows if r.pk not in self._store.locked_pks]
        if isinstance(item, slice):
            return self._clone(rows[item])
        return rows[item]

    def __iter__(self):
        return iter(self._rows)

    def _clone(self, rows=None):
        clone = _InMemoryQuerySet(
            self._store, self._rows if rows is None else list(rows)
        )
        clone._skip_locked = self._skip_locked
        clone._values_field = self._values_field
        return clone


class _InMemoryConnectionStore:
    """In-memory replacement for IntegrationConnection._base_manager."""

    def __init__(self):
        self.rows: list[SimpleNamespace] = []
        self.locked_pks: set[uuid.UUID] = set()
        self.update_calls = 0

    def add(self, encrypted_credentials: bytes | None, *, pk: uuid.UUID | None = None):
        row = SimpleNamespace(
            pk=pk or uuid.uuid4(),
            encrypted_credentials=encrypted_credentials,
        )
        self.rows.append(row)
        return row

    def using(self, alias: str):
        return _InMemoryQuerySet(self, self.rows)


@pytest.fixture
def connection_store(monkeypatch):
    store = _InMemoryConnectionStore()
    fake_model = SimpleNamespace(
        _meta=IntegrationConnection._meta,
        _base_manager=store,
    )
    monkeypatch.setattr(
        reencrypt, "COLUMNS", ((fake_model, ("encrypted_credentials",)),)
    )
    monkeypatch.setattr(reencrypt.router, "db_for_write", lambda model: "default")
    monkeypatch.setattr(reencrypt.router, "db_for_read", lambda model: "default")
    monkeypatch.setattr(
        reencrypt.transaction, "atomic", lambda using=None: nullcontext()
    )
    return store


def _configure_keys(settings, mode: str, primary: str, previous: str | None = None):
    """Apply key configuration under each of the 3 supported rotation modes."""
    settings.INTEGRATION_ENCRYPTION_KEYS = ""
    settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
    if mode == "keys_list":
        settings.INTEGRATION_ENCRYPTION_KEY = ""
        settings.INTEGRATION_ENCRYPTION_KEYS = (
            f"{primary},{previous}" if previous else primary
        )
    elif mode == "comma_single":
        settings.INTEGRATION_ENCRYPTION_KEY = (
            f"{primary},{previous}" if previous else primary
        )
    elif mode == "previous_keys":
        settings.INTEGRATION_ENCRYPTION_KEY = primary
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = previous or ""
    else:
        raise AssertionError(f"Unknown mode: {mode}")


# ---------------------------------------------------------------------------
# End-to-end key rotation lifecycle via integrations_reencrypt
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestIntegrationsReencryptLifecycle:
    @pytest.mark.parametrize("mode", ["keys_list", "comma_single", "previous_keys"])
    def test_write_under_a_rotate_to_b_a_reencrypt_remove_a_reads_succeed(
        self, settings, connection_store, caplog, mode
    ):
        """Full rotation proof across all 3 multi-key configuration modes."""
        caplog.set_level(logging.DEBUG)
        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()

        # 1. Write credentials under key A.
        settings.INTEGRATION_ENCRYPTION_KEYS = ""
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
        settings.INTEGRATION_ENCRYPTION_KEY = key_a

        expected_by_pk: dict[uuid.UUID, dict] = {}
        payloads = [
            {
                "platform": "langfuse",
                "public_key": "pk-lf-placeholder-0001",
                "secret_key": "sk-lf-placeholder-0001",
            },
            {"platform": "datadog", "api_key": "dd-placeholder-0002", "site": "us1"},
            {"platform": "slack", "bot_token": "xoxb-placeholder-0003"},
            {
                "platform": "cloud_storage",
                "access_key_id": "placeholder-access-0004",
                "secret_access_key": "placeholder-secret-0004",
            },
            {"platform": "github", "installation_id": "42005"},
        ]
        for payload in payloads:
            blob = CredentialManager.encrypt(payload)
            assert Fernet(key_a.encode()).decrypt(blob)
            with pytest.raises(InvalidToken):
                Fernet(key_b.encode()).decrypt(blob)
            row = connection_store.add(blob)
            expected_by_pk[row.pk] = payload

        # 2. Rotate configuration to [B, A].
        _configure_keys(settings, mode, primary=key_b, previous=key_a)

        # Dry-run reports exact remaining count and writes nothing.
        dry_out = StringIO()
        with pytest.raises(CommandError, match="remain on an older key"):
            call_command("integrations_reencrypt", "--dry-run", stdout=dry_out)
        assert "migrated 0; remaining 5; undecryptable 0" in dry_out.getvalue()
        assert connection_store.update_calls == 0

        # 3. Run integrations_reencrypt in small chunks (proves cursor pagination).
        run_out = StringIO()
        call_command("integrations_reencrypt", "--chunk", "2", stdout=run_out)
        assert "migrated 5; remaining 0; undecryptable 0" in run_out.getvalue()
        assert connection_store.update_calls == 5

        # Re-running is idempotent: 0 migrated, 0 remaining, 0 extra writes.
        rerun_out = StringIO()
        call_command("integrations_reencrypt", stdout=rerun_out)
        assert "migrated 0; remaining 0; undecryptable 0" in rerun_out.getvalue()
        assert connection_store.update_calls == 5

        # 4. Remove key A (keep ONLY [B]): every read still succeeds cleanly.
        _configure_keys(settings, mode, primary=key_b, previous=None)
        for row in connection_store.rows:
            raw = bytes(row.encrypted_credentials)
            # Encrypted under key B, no longer openable with key A.
            assert Fernet(key_b.encode()).decrypt(raw)
            with pytest.raises(InvalidToken):
                Fernet(key_a.encode()).decrypt(raw)
            assert CredentialManager.decrypt(raw) == expected_by_pk[row.pk]
            assert CredentialManager.unreadable(raw) is False
            assert CredentialManager.on_newest_key(raw) is True
            assert CredentialManager.needs_reencryption(raw) is False

        # Verify an unrotated blob or wrong-key blob still raises UnreadableCredentials.
        stray_key = Fernet.generate_key()
        stray_blob = Fernet(stray_key).encrypt(b'{"secret": "stray"}')
        with pytest.raises(UnreadableCredentials):
            CredentialManager.decrypt(stray_blob)
        assert CredentialManager.unreadable(stray_blob) is True

        # Verify no key material or plaintext secret ever leaked to stdout or logs.
        combined_output = (
            dry_out.getvalue()
            + run_out.getvalue()
            + rerun_out.getvalue()
            + "".join(r.getMessage() + repr(r.__dict__) for r in caplog.records)
        )
        for secret in (
            key_a,
            key_b,
            "sk-lf-placeholder-0001",
            "dd-placeholder-0002",
            "xoxb-placeholder-0003",
            "placeholder-secret-0004",
        ):
            assert secret not in combined_output

    def test_resumable_after_partial_interruption(
        self, settings, connection_store, monkeypatch
    ):
        """If interrupted midway, committed chunks stay migrated and a re-run finishes cleanly."""
        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        settings.INTEGRATION_ENCRYPTION_KEYS = key_a
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""

        expected = {}
        for i in range(5):
            payload = {"idx": i, "token": f"placeholder-tok-{i}"}
            row = connection_store.add(CredentialManager.encrypt(payload))
            expected[row.pk] = payload

        settings.INTEGRATION_ENCRYPTION_KEYS = f"{key_b},{key_a}"

        # Simulate failure after the first chunk (2 rows) commits.
        real_rows = reencrypt._rows
        chunk_calls = 0

        def fail_on_second_chunk(model, cols, after, chunk, *, using):
            nonlocal chunk_calls
            chunk_calls += 1
            if chunk_calls == 2:
                raise RuntimeError("simulated mid-run interruption")
            return real_rows(model, cols, after, chunk, using=using)

        monkeypatch.setattr(reencrypt, "_rows", fail_on_second_chunk)
        with pytest.raises(RuntimeError, match="simulated mid-run interruption"):
            reencrypt.run(chunk=2)

        # Restore normal execution: dry-run shows 3 remaining (2 already committed under B).
        monkeypatch.setattr(reencrypt, "_rows", real_rows)
        dry = reencrypt.run(chunk=2, dry_run=True)
        assert (dry["migrated"], dry["remaining"], dry["undecryptable"]) == (0, 3, 0)

        # Resume: migrates only the remaining 3 rows and reports 0 remaining.
        buf = StringIO()
        call_command("integrations_reencrypt", "--chunk", "2", stdout=buf)
        assert "migrated 3; remaining 0; undecryptable 0" in buf.getvalue()

        # Drop key A: all 5 rows decrypt cleanly under key B alone.
        settings.INTEGRATION_ENCRYPTION_KEYS = key_b
        for row in connection_store.rows:
            assert (
                CredentialManager.decrypt(row.encrypted_credentials) == expected[row.pk]
            )

    def test_resumable_after_locked_row_skipped(self, settings, connection_store):
        """A row skipped by SKIP LOCKED is reported as remaining and rotated on re-run."""
        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        settings.INTEGRATION_ENCRYPTION_KEYS = key_a
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""

        rows = [
            connection_store.add(CredentialManager.encrypt({"n": i})) for i in range(3)
        ]
        locked_row = sorted(rows, key=lambda r: r.pk)[1]
        connection_store.locked_pks.add(locked_row.pk)

        settings.INTEGRATION_ENCRYPTION_KEYS = f"{key_b},{key_a}"

        # Pass 1: 2 unlocked rows migrated, 1 locked row still remaining -> CommandError.
        buf1 = StringIO()
        with pytest.raises(CommandError, match="remain on an older key"):
            call_command("integrations_reencrypt", "--chunk", "1", stdout=buf1)
        assert "migrated 2; remaining 1; undecryptable 0" in buf1.getvalue()

        # Unlock and re-run: finishes the remaining 1 row and exits cleanly.
        connection_store.locked_pks.clear()
        buf2 = StringIO()
        call_command("integrations_reencrypt", "--chunk", "1", stdout=buf2)
        assert "migrated 1; remaining 0; undecryptable 0" in buf2.getvalue()

        settings.INTEGRATION_ENCRYPTION_KEYS = key_b
        for i, row in enumerate(rows):
            assert CredentialManager.decrypt(row.encrypted_credentials) == {"n": i}

    def test_undecryptable_and_disconnected_empty_rows_handled_safely(
        self, settings, connection_store
    ):
        """Undecryptable blobs are counted and left untouched; empty disconnected blobs are skipped."""
        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        stray_key = Fernet.generate_key()

        settings.INTEGRATION_ENCRYPTION_KEYS = key_a
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
        row_a1 = connection_store.add(CredentialManager.encrypt({"id": "a1"}))
        row_a2 = connection_store.add(CredentialManager.encrypt({"id": "a2"}))

        settings.INTEGRATION_ENCRYPTION_KEYS = f"{key_b},{key_a}"
        row_b = connection_store.add(CredentialManager.encrypt({"id": "b1"}))
        row_empty = connection_store.add(b"")  # erased by disconnect_integration
        stray_blob = Fernet(stray_key).encrypt(b'{"id": "stray"}')
        row_stray = connection_store.add(stray_blob)

        # Dry-run accurately distinguishes remaining (2) vs undecryptable (1) and ignores empty/newest.
        dry = reencrypt.run(dry_run=True)
        assert dry["migrated"] == 0
        assert dry["remaining"] == 2
        assert dry["undecryptable"] == 1

        # Real run migrates the 2 key-A rows, preserves key-B, empty, and stray rows, and raises CommandError.
        buf = StringIO()
        with pytest.raises(CommandError, match="cannot be decrypted"):
            call_command("integrations_reencrypt", stdout=buf)
        assert "migrated 2; remaining 0; undecryptable 1" in buf.getvalue()

        assert row_empty.encrypted_credentials == b""
        assert row_stray.encrypted_credentials == stray_blob
        assert CredentialManager.on_newest_key(row_a1.encrypted_credentials) is True
        assert CredentialManager.on_newest_key(row_a2.encrypted_credentials) is True
        assert CredentialManager.on_newest_key(row_b.encrypted_credentials) is True

    def test_missing_or_invalid_key_and_bad_chunk_fail_closed(
        self, settings, connection_store
    ):
        """Missing/malformed encryption keys and invalid --chunk fail closed."""
        settings.INTEGRATION_ENCRYPTION_KEYS = ""
        settings.INTEGRATION_ENCRYPTION_KEY = ""
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""

        with pytest.raises(EncryptionKeyNotConfigured):
            reencrypt.run()
        with pytest.raises(CommandError, match="INTEGRATION_ENCRYPTION_KEY"):
            call_command("integrations_reencrypt", stdout=StringIO())

        settings.INTEGRATION_ENCRYPTION_KEY = "not-a-valid-fernet-key"
        with pytest.raises(EncryptionKeyNotConfigured):
            reencrypt.run()
        with pytest.raises(CommandError, match="not a valid Fernet key"):
            call_command("integrations_reencrypt", stdout=StringIO())

        settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
        with pytest.raises(CommandError, match="--chunk"):
            call_command("integrations_reencrypt", "--chunk", "0", stdout=StringIO())
        with pytest.raises(ValueError, match="chunk"):
            reencrypt.run(chunk=0)

    def test_real_django_queryset_builds_uuid_cursor_and_skip_locked(self):
        """Verify default COLUMNS cover every CredentialManager column and real ORM queries compile cleanly."""
        from agentcc.models.email_alert import AgentccEmailAlert
        from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
        from agentcc.models.provider_credential import AgentccProviderCredential

        assert reencrypt.COLUMNS == (
            (IntegrationConnection, ("encrypted_credentials",)),
            (AgentccProviderCredential, ("encrypted_credentials",)),
            (AgentccGuardrailPolicy, ("encrypted_check_configs",)),
            (AgentccEmailAlert, ("encrypted_config",)),
        )
        for model, cols in reencrypt.COLUMNS:
            cursor_pk = uuid.uuid4()
            qs = (
                model._base_manager.using("default")
                .select_for_update(skip_locked=True)
                .filter(pk__gt=cursor_pk)
                .order_by("pk")
                .only("pk", *cols)[:10]
            )
            assert qs.query.select_for_update is True
            assert qs.query.select_for_update_skip_locked is True

            for col in cols:
                count_qs = (
                    model._base_manager.using("default")
                    .filter(**{f"{col}__isnull": False})
                    .values_list(col, flat=True)
                )
                assert count_qs.query.where

    def test_guard_every_credential_manager_encrypted_column_is_registered(self):
        """Guard: fail if any installed Django model defines an encrypted_* BinaryField missing from COLUMNS."""
        from django.apps import apps
        from django.db import models as django_models

        registered = {(model, col) for model, cols in reencrypt.COLUMNS for col in cols}
        discovered = {
            (model, col) for model, cols in reencrypt.discover_columns() for col in cols
        }
        missing = []
        for model in apps.get_models():
            if model._meta.abstract or model._meta.proxy:
                continue
            for field in model._meta.local_fields:
                if isinstance(
                    field, django_models.BinaryField
                ) and field.name.startswith("encrypted_"):
                    if (model, field.name) not in registered:
                        missing.append(f"{model._meta.label}.{field.name}")
                    assert (model, field.name) in discovered
        assert missing == [], (
            f"CredentialManager-encrypted columns missing from reencrypt.COLUMNS: {missing}"
        )

    def test_reencrypt_rotates_all_four_models_and_new_key_alone_decrypts(
        self, settings, monkeypatch
    ):
        """Provider keys, guardrail secrets, email alert configs, and integration creds all survive old-key removal."""
        from agentcc.models.email_alert import AgentccEmailAlert
        from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
        from agentcc.models.provider_credential import AgentccProviderCredential

        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        _configure_keys(settings, "keys_list", key_a)

        model_specs = [
            (IntegrationConnection, "encrypted_credentials", {"api_key": "ic-secret"}),
            (
                AgentccProviderCredential,
                "encrypted_credentials",
                {"api_key": "gw-provider-secret"},
            ),
            (
                AgentccGuardrailPolicy,
                "encrypted_check_configs",
                {"webhook_token": "gr-secret"},
            ),
            (AgentccEmailAlert, "encrypted_config", {"smtp_password": "email-secret"}),
        ]

        stores = {}
        fake_columns = []
        for model, col, secret_payload in model_specs:
            store = _InMemoryConnectionStore()
            blob = CredentialManager.encrypt(secret_payload)
            row = SimpleNamespace(pk=uuid.uuid4(), **{col: blob})
            store.rows.append(row)
            stores[(model, col)] = (store, row, secret_payload)
            fake_model = SimpleNamespace(_meta=model._meta, _base_manager=store)
            fake_columns.append((fake_model, (col,)))

        monkeypatch.setattr(reencrypt, "COLUMNS", tuple(fake_columns))
        monkeypatch.setattr(reencrypt.router, "db_for_write", lambda m: "default")
        monkeypatch.setattr(reencrypt.router, "db_for_read", lambda m: "default")
        monkeypatch.setattr(
            reencrypt.transaction, "atomic", lambda using=None: nullcontext()
        )

        # Rotate to [B, A], run command, verify 4 migrated and 0 remaining.
        _configure_keys(settings, "keys_list", key_b, key_a)
        buf = StringIO()
        call_command("integrations_reencrypt", stdout=buf)
        output = buf.getvalue()
        assert "migrated 4; remaining 0; undecryptable 0" in output
        assert (
            "remove the retired key only once every column encrypted with this key set is covered"
            in output
        )

        # Drop old key A entirely — all 4 models MUST decrypt cleanly under B alone!
        _configure_keys(settings, "keys_list", key_b)
        for (_model, col), (_, row, expected_payload) in stores.items():
            raw = getattr(row, col)
            assert CredentialManager.on_newest_key(raw) is True
            assert CredentialManager.decrypt(raw) == expected_payload


# ---------------------------------------------------------------------------
# Startup DB mutation guard registration (OPERATOR_STARTUP_MUTATION_COMMANDS)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestIntegrationsReencryptStartupMutationGuard:
    COMMAND = "integrations_reencrypt"

    def test_registered_command_and_operator_allowlist_only(self):
        assert get_commands().get(self.COMMAND) == "integrations"
        assert self.COMMAND in OPERATOR_STARTUP_MUTATION_COMMANDS
        assert self.COMMAND not in STARTUP_SAFE_MANAGEMENT_COMMANDS

    @pytest.mark.parametrize(
        "argv",
        [
            ["manage.py", COMMAND],
            ["manage.py", COMMAND, "--dry-run"],
            ["manage.py", COMMAND, "--chunk", "100"],
        ],
    )
    @pytest.mark.parametrize("no_mutations", ["true", "false"])
    def test_hosted_operator_bootstrap_authorizes_command(
        self, monkeypatch, argv, no_mutations
    ):
        monkeypatch.setenv("ENV_TYPE", "production")
        monkeypatch.setenv("CLOUD_DEPLOYMENT", "US")
        monkeypatch.setenv("SERVICE_TYPE", "bootstrap")
        monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "operator")
        monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", no_mutations)
        monkeypatch.setattr(sys, "argv", argv)

        assert guarded_management_command(argv) == self.COMMAND
        assert operator_startup_mutation_authorized(argv) is True
        assert explicit_management_mutation_authorized(argv) is True
        ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()

    @pytest.mark.parametrize(
        "service_type,mode",
        [
            ("backend", "disabled"),
            ("worker", "disabled"),
            ("temporal-worker", "disabled"),
            ("temporal-schedules", "disabled"),
            ("bootstrap", "disabled"),
        ],
    )
    def test_hosted_non_operator_processes_refuse_command(
        self, monkeypatch, service_type, mode
    ):
        monkeypatch.setenv("ENV_TYPE", "production")
        monkeypatch.setenv("CLOUD_DEPLOYMENT", "US")
        monkeypatch.setenv("SERVICE_TYPE", service_type)
        monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", mode)
        monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
        argv = ["manage.py", self.COMMAND]
        monkeypatch.setattr(sys, "argv", argv)

        assert explicit_management_mutation_authorized(argv) is False
        with pytest.raises(RuntimeError, match=f"^{self.COMMAND} is disabled"):
            ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()

    def test_local_explicit_mode_allows_and_guarded_local_mode_refuses(
        self, monkeypatch
    ):
        monkeypatch.setenv("ENV_TYPE", "local")
        monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
        monkeypatch.delenv("SERVICE_TYPE", raising=False)
        monkeypatch.delenv("STARTUP_DB_MUTATION_MODE", raising=False)
        argv = ["manage.py", self.COMMAND]
        monkeypatch.setattr(sys, "argv", argv)

        monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
        assert explicit_management_mutation_authorized(argv) is False
        with pytest.raises(RuntimeError, match=f"^{self.COMMAND} is disabled"):
            ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()

        monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "false")
        assert explicit_management_mutation_authorized(argv) is True
        ModelHubConfig("model_hub", sys.modules["model_hub"]).ready()


@pytest.mark.unit
class TestSettingsMultiKeyStartupValidation:
    """Settings accept valid multi-key rotation env vars and CredentialManager refuses malformed entries."""

    def test_settings_multi_key_env_modes_configure_newest_key_first(self):
        from django.test import override_settings

        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()

        for overrides in (
            {
                "INTEGRATION_ENCRYPTION_KEYS": f"{key_b},{key_a}",
                "INTEGRATION_ENCRYPTION_KEY": "",
                "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": "",
            },
            {
                "INTEGRATION_ENCRYPTION_KEYS": "",
                "INTEGRATION_ENCRYPTION_KEY": f"{key_b},{key_a}",
                "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": "",
            },
            {
                "INTEGRATION_ENCRYPTION_KEYS": "",
                "INTEGRATION_ENCRYPTION_KEY": key_b,
                "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": key_a,
            },
        ):
            with override_settings(**overrides):
                blob = CredentialManager.encrypt({"ok": True})
                assert CredentialManager.on_newest_key(blob) is True
                with override_settings(
                    INTEGRATION_ENCRYPTION_KEYS=key_b,
                    INTEGRATION_ENCRYPTION_KEY="",
                    INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                ):
                    assert CredentialManager.decrypt(blob) == {"ok": True}

    def test_malformed_secondary_key_raises_without_leaking_key_material(self):
        from django.test import override_settings

        key_b = Fernet.generate_key().decode()
        bad = "not-a-fernet-key-secret-value"
        for overrides in (
            {
                "INTEGRATION_ENCRYPTION_KEYS": f"{key_b},{bad}",
                "INTEGRATION_ENCRYPTION_KEY": "",
                "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": "",
            },
            {
                "INTEGRATION_ENCRYPTION_KEYS": "",
                "INTEGRATION_ENCRYPTION_KEY": f"{key_b},{bad}",
                "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": "",
            },
            {
                "INTEGRATION_ENCRYPTION_KEYS": "",
                "INTEGRATION_ENCRYPTION_KEY": key_b,
                "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS": bad,
            },
        ):
            with override_settings(**overrides):
                with pytest.raises(EncryptionKeyNotConfigured) as exc_info:
                    CredentialManager.encrypt({"ok": True})
                assert bad not in str(exc_info.value)
                assert key_b not in str(exc_info.value)
