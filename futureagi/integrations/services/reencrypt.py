"""``integrations_reencrypt``: rewrite every CredentialManager-encrypted column
under the newest configured encryption key, in chunks, and report exact
migrated, remaining, and undecryptable counts.

Covers all ``CredentialManager``-encrypted columns across installed apps — both
raw-Fernet ``BinaryField`` columns and ``enc::``-prefixed ``TextField`` columns
encrypted via ``agentcc.services.credential_manager.encrypt_token``:
- ``integrations.IntegrationConnection.encrypted_credentials``
- ``agentcc.AgentccProviderCredential.encrypted_credentials``
- ``agentcc.AgentccGuardrailPolicy.encrypted_check_configs``
- ``agentcc.AgentccEmailAlert.encrypted_config``
- ``agentcc.AgentccAccountPoolOAuthConfig.encrypted_client_secret``
- ``agentcc.AgentccAccountPoolRecord.encrypted_credentials``
- ``simulate.ProviderCredentials.api_key`` and ``api_secret``
- ``simulate.HarnessCredentialFile.encrypted_content``
- ``simulate.HarnessEnvironmentCredentials.encrypted_environment``
- ``simulate.HostedHarnessSecret.encrypted_value``
- ``simulate.HarnessAgentVersionRuntime.credential_blob``
- ``simulate.RlSession.sandbox_token``
- ``falcon_ai.MCPConnector.auth_header_value`` (when ``ee.falcon_ai`` is installed)
- Any additional installed ``BinaryField``, ``TextField``, or ``CharField``
  columns prefixed with ``encrypted_`` that share the ``CredentialManager`` key set.

A retired key may be removed from ``INTEGRATION_ENCRYPTION_KEYS`` /
``INTEGRATION_ENCRYPTION_PREVIOUS_KEYS`` ONLY once ``remaining`` is 0 and
``undecryptable`` is 0 across EVERY column encrypted with this key set. A blob
or ``enc::`` token that no configured key decrypts is counted as
``undecryptable`` and left untouched (never overwritten). No key, plaintext, or
ciphertext is logged or returned: only counts.
"""

from __future__ import annotations

import logging

from django.apps import apps
from django.db import connections, models, router, transaction

from agentcc.models.account_pool import (
    AgentccAccountPoolOAuthConfig,
    AgentccAccountPoolRecord,
)
from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.provider_credential import AgentccProviderCredential
from integrations.models import IntegrationConnection
from integrations.services.credentials import (
    CredentialManager,
    UnreadableCredentials,
)
from simulate.models.agent_definition import ProviderCredentials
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

log = logging.getLogger("integrations.reencrypt")

ENC_PREFIX = "enc::"

COLUMNS: tuple[tuple[type[models.Model], tuple[str, ...]], ...] = (
    (IntegrationConnection, ("encrypted_credentials",)),
    (AgentccProviderCredential, ("encrypted_credentials",)),
    (AgentccGuardrailPolicy, ("encrypted_check_configs",)),
    (AgentccEmailAlert, ("encrypted_config",)),
    (AgentccAccountPoolOAuthConfig, ("encrypted_client_secret",)),
    (AgentccAccountPoolRecord, ("encrypted_credentials",)),
    (ProviderCredentials, ("api_key", "api_secret")),
    (HarnessCredentialFile, ("encrypted_content",)),
    (HarnessEnvironmentCredentials, ("encrypted_environment",)),
    (HostedHarnessSecret, ("encrypted_value",)),
    (HarnessAgentVersionRuntime, ("credential_blob",)),
    (RlSession, ("sandbox_token",)),
    (BulkExportJob, ("encrypted_credentials",)),
    (ExportSchedule, ("encrypted_credentials",)),
    (ProjectOtlpForwarding, ("headers_encrypted",)),
)

# Optional EE/feature-gated models whose columns hold ``enc::`` ciphertexts.
OPTIONAL_MODEL_COLUMNS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("falcon_ai", "MCPConnector", ("auth_header_value",)),
)

