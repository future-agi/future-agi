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

# A run that rewrites values needs this confirmation; --dry-run does not.
CONFIRM = "--external-readers-updated"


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
        call_command("integrations_reencrypt", "--chunk", "2", CONFIRM, stdout=run_out)
        assert "migrated 5; remaining 0; undecryptable 0" in run_out.getvalue()
        assert connection_store.update_calls == 5

        # Re-running is idempotent: 0 migrated, 0 remaining, 0 extra writes.
        rerun_out = StringIO()
        call_command("integrations_reencrypt", CONFIRM, stdout=rerun_out)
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
        call_command("integrations_reencrypt", "--chunk", "2", CONFIRM, stdout=buf)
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
            call_command("integrations_reencrypt", "--chunk", "1", CONFIRM, stdout=buf1)
        assert "migrated 2; remaining 1; undecryptable 0" in buf1.getvalue()

        # Unlock and re-run: finishes the remaining 1 row and exits cleanly.
        connection_store.locked_pks.clear()
        buf2 = StringIO()
        call_command("integrations_reencrypt", "--chunk", "1", CONFIRM, stdout=buf2)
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
            call_command("integrations_reencrypt", CONFIRM, stdout=buf)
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
            call_command("integrations_reencrypt", CONFIRM, stdout=StringIO())

        settings.INTEGRATION_ENCRYPTION_KEY = "not-a-valid-fernet-key"
        with pytest.raises(EncryptionKeyNotConfigured):
            reencrypt.run()
        with pytest.raises(CommandError, match="not a valid Fernet key"):
            call_command("integrations_reencrypt", CONFIRM, stdout=StringIO())

        settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
        with pytest.raises(CommandError, match="--chunk"):
            call_command("integrations_reencrypt", "--chunk", "0", stdout=StringIO())
        with pytest.raises(ValueError, match="chunk"):
            reencrypt.run(chunk=0)

    def test_a_rewriting_run_needs_external_readers_confirmed(
        self, settings, connection_store, monkeypatch
    ):
        """Without --external-readers-updated a run that would rewrite refuses before
        it reads or writes a row; --dry-run and the count need no confirmation."""
        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        _configure_keys(settings, "keys_list", key_a)
        row = connection_store.add(CredentialManager.encrypt({"n": "placeholder"}))
        stored = row.encrypted_credentials
        _configure_keys(settings, "keys_list", key_b, key_a)

        runs = []
        real_run = reencrypt.run

        def recording_run(**kwargs):
            runs.append(kwargs)
            return real_run(**kwargs)

        monkeypatch.setattr(reencrypt, "run", recording_run)

        with pytest.raises(CommandError, match="span collector deployment") as refused:
            call_command("integrations_reencrypt", stdout=StringIO())
        assert CONFIRM in str(refused.value)
        assert runs == []
        assert connection_store.update_calls == 0
        assert row.encrypted_credentials == stored

        dry = StringIO()
        with pytest.raises(CommandError, match="remain on an older key"):
            call_command("integrations_reencrypt", "--dry-run", stdout=dry)
        assert "migrated 0; remaining 1; undecryptable 0" in dry.getvalue()
        assert reencrypt.count_left()["total"] == 1
        assert connection_store.update_calls == 0

        out = StringIO()
        call_command("integrations_reencrypt", CONFIRM, stdout=out)
        assert "migrated 1; remaining 0; undecryptable 0" in out.getvalue()
        assert CredentialManager.on_newest_key(row.encrypted_credentials) is True

    def test_real_django_queryset_builds_uuid_cursor_and_skip_locked(self):
        """Verify default COLUMNS cover every BinaryField and enc:: TextField CredentialManager column."""
        from django.apps import apps

        from agentcc.models.account_pool import (
            AgentccAccountPoolOAuthConfig,
            AgentccAccountPoolRecord,
        )
        from agentcc.models.api_key import AgentccAPIKey
        from agentcc.models.email_alert import AgentccEmailAlert
        from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
        from agentcc.models.managed_upstream_key import AgentccManagedUpstreamKey
        from agentcc.models.mcp_credential import AgentccMCPCredential
        from agentcc.models.mcp_oauth import AgentccMCPOAuthSigningKey
        from agentcc.models.mcp_upstream_oauth import (
            AgentccMCPConnectState,
            AgentccMCPUpstreamClient,
        )
        from agentcc.models.mcp_vendor import (
            AgentccMCPVendorBinding,
            AgentccMCPVendorCleanup,
            AgentccMCPVendorConnection,
        )
        from agentcc.models.org_config import AgentccOrgConfig
        from agentcc.models.provider_credential import AgentccProviderCredential
        from agentcc.models.siem import AgentccSIEMDestination
        from agentcc.models.webhook import AgentccWebhook
        from model_hub.models.api_key import ApiKey, SecretModel
        from model_hub.models.custom_models import CustomAIModel
        from model_hub.models.remote_eval import RemoteEvalConfig, RemoteEvalJob
        from model_hub.models.version_evaluations import VersionEvaluation
        from simulate.models.agent_definition import ProviderCredentials
        from simulate.models.harness_authoring_meter import HarnessAuthoringKey
        from simulate.models.harness_environment_credentials import (
            HarnessCredentialFile,
            HarnessEnvironmentCredentials,
        )
        from simulate.models.harness_versioning import HarnessAgentVersionRuntime
        from simulate.models.hosted_harness import HostedHarnessSecret
        from simulate.models.rl_session import RlSession
        from tracer.models.bulk_export import BulkExportJob
        from tracer.models.export_schedule import ExportSchedule
        from tracer.models.otlp_forwarding import ProjectOtlpForwarding

        assert reencrypt.COLUMNS == (
            (IntegrationConnection, ("encrypted_credentials",)),
            (AgentccAPIKey, ("encrypted_raw_key",)),
            (AgentccProviderCredential, ("encrypted_credentials",)),
            (AgentccGuardrailPolicy, ("encrypted_check_configs",)),
            (AgentccEmailAlert, ("encrypted_config",)),
            (AgentccAccountPoolOAuthConfig, ("encrypted_client_secret",)),
            (AgentccAccountPoolRecord, ("encrypted_credentials",)),
            (AgentccSIEMDestination, ("encrypted_secret",)),
            (AgentccWebhook, ("encrypted_headers", "encrypted_secret")),
            (AgentccManagedUpstreamKey, ("encrypted_key",)),
            (AgentccMCPCredential, ("encrypted_secret", "encrypted_refresh")),
            (AgentccMCPOAuthSigningKey, ("encrypted_private",)),
            (AgentccMCPConnectState, ("encrypted_verifier",)),
            (AgentccMCPUpstreamClient, ("encrypted_secret",)),
            (AgentccMCPVendorBinding, ("encrypted_bearer",)),
            (
                AgentccMCPVendorConnection,
                ("encrypted_session", "encrypted_endpoint"),
            ),
            (AgentccMCPVendorCleanup, ("encrypted_session",)),
            (ProviderCredentials, ("api_key", "api_secret")),
            (HarnessCredentialFile, ("encrypted_content",)),
            (HarnessEnvironmentCredentials, ("encrypted_environment",)),
            (HostedHarnessSecret, ("encrypted_value",)),
            (HarnessAgentVersionRuntime, ("credential_blob",)),
            (RlSession, ("sandbox_token",)),
            (HarnessAuthoringKey, ("encrypted_key",)),
            (BulkExportJob, ("encrypted_credentials",)),
            (ExportSchedule, ("encrypted_credentials",)),
            (ProjectOtlpForwarding, ("headers_encrypted",)),
            (ApiKey, ("key",)),
            (SecretModel, ("key",)),
            (RemoteEvalConfig, ("encrypted_credentials",)),
            (RemoteEvalJob, ("encrypted_credentials",)),
            (VersionEvaluation, ("encrypted_credential",)),
        )
        assert reencrypt.ENC_JSON_COLUMNS == (
            (ApiKey, "config_json"),
            (CustomAIModel, "key_config"),
        )
        assert reencrypt.ORG_CONFIG_SECRET_COLUMNS == (
            (AgentccOrgConfig, ("cache", "a2a", "audit", "alerting", "mcp")),
        )
        discovered = reencrypt.discover_columns()
        discovered_pairs = {(m, c) for m, cols in discovered for c in cols}
        if apps.is_installed("ee.falcon_ai"):
            mcp_connector = apps.get_model("falcon_ai", "MCPConnector")
            for col in (
                "auth_header_value",
                "oauth_client_secret",
                "oauth_access_token",
                "oauth_refresh_token",
            ):
                assert (mcp_connector, col) in discovered_pairs

        for model, cols in discovered:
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
        """Guard: fail if any installed model defines an encrypted_* Binary/Text/CharField missing from COLUMNS."""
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
                    field,
                    (
                        django_models.BinaryField,
                        django_models.TextField,
                        django_models.CharField,
                    ),
                ) and field.name.startswith("encrypted_"):
                    if (model, field.name) not in registered:
                        missing.append(f"{model._meta.label}.{field.name}")
                    assert (model, field.name) in discovered
        assert missing == [], (
            f"CredentialManager-encrypted columns missing from reencrypt.COLUMNS: {missing}"
        )

        from tracer.models.external_eval_config import ExternalEvalConfig
        from tracer.models.monitor import (
            EncryptedDeliverySecretField,
            UserAlertMonitor,
        )

        delivery_registered = {
            (model, col) for model, cols in reencrypt.DELIVERY_COLUMNS for col in cols
        }
        missing_delivery = []
        for model in apps.get_models():
            if model._meta.abstract or model._meta.proxy:
                continue
            for field in model._meta.local_fields:
                if isinstance(field, EncryptedDeliverySecretField):
                    if (model, field.name) not in delivery_registered:
                        missing_delivery.append(f"{model._meta.label}.{field.name}")
        assert missing_delivery == [], (
            f"EncryptedDeliverySecretField columns missing from reencrypt.DELIVERY_COLUMNS: {missing_delivery}"
        )
        assert {
            (UserAlertMonitor, "pagerduty_routing_key"),
            (UserAlertMonitor, "dynatrace_api_token"),
        } <= delivery_registered

        from accounts.models.user import OrgApiKey
        from accounts.services.org_api_key_secret import SealedSecretKeyField
        from simulate.models.agent_definition import AgentDefinition
        from simulate.models.fields import EncryptedTokenField

        # EncryptedTokenField and SealedSecretKeyField decrypt on ORM read, so
        # their columns go through the raw SQL TOKEN_COLUMNS path, never COLUMNS.
        token_registered = {
            (model, col) for model, cols in reencrypt.TOKEN_COLUMNS for col in cols
        }
        token_discovered = {
            (model, col)
            for model, cols in reencrypt.discover_token_columns()
            for col in cols
        }
        assert (AgentDefinition, "api_key") in token_registered
        assert (OrgApiKey, "secret_key") in token_registered
        missing_token = []
        for model in apps.get_models():
            if model._meta.abstract or model._meta.proxy:
                continue
            for field in model._meta.local_fields:
                if isinstance(field, (EncryptedTokenField, SealedSecretKeyField)):
                    if (model, field.name) not in token_registered:
                        missing_token.append(f"{model._meta.label}.{field.name}")
                    assert (model, field.name) in token_discovered
                    assert (model, field.name) not in discovered
        assert missing_token == [], (
            f"Token/sealed columns missing from reencrypt.TOKEN_COLUMNS: {missing_token}"
        )

        json_registered = {
            (model, col, key)
            for model, col, keys in reencrypt.JSON_KEY_COLUMNS
            for key in keys
        }
        for secret_key in ExternalEvalConfig.SECRET_CREDENTIAL_KEYS:
            assert (ExternalEvalConfig, "credentials", secret_key) in json_registered

        falcon_opt = {
            col
            for app_label, model_name, cols in reencrypt.OPTIONAL_MODEL_COLUMNS
            if (app_label, model_name) == ("falcon_ai", "MCPConnector")
            for col in cols
        }
        assert {
            "auth_header_value",
            "oauth_client_secret",
            "oauth_access_token",
            "oauth_refresh_token",
        } <= falcon_opt

    def test_enc_text_columns_rotate_skip_plaintext_and_flag_malformed(
        self, settings, monkeypatch
    ):
        """enc:: text columns rotate cleanly, skip plaintext/empty strings, and count malformed enc:: values."""
        from agentcc.services.credential_manager import decrypt_token, encrypt_token
        from simulate.models.rl_session import RlSession

        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        stray_key = Fernet.generate_key()

        _configure_keys(settings, "keys_list", key_a)
        tok_a = encrypt_token("sandbox-secret-a")
        assert tok_a.startswith("enc::")

        _configure_keys(settings, "keys_list", key_b, key_a)
        tok_b = encrypt_token("sandbox-secret-b")
        tok_stray = "enc::" + Fernet(stray_key).encrypt(b'{"v":"stray"}').decode(
            "utf-8"
        )

        store = _InMemoryConnectionStore()
        row_a = SimpleNamespace(pk=uuid.uuid4(), sandbox_token=tok_a)
        row_b = SimpleNamespace(pk=uuid.uuid4(), sandbox_token=tok_b)
        row_empty = SimpleNamespace(pk=uuid.uuid4(), sandbox_token="")
        row_plain = SimpleNamespace(pk=uuid.uuid4(), sandbox_token="legacy-plain")
        row_stray = SimpleNamespace(pk=uuid.uuid4(), sandbox_token=tok_stray)
        row_bare = SimpleNamespace(pk=uuid.uuid4(), sandbox_token="enc::")
        store.rows.extend([row_a, row_b, row_empty, row_plain, row_stray, row_bare])

        fake_model = SimpleNamespace(_meta=RlSession._meta, _base_manager=store)
        monkeypatch.setattr(reencrypt, "COLUMNS", ((fake_model, ("sandbox_token",)),))
        monkeypatch.setattr(reencrypt.router, "db_for_write", lambda m: "default")
        monkeypatch.setattr(reencrypt.router, "db_for_read", lambda m: "default")
        monkeypatch.setattr(
            reencrypt.transaction, "atomic", lambda using=None: nullcontext()
        )

        dry = reencrypt.run(dry_run=True)
        assert (dry["migrated"], dry["remaining"], dry["undecryptable"]) == (0, 1, 2)

        buf = StringIO()
        with pytest.raises(CommandError, match="cannot be decrypted"):
            call_command("integrations_reencrypt", CONFIRM, stdout=buf)
        assert "migrated 1; remaining 0; undecryptable 2" in buf.getvalue()

        assert row_a.sandbox_token.startswith("enc::")
        assert row_empty.sandbox_token == ""
        assert row_plain.sandbox_token == "legacy-plain"
        assert row_stray.sandbox_token == tok_stray
        assert row_bare.sandbox_token == "enc::"

        # Drop old key A: both rotated row_a and key-B row_b decrypt cleanly under key B alone.
        _configure_keys(settings, "keys_list", key_b)
        assert decrypt_token(row_a.sandbox_token) == "sandbox-secret-a"
        assert decrypt_token(row_b.sandbox_token) == "sandbox-secret-b"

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
        call_command("integrations_reencrypt", CONFIRM, stdout=buf)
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