CHUNK = 500


def _inspect_value(value) -> tuple[str, bytes | None]:
    """Classify a stored BinaryField or ``enc::`` TextField column value.

    Returns ``(kind, raw_fernet_bytes)`` where ``kind`` is one of:
    - ``"skip"``: ``None``, empty bytes/text, or non-``enc::`` plaintext text.
    - ``"binary"``: raw Fernet ciphertext bytes from a ``BinaryField``.
    - ``"enc_text"``: ``enc::``-prefixed Fernet ciphertext string.
    - ``"undecryptable"``: malformed ``enc::`` value with missing/invalid payload.
    """
    if value is None:
        return ("skip", None)
    if isinstance(value, str):
        if not value or not value.startswith(ENC_PREFIX):
            return ("skip", None)
        payload = value[len(ENC_PREFIX) :]
        if not payload:
            return ("undecryptable", None)
        try:
            raw = payload.encode("utf-8")
        except UnicodeEncodeError:
            return ("undecryptable", None)
        return ("enc_text", raw)
    raw = bytes(value)
    if not raw:
        return ("skip", None)
    return ("binary", raw)


def discover_columns() -> tuple[tuple[type[models.Model], tuple[str, ...]], ...]:
    """Return ``COLUMNS`` plus optional EE and discovered encrypted_* columns."""
    seen: dict[type[models.Model], list[str]] = {}
    order: list[type[models.Model]] = []

    def _register(model: type[models.Model], cols: tuple[str, ...] | list[str]) -> None:
        if model not in seen:
            order.append(model)
            seen[model] = []
        for col in cols:
            if col not in seen[model]:
                seen[model].append(col)

    for model, cols in COLUMNS:
        _register(model, cols)

    if apps.ready:
        for app_label, model_name, cols in OPTIONAL_MODEL_COLUMNS:
            try:
                opt_model = apps.get_model(app_label, model_name)
            except LookupError:
                continue
            _register(opt_model, cols)

        for installed_model in apps.get_models():
            if installed_model._meta.abstract or installed_model._meta.proxy:
                continue
            extra = [
                field.name
                for field in installed_model._meta.local_fields
                if isinstance(
                    field, (models.BinaryField, models.TextField, models.CharField)
                )
                and field.name.startswith("encrypted_")
                and field.name not in seen.get(installed_model, ())
            ]
            if extra:
                _register(installed_model, extra)
    return tuple((m, tuple(seen[m])) for m in order)


def _resolve_targets(columns):
    if columns is not None:
        return columns
    # If COLUMNS was overridden (e.g. in unit tests), respect it directly unless
    # it is the default static tuple; always include discovered encrypted columns
    # when running against the default configuration.
    if COLUMNS == _DEFAULT_COLUMNS:
        return discover_columns()
    return COLUMNS


_DEFAULT_COLUMNS = COLUMNS


def _rows(model, cols, after, chunk: int, *, using: str):
    qs = model._base_manager.using(using)
    features = connections[using].features
    if features.has_select_for_update:
        lock_kwargs = (
            {"skip_locked": True} if features.has_select_for_update_skip_locked else {}
        )
        qs = qs.select_for_update(**lock_kwargs)
    if after is not None:
        qs = qs.filter(pk__gt=after)
    return list(qs.order_by("pk").only("pk", *cols)[:chunk])