@pytest.mark.django_db
def test_real_db_reencrypt_rotates_binary_and_enc_text_columns(settings):
    """Real Postgres E2E proof: BinaryField and enc:: TextField stores all survive key retirement."""
    from datetime import timedelta

    from django.apps import apps
    from django.utils import timezone

    from accounts.models.organization import Organization
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from agentcc.models.provider_credential import AgentccProviderCredential
    from agentcc.services.credential_manager import decrypt_token, encrypt_token
    from simulate.models.agent_definition import (
        AgentDefinition,
        ProviderCredentials,
    )
    from simulate.models.harness_environment_credentials import (
        HarnessCredentialFile,
        HarnessEnvironmentCredentials,
    )
    from simulate.models.hosted_harness import HostedHarnessSecret
    from simulate.models.rl_session import RlSession

    key_a = Fernet.generate_key().decode()
    key_b = Fernet.generate_key().decode()
    _configure_keys(settings, "keys_list", key_a)

    org = Organization.objects.create(name="reencrypt-e2e-org")
    owner = User.objects.create_user(
        email=f"reencrypt-{uuid.uuid4().hex[:8]}@example.test",
        password="testpassword123",
        name="Reencrypt Tester",
        organization=org,
    )
    ws = Workspace.objects.create(
        name="reencrypt-e2e-ws", organization=org, created_by=owner
    )

    conn = IntegrationConnection.objects.create(
        organization=org,
        workspace=ws,
        platform="datadog",
        display_name="dd",
        host_url="https://api.datadoghq.example",
        encrypted_credentials=CredentialManager.encrypt({"api_key": "ic-db-secret"}),
        external_project_name="proj",
    )
    gw_cred = AgentccProviderCredential.objects.create(
        organization=org,
        workspace=ws,
        provider_name="openai",
        encrypted_credentials=CredentialManager.encrypt({"api_key": "gw-db-secret"}),
    )
    sim_creds = ProviderCredentials.objects.create(
        provider_type=ProviderCredentials.ProviderType.VAPI,
        api_key="sim-key-db-secret",
        api_secret="sim-secret-db-secret",
    )
    cred_file = HarnessCredentialFile(
        organization=org,
        workspace=ws,
        environment_name="env-a",
        filename="cred.json",
        size=10,
    )
    cred_file.set_content(b"file-bytes-secret")
    cred_file.save()

    env_creds = HarnessEnvironmentCredentials(
        harness_job_id=f"job-{uuid.uuid4()}",
        organization=org,
        workspace=ws,
    )
    env_creds.set_environment({"TOKEN": "env-db-secret"})
    env_creds.save()

    harness_secret = HostedHarnessSecret.objects.create(
        organization=org,
        name="API_SECRET",
        version="1",
        encrypted_value="harness-db-secret",
    )
    now = timezone.now()
    rl_session = RlSession.objects.create(
        organization=org,
        workspace=ws,
        sandbox_token="rl-sandbox-db-secret",
        last_seen_at=now,
        expires_at=now + timedelta(hours=1),
    )

    agent_def = AgentDefinition.objects.create(
        agent_name="reencrypt-agent-def",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=False,
        description="agent key rotation test",
        organization=org,
        workspace=ws,
        api_key="agent-def-db-secret",
    )

    falcon_connector = None
    expected_migrated = 9
    if apps.is_installed("ee.falcon_ai"):
        MCPConnector = apps.get_model("falcon_ai", "MCPConnector")
        falcon_connector = MCPConnector.objects.create(
            organization=org,
            workspace=ws,
            name="falcon-mcp",
            server_url="https://mcp.example.test",
            auth_type="bearer",
            auth_header_value=encrypt_token("falcon-header-db-secret"),
        )
        expected_migrated += 1

    # Rotate to [B, A], dry-run sees every column on key A, real run migrates all to B.
    _configure_keys(settings, "keys_list", key_b, key_a)
    dry = reencrypt.run(dry_run=True)
    assert dry["remaining"] >= expected_migrated
    assert dry["undecryptable"] == 0

    buf = StringIO()
    call_command("integrations_reencrypt", "--chunk", "2", CONFIRM, stdout=buf)
    assert "remaining 0; undecryptable 0" in buf.getvalue()

    # Retire key A completely: every single DB row must decrypt cleanly under key B alone.
    _configure_keys(settings, "keys_list", key_b)
    conn.refresh_from_db()
    gw_cred.refresh_from_db()
    sim_creds.refresh_from_db()
    cred_file.refresh_from_db()
    env_creds.refresh_from_db()
    harness_secret.refresh_from_db()
    rl_session.refresh_from_db()
    agent_def.refresh_from_db()

    assert agent_def.api_key == "agent-def-db-secret"
    assert CredentialManager.decrypt(conn.encrypted_credentials) == {
        "api_key": "ic-db-secret"
    }
    assert CredentialManager.decrypt(gw_cred.encrypted_credentials) == {
        "api_key": "gw-db-secret"
    }
    assert sim_creds.get_api_key() == "sim-key-db-secret"
    assert sim_creds.get_api_secret() == "sim-secret-db-secret"
    assert cred_file.get_content() == b"file-bytes-secret"
    assert env_creds.get_environment() == {"TOKEN": "env-db-secret"}
    assert harness_secret.get_value() == "harness-db-secret"
    assert rl_session.bearer() == "rl-sandbox-db-secret"
    if falcon_connector is not None:
        falcon_connector.refresh_from_db()
        assert decrypt_token(falcon_connector.auth_header_value) == (
            "falcon-header-db-secret"
        )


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


@pytest.mark.django_db
def test_real_db_reencrypt_rotates_monitor_delivery_and_external_eval_credentials(
    settings,
):
    """End-to-end PG rotation for enc:v1: UserAlertMonitor webhooks and ExternalEvalConfig JSON secrets."""
    from accounts.models.organization import Organization
    from model_hub.models.ai_model import AIModel
    from model_hub.models.evaluation import EvalTemplate
    from tracer.models.external_eval_config import ExternalEvalConfig
    from tracer.models.monitor import UserAlertMonitor
    from tracer.models.project import Project

    key_a = Fernet.generate_key().decode()
    key_b = Fernet.generate_key().decode()

    org = Organization.objects.create(name=f"ReencryptV1-{uuid.uuid4().hex[:8]}")
    proj = Project.no_workspace_objects.create(
        name=f"ReencryptV1P-{uuid.uuid4().hex[:8]}",
        organization=org,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    tpl = EvalTemplate.objects.create(
        name=f"ReencryptV1Tpl-{uuid.uuid4().hex[:8]}", organization=org
    )

    _configure_keys(settings, "keys_list", key_a)
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
    monitor = UserAlertMonitor.objects.create(
        name="rotation-monitor",
        organization=org,
        project=proj,
        slack_webhook_url="https://hooks.slack.com/services/T0/B0/ROTATE1",
        webhook_url="https://example.com/webhooks/ROTATE2",
        pagerduty_routing_key="pd-routing-key-rotate-3",
        dynatrace_api_token="dt0c01.rotate-token-4",
    )
    ext_cfg = ExternalEvalConfig.objects.create(
        organization=org,
        platform="langfuse",
        eval_template=tpl,
        name="rotation-ext-eval",
        mapping={"input": "input"},
        status="pending",
        credentials=ExternalEvalConfig.encrypt_credentials(
            {
                "langfuse_host": "https://cloud.langfuse.com",
                "langfuse_public_key": "pk-rotate-1",
                "langfuse_secret_key": "sk-rotate-secret-1",
            }
        ),
    )

    # Rotate with [key_b, key_a]
    _configure_keys(settings, "keys_list", key_b, key_a)
    dry = reencrypt.run(dry_run=True)
    assert dry["remaining_by_column"]["tracer_useralertmonitor.slack_webhook_url"] >= 1
    assert dry["remaining_by_column"]["tracer_useralertmonitor.webhook_url"] >= 1
    assert (
        dry["remaining_by_column"]["tracer_useralertmonitor.pagerduty_routing_key"] >= 1
    )
    assert (
        dry["remaining_by_column"]["tracer_useralertmonitor.dynatrace_api_token"] >= 1
    )
    assert (
        dry["remaining_by_column"][
            "tracer_external_eval_config.credentials.langfuse_secret_key"
        ]
        >= 1
    )

    res = reencrypt.run()
    assert res["migrated"] >= 5
    assert res["remaining"] == 0
    assert res["undecryptable"] == 0

    # Retire key_a completely: both stores must still decrypt under key_b alone
    _configure_keys(settings, "keys_list", key_b)
    monitor.refresh_from_db()
    assert monitor.slack_webhook_url == "https://hooks.slack.com/services/T0/B0/ROTATE1"
    assert monitor.webhook_url == "https://example.com/webhooks/ROTATE2"
    assert monitor.pagerduty_routing_key == "pd-routing-key-rotate-3"
    assert monitor.dynatrace_api_token == "dt0c01.rotate-token-4"

    ext_cfg.refresh_from_db()
    decrypted = ext_cfg.get_decrypted_credentials()
    assert decrypted["langfuse_secret_key"] == "sk-rotate-secret-1"
    assert decrypted["langfuse_public_key"] == "pk-rotate-1"


class _FakeTokenTableConn:
    """Minimal SQL connection backing simulate_agent_definition.api_key rotation tests."""

    features = SimpleNamespace(
        has_select_for_update=True, has_select_for_update_skip_locked=True
    )

    def __init__(self, rows: list[dict]):
        self.rows = rows  # list of {"pk": uuid.UUID, "api_key": str | None}
        self.update_calls = 0

    def cursor(self):
        return _FakeTokenTableCursor(self)


class _FakeTokenTableCursor:
    def __init__(self, conn: _FakeTokenTableConn):
        self._conn = conn
        self._rows: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        sql_text = query.as_string(None)
        if sql_text.startswith('SELECT "api_key" FROM "simulate_agent_definition"'):
            self._rows = [
                (row["api_key"],)
                for row in self._conn.rows
                if row["api_key"] is not None
            ]
        elif sql_text.startswith(
            'SELECT "id", "api_key" FROM "simulate_agent_definition"'
        ):
            ordered = sorted(self._conn.rows, key=lambda r: r["pk"])
            if "WHERE " in sql_text:
                after, limit = params
                ordered = [r for r in ordered if r["pk"] > after]
            else:
                (limit,) = params
            self._rows = [(r["pk"], r["api_key"]) for r in ordered[:limit]]
        elif sql_text.startswith('UPDATE "simulate_agent_definition" SET '):
            new_val, pk = params
            for row in self._conn.rows:
                if row["pk"] == pk:
                    row["api_key"] = new_val
                    self._conn.update_calls += 1
                    break
            self._rows = []
        else:
            raise AssertionError(f"Unexpected SQL in test: {sql_text}")

    def fetchall(self):
        return list(self._rows)


@pytest.mark.unit
class TestEncryptedTokenFieldReencrypt:
    """Verify EncryptedTokenField (AgentDefinition.api_key) participates fully in key rotation."""

    def test_token_columns_sql_rotation_detects_rotates_and_retires_old_key(
        self, settings, monkeypatch
    ):
        from simulate.models.agent_definition import AgentDefinition
        from simulate.models.fields import EncryptedTokenField
        from simulate.services.agent_api_key_storage import (
            decrypt_api_key,
            encrypt_api_key,
        )

        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()

        _configure_keys(settings, "keys_list", key_a)
        settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
        tok_a_plain = encrypt_api_key("agent-secret-a")
        # Include an enc::-prefixed secret to prove token rotation preserves exact plaintext
        tok_a_prefixed = encrypt_api_key("enc::literal-secret-a")
        assert tok_a_plain.startswith("enc::")
        assert tok_a_prefixed.startswith("enc::")

        _configure_keys(settings, "keys_list", key_b, key_a)
        tok_b = encrypt_api_key("agent-secret-b")

        rows = [
            {"pk": uuid.uuid4(), "api_key": tok_a_plain},
            {"pk": uuid.uuid4(), "api_key": tok_a_prefixed},
            {"pk": uuid.uuid4(), "api_key": tok_b},
            {"pk": uuid.uuid4(), "api_key": "legacy-plaintext-token"},
            {"pk": uuid.uuid4(), "api_key": ""},
            {"pk": uuid.uuid4(), "api_key": None},
        ]
        fake_conn = _FakeTokenTableConn(rows)

        monkeypatch.setattr(reencrypt, "discover_columns", lambda: ())
        monkeypatch.setattr(reencrypt, "discover_delivery_columns", lambda: ())
        monkeypatch.setattr(reencrypt, "JSON_KEY_COLUMNS", ())
        monkeypatch.setattr(reencrypt, "ENC_JSON_COLUMNS", ())
        monkeypatch.setattr(reencrypt, "ORG_CONFIG_SECRET_COLUMNS", ())
        monkeypatch.setattr(
            reencrypt, "TOKEN_COLUMNS", ((AgentDefinition, ("api_key",)),)
        )
        monkeypatch.setattr(reencrypt, "connections", {"default": fake_conn})
        monkeypatch.setattr(reencrypt.router, "db_for_read", lambda m: "default")
        monkeypatch.setattr(reencrypt.router, "db_for_write", lambda m: "default")
        monkeypatch.setattr(
            reencrypt.transaction, "atomic", lambda using=None: nullcontext()
        )

        # Demonstrate why ORM reads alone would mask the old key: from_db_value auto-decrypts tok_a_plain.
        field = EncryptedTokenField()
        assert field.from_db_value(tok_a_plain, None, None) == "agent-secret-a"

        # count_status & dry-run detect BOTH old-key rows on simulate_agent_definition.api_key.
        status = reencrypt.count_status()
        assert status["remaining"] == {
            "simulate_agent_definition.api_key": 2,
            "total": 2,
        }
        assert status["undecryptable"] == {
            "simulate_agent_definition.api_key": 0,
            "total": 0,
        }

        dry_buf = StringIO()
        with pytest.raises(CommandError, match="remain on an older key"):
            call_command(
                "integrations_reencrypt", "--dry-run", "--chunk", "2", stdout=dry_buf
            )
        assert "migrated 0; remaining 2; undecryptable 0" in dry_buf.getvalue()
        assert "simulate_agent_definition.api_key" in dry_buf.getvalue()
        assert fake_conn.update_calls == 0

        # Real run migrates both old-key rows to key_b, leaves key_b/plaintext/empty/None untouched.
        run_buf = StringIO()
        call_command("integrations_reencrypt", "--chunk", "2", CONFIRM, stdout=run_buf)
        assert "migrated 2; remaining 0; undecryptable 0" in run_buf.getvalue()
        assert "agent-secret-a" not in run_buf.getvalue()
        assert "literal-secret-a" not in run_buf.getvalue()
        assert key_a not in run_buf.getvalue()
        assert key_b not in run_buf.getvalue()
        assert fake_conn.update_calls == 2

        assert rows[2]["api_key"] == tok_b
        assert rows[3]["api_key"] == "legacy-plaintext-token"
        assert rows[4]["api_key"] == ""
        assert rows[5]["api_key"] is None

        # Retire key_a completely: all encrypted AgentDefinition.api_key values still decrypt!
        _configure_keys(settings, "keys_list", key_b)
        assert decrypt_api_key(rows[0]["api_key"]) == "agent-secret-a"
        assert decrypt_api_key(rows[1]["api_key"]) == "enc::literal-secret-a"
        assert decrypt_api_key(rows[2]["api_key"]) == "agent-secret-b"
        assert field.from_db_value(rows[0]["api_key"], None, None) == "agent-secret-a"
        assert (
            field.from_db_value(rows[1]["api_key"], None, None)
            == "enc::literal-secret-a"
        )

    def test_token_columns_undecryptable_fails_closed(self, settings, monkeypatch):
        from simulate.models.agent_definition import AgentDefinition
        from simulate.services.agent_api_key_storage import encrypt_api_key

        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        stray_key = Fernet.generate_key()

        _configure_keys(settings, "keys_list", key_a)
        settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
        tok_a = encrypt_api_key("agent-secret-a")

        _configure_keys(settings, "keys_list", key_b, key_a)
        tok_stray = "enc::" + Fernet(stray_key).encrypt(b'{"v":"stray"}').decode(
            "utf-8"
        )

        rows = [
            {"pk": uuid.uuid4(), "api_key": tok_a},
            {"pk": uuid.uuid4(), "api_key": tok_stray},
            {"pk": uuid.uuid4(), "api_key": "enc::"},
        ]
        fake_conn = _FakeTokenTableConn(rows)

        monkeypatch.setattr(reencrypt, "discover_columns", lambda: ())
        monkeypatch.setattr(reencrypt, "discover_delivery_columns", lambda: ())
        monkeypatch.setattr(reencrypt, "JSON_KEY_COLUMNS", ())
        monkeypatch.setattr(reencrypt, "ENC_JSON_COLUMNS", ())
        monkeypatch.setattr(reencrypt, "ORG_CONFIG_SECRET_COLUMNS", ())
        monkeypatch.setattr(
            reencrypt, "TOKEN_COLUMNS", ((AgentDefinition, ("api_key",)),)
        )
        monkeypatch.setattr(reencrypt, "connections", {"default": fake_conn})
        monkeypatch.setattr(reencrypt.router, "db_for_read", lambda m: "default")
        monkeypatch.setattr(reencrypt.router, "db_for_write", lambda m: "default")
        monkeypatch.setattr(
            reencrypt.transaction, "atomic", lambda using=None: nullcontext()
        )

        buf = StringIO()
        with pytest.raises(CommandError, match="cannot be decrypted"):
            call_command("integrations_reencrypt", CONFIRM, stdout=buf)
        assert "migrated 1; remaining 0; undecryptable 2" in buf.getvalue()
        assert rows[1]["api_key"] == tok_stray
        assert rows[2]["api_key"] == "enc::"


@pytest.mark.django_db
def test_real_db_reencrypt_rotates_model_hub_credentials_and_retires_old_key(settings):
    """End-to-end PG rotation for ApiKey, SecretModel, and CustomAIModel (including nested JSON)."""
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace
    from model_hub.models.api_key import ApiKey, SecretModel, SecretType
    from model_hub.models.custom_models import CustomAIModel

    key_a = Fernet.generate_key().decode()
    key_b = Fernet.generate_key().decode()

    org = Organization.objects.create(name=f"ReencryptMH-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(
        name=f"ReencryptMHWS-{uuid.uuid4().hex[:8]}", organization=org
    )

    _configure_keys(settings, "keys_list", key_a)
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = True

    ak_key = ApiKey.objects.create(
        organization=org, workspace=ws, provider="openai", key="sk-rot-api-key"
    )
    ak_cfg = ApiKey.objects.create(
        organization=org,
        workspace=ws,
        provider="azure",
        config_json={
            "api_key": "sk-rot-cfg-top",
            "nested": {
                "headers": ["Bearer rot-nested-hdr", {"leaf": "nested-leaf-secret"}],
                "retries": 2,
            },
        },
    )
    sec = SecretModel.objects.create(
        organization=org,
        workspace=ws,
        name=f"rot-sec-{uuid.uuid4().hex[:6]}",
        secret_type=SecretType.TOKEN,
        key="sec-rot-value",
    )
    cm = CustomAIModel.objects.create(
        organization=org,
        workspace=ws,
        user_model_id=f"rot-custom-{uuid.uuid4().hex[:6]}",
        provider="azure",
        input_token_cost=0.1,
        output_token_cost=0.2,
        deleted=True,
        key_config={
            "api_key": "sk-rot-cm-top",
            "deep": [{"token": "sk-rot-cm-list-dict"}],
            "enabled": True,
        },
    )

    _configure_keys(settings, "keys_list", key_b, key_a)
    dry = reencrypt.run(dry_run=True)
    assert dry["remaining_by_column"]["model_hub_apikey.key"] >= 1
    assert dry["remaining_by_column"]["model_hub_apikey.config_json"] >= 3
    assert dry["remaining_by_column"]["secrets.key"] >= 1
    assert dry["remaining_by_column"]["model_hub_customaimodel.key_config"] >= 2

    res = reencrypt.run()
    assert res["migrated"] >= 7
    assert res["remaining"] == 0
    assert res["undecryptable"] == 0

    # Completely retire key_a; every Model Hub secret must still decrypt cleanly.
    _configure_keys(settings, "keys_list", key_b)
    ak_key.refresh_from_db()
    ak_cfg.refresh_from_db()
    sec.refresh_from_db()
    cm_reloaded = CustomAIModel._base_manager.get(pk=cm.pk)

    assert ak_key.actual_key == "sk-rot-api-key"
    assert ak_cfg.actual_json == {
        "api_key": "sk-rot-cfg-top",
        "nested": {
            "headers": ["Bearer rot-nested-hdr", {"leaf": "nested-leaf-secret"}],
            "retries": 2,
        },
    }
    assert sec.actual_key == "sec-rot-value"
    assert cm_reloaded.actual_json == {
        "api_key": "sk-rot-cm-top",
        "deep": [{"token": "sk-rot-cm-list-dict"}],
        "enabled": True,
    }


@pytest.mark.django_db
def test_real_db_reencrypt_rotates_org_api_key_secret_key(settings):
    """End-to-end PG rotation for accounts.OrgApiKey.secret_key (enc::) with old key retired."""
    from accounts.models.organization import Organization
    from accounts.models.user import OrgApiKey
    from accounts.services.org_api_key_secret import ENCRYPTED_SECRET_PREFIX

    key_a = Fernet.generate_key().decode()
    key_b = Fernet.generate_key().decode()

    org = Organization.objects.create(name=f"ReencryptOrgKey-{uuid.uuid4().hex[:8]}")

    _configure_keys(settings, "keys_list", key_a)
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
    api_key = OrgApiKey.no_workspace_objects.create(
        name="rotate-org-api-key",
        organization=org,
        type="system",
    )
    plaintext = api_key.secret_key
    assert plaintext and not plaintext.startswith(ENCRYPTED_SECRET_PREFIX)

    # Rotate with [key_b, key_a]
    _configure_keys(settings, "keys_list", key_b, key_a)
    dry = reencrypt.run(dry_run=True)
    assert dry["remaining_by_column"]["accounts_orgapikey.secret_key"] >= 1

    res = reencrypt.run()
    assert res["migrated"] >= 1
    assert res["remaining"] == 0
    assert res["undecryptable"] == 0

    # Retire key_a completely: secret_key must decrypt cleanly under key_b alone
    _configure_keys(settings, "keys_list", key_b)
    api_key.refresh_from_db()
    assert api_key.secret_key == plaintext


@pytest.mark.django_db
def test_real_db_reencrypt_rotates_agent_definition_api_key(settings):
    """EncryptedTokenField AgentDefinition.api_key is counted and rotated at the
    SQL level, so retiring the old key keeps every agent API key readable."""
    from django.db import connection

    from accounts.models.organization import Organization
    from simulate.models.agent_definition import AgentDefinition

    key_a = Fernet.generate_key().decode()
    key_b = Fernet.generate_key().decode()
    _configure_keys(settings, "keys_list", key_a)
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False

    org = Organization.objects.create(name=f"ReencryptAgent-{uuid.uuid4().hex[:8]}")

    def _agent(api_key):
        return AgentDefinition.objects.create(
            agent_name=f"rotate-agent-{uuid.uuid4().hex[:6]}",
            inbound=True,
            description="reencrypt test agent",
            organization=org,
            api_key=api_key,
        )

    table = AgentDefinition._meta.db_table
    column = AgentDefinition._meta.get_field("api_key").column
    col_key = f"{table}.api_key"

    def _raw(agent):
        with connection.cursor() as cursor:
            cursor.execute(
                f'SELECT "{column}" FROM "{table}" WHERE "id" = %s', [agent.pk]
            )
            return cursor.fetchone()[0]

    def _set_raw(agent, value):
        with connection.cursor() as cursor:
            cursor.execute(
                f'UPDATE "{table}" SET "{column}" = %s WHERE "id" = %s',
                [value, agent.pk],
            )

    encrypted = _agent("vapi-secret-key-1")
    stored_a = _raw(encrypted)
    assert stored_a.startswith(reencrypt.ENC_PREFIX)
    legacy = _agent(None)
    _set_raw(legacy, "legacy-plaintext-key")
    empty = _agent(None)
    broken = _agent(None)
    _set_raw(broken, reencrypt.ENC_PREFIX + "not-a-fernet-token")

    _configure_keys(settings, "keys_list", key_b, key_a)
    dry = reencrypt.run(dry_run=True)
    assert dry["remaining_by_column"][col_key] == 1
    assert dry["undecryptable_by_column"][col_key] == 1
    assert _raw(encrypted) == stored_a

    res = reencrypt.run()
    assert res["migrated"] == 1
    assert res["remaining"] == 0
    assert res["remaining_by_column"][col_key] == 0
    assert res["undecryptable_by_column"][col_key] == 1

    stored_b = _raw(encrypted)
    assert stored_b.startswith(reencrypt.ENC_PREFIX)
    assert stored_b != stored_a
    assert CredentialManager.on_newest_key(
        stored_b[len(reencrypt.ENC_PREFIX) :].encode()
    )
    assert _raw(legacy) == "legacy-plaintext-key"
    assert _raw(empty) is None
    assert _raw(broken) == reencrypt.ENC_PREFIX + "not-a-fernet-token"

    # Retire key_a: the rotated key still reads back as plaintext.
    _configure_keys(settings, "keys_list", key_b)
    encrypted.refresh_from_db()
    assert encrypted.api_key == "vapi-secret-key-1"
    again = reencrypt.run(dry_run=True)
    assert again["remaining_by_column"][col_key] == 0


@pytest.mark.django_db
def test_real_db_reencrypt_rotates_managed_upstream_key(settings):
    """End-to-end PG rotation for AgentccManagedUpstreamKey.encrypted_key (enc::) across statuses."""
    from accounts.models.organization import Organization
    from agentcc.models.managed_upstream_key import AgentccManagedUpstreamKey
    from agentcc.services import managed_upstream_keys
    from agentcc.services.credential_manager import decrypt_token, encrypt_token

    key_a = Fernet.generate_key().decode()
    key_b = Fernet.generate_key().decode()
    _configure_keys(settings, "keys_list", key_a)
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False

    org = Organization.objects.create(
        name=f"ReencryptManagedKey-{uuid.uuid4().hex[:8]}"
    )

    active_secret = "sk-or-managed-active-secret-1"
    disabled_secret = "sk-or-managed-disabled-secret-2"

    active_row = AgentccManagedUpstreamKey.objects.create(
        organization=org,
        provider_id="openrouter",
        encrypted_key=encrypt_token(active_secret),
        key_hash=f"kh-active-{uuid.uuid4().hex[:8]}",
        label="active-managed-key",
        status=AgentccManagedUpstreamKey.Status.ACTIVE,
    )
    disabled_row = AgentccManagedUpstreamKey.objects.create(
        organization=org,
        provider_id="openrouter",
        encrypted_key=encrypt_token(disabled_secret),
        key_hash=f"kh-disabled-{uuid.uuid4().hex[:8]}",
        label="disabled-managed-key",
        status=AgentccManagedUpstreamKey.Status.DISABLED,
    )

    stored_active_a = active_row.encrypted_key
    stored_disabled_a = disabled_row.encrypted_key
    assert stored_active_a.startswith(reencrypt.ENC_PREFIX)
    assert stored_disabled_a.startswith(reencrypt.ENC_PREFIX)
    with pytest.raises(InvalidToken):
        Fernet(key_b.encode()).decrypt(
            stored_active_a[len(reencrypt.ENC_PREFIX) :].encode("utf-8")
        )

    col_key = f"{AgentccManagedUpstreamKey._meta.db_table}.encrypted_key"

    # Rotate to [key_b, key_a]: dry-run detects both rows without modifying them.
    _configure_keys(settings, "keys_list", key_b, key_a)
    dry = reencrypt.run(dry_run=True)
    assert dry["remaining_by_column"][col_key] == 2
    assert dry["undecryptable_by_column"][col_key] == 0
    active_row.refresh_from_db()
    disabled_row.refresh_from_db()
    assert active_row.encrypted_key == stored_active_a
    assert disabled_row.encrypted_key == stored_disabled_a

    # Real run via management command re-encrypts both rows without leaking secrets.
    buf = StringIO()
    call_command("integrations_reencrypt", "--chunk", "2", CONFIRM, stdout=buf)
    output = buf.getvalue()
    assert "remaining 0; undecryptable 0" in output
    for secret in (key_a, key_b, active_secret, disabled_secret):
        assert secret not in output

    # Retire key_a completely: both rows decrypt under key_b alone, pass model
    # validation, and assemble cleanly for gateway push.
    _configure_keys(settings, "keys_list", key_b)
    active_row.refresh_from_db()
    disabled_row.refresh_from_db()

    for row, old_cipher, expected_secret in (
        (active_row, stored_active_a, active_secret),
        (disabled_row, stored_disabled_a, disabled_secret),
    ):
        assert row.encrypted_key.startswith(reencrypt.ENC_PREFIX)
        assert row.encrypted_key != old_cipher
        raw_token = row.encrypted_key[len(reencrypt.ENC_PREFIX) :].encode("utf-8")
        assert CredentialManager.on_newest_key(raw_token) is True
        with pytest.raises(InvalidToken):
            Fernet(key_a.encode()).decrypt(raw_token)
        assert decrypt_token(row.encrypted_key) == expected_secret
        row.full_clean()

    assembled = managed_upstream_keys.assemble_for_push(org.pk)
    assert assembled["openrouter"]["api_key"] == active_secret

    again = reencrypt.run(dry_run=True)
    assert again["remaining_by_column"][col_key] == 0
    assert again["undecryptable_by_column"][col_key] == 0