def count_status(
    chunk: int = CHUNK, columns=None, *, using: str | None = None
) -> dict[str, dict[str, int]]:
    """Count stored ciphertexts still on older keys vs undecryptable, per table.column and total."""
    if chunk < 1:
        raise ValueError("chunk must be at least 1")
    # Fail fast if encryption keys are missing, ephemeral, or malformed.
    CredentialManager._get_fernet()
    targets = _resolve_targets(columns)
    remaining: dict[str, int] = {}
    undecryptable: dict[str, int] = {}
    for model, cols in targets:
        alias = using or router.db_for_read(model)
        for col in cols:
            key_name = f"{model._meta.db_table}.{col}"
            rem_count = 0
            undec_count = 0
            values = (
                model._base_manager.using(alias)
                .filter(**{f"{col}__isnull": False})
                .values_list(col, flat=True)
                .iterator(chunk_size=chunk)
            )
            for value in values:
                kind, raw = _inspect_value(value)
                if kind == "skip":
                    continue
                if kind == "undecryptable" or raw is None:
                    undec_count += 1
                    continue
                if CredentialManager.on_newest_key(raw):
                    continue
                if CredentialManager.needs_reencryption(raw):
                    rem_count += 1
                else:
                    undec_count += 1
            remaining[key_name] = rem_count
            undecryptable[key_name] = undec_count
    remaining["total"] = sum(remaining.values())
    undecryptable["total"] = sum(undecryptable.values())
    return {"remaining": remaining, "undecryptable": undecryptable}


def count_left(
    chunk: int = CHUNK, columns=None, *, using: str | None = None
) -> dict[str, int]:
    """Ciphertexts still on older configured keys, per table.column and in all (``total``)."""
    return count_status(chunk=chunk, columns=columns, using=using)["remaining"]


def run(
    chunk: int = CHUNK,
    dry_run: bool = False,
    columns=None,
    *,
    using: str | None = None,
) -> dict:
    """Re-encrypt stored credentials (BinaryField and ``enc::`` TextField) under the newest key.

    Resumable and idempotent: processes rows in primary-key order in atomic
    chunks with ``SELECT ... FOR UPDATE SKIP LOCKED`` (when supported), skips
    empty/disconnected/plaintext values and values already encrypted under the
    newest key, leaves undecryptable values untouched, and performs a fresh
    post-pass count reporting exact ``migrated``, ``remaining``, and
    ``undecryptable`` counts.
    """
    if chunk < 1:
        raise ValueError("chunk must be at least 1")
    # Fail fast if encryption keys are missing, ephemeral, or malformed.
    CredentialManager._get_fernet()
    targets = _resolve_targets(columns)
    migrated = 0
    skipped = 0
    if not dry_run:
        for model, cols in targets:
            alias = using or router.db_for_write(model)
            after = None
            while True:
                with transaction.atomic(using=alias):
                    rows = _rows(model, cols, after, chunk, using=alias)
                    if not rows:
                        break
                    for row in rows:
                        fields: dict[str, bytes | str] = {}
                        for col in cols:
                            value = getattr(row, col)
                            kind, raw = _inspect_value(value)
                            if kind == "skip":
                                skipped += 1
                                continue
                            if kind == "undecryptable" or raw is None:
                                continue
                            if CredentialManager.on_newest_key(raw):
                                skipped += 1
                                continue
                            try:
                                rotated = CredentialManager.rotate_credentials(raw)
                            except UnreadableCredentials:
                                # Leave undecryptable values untouched; fresh post-pass count reports them.
                                continue
                            if kind == "enc_text":
                                fields[col] = ENC_PREFIX + rotated.decode("utf-8")
                            else:
                                fields[col] = rotated
                        if fields:
                            model._base_manager.using(alias).filter(pk=row.pk).update(
                                **fields
                            )
                            migrated += len(fields)
                    after = rows[-1].pk
    status = count_status(chunk=chunk, columns=targets, using=using)
    remaining = status["remaining"]["total"]
    undecryptable = status["undecryptable"]["total"]
    out = {
        "migrated": migrated,
        "rewritten": migrated,
        "skipped": skipped,
        "remaining": remaining,
        "undecryptable": undecryptable,
        "remaining_by_column": status["remaining"],
        "undecryptable_by_column": status["undecryptable"],
        "left": status["remaining"],
    }
    log.info(
        "integrations credential re-encryption pass",
        extra={
            "metric": "integrations.reencrypt",
            "migrated": migrated,
            "remaining": remaining,
            "undecryptable": undecryptable,
        },
    )
    return out
