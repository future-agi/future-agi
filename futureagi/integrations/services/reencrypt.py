"""``integrations_reencrypt``: rewrite every CredentialManager-encrypted column
under the newest configured encryption key, in chunks, and report exact
migrated, remaining, and undecryptable counts.

Covers all ``CredentialManager``-encrypted columns across installed apps:
- ``integrations.IntegrationConnection.encrypted_credentials``
- ``agentcc.AgentccProviderCredential.encrypted_credentials``
- ``agentcc.AgentccGuardrailPolicy.encrypted_check_configs``
- ``agentcc.AgentccEmailAlert.encrypted_config``
- Any additional installed ``BinaryField`` columns prefixed with ``encrypted_``
  that share the ``CredentialManager`` key set (for example OAuth account-pool
  credentials once enabled).

A retired key may be removed from ``INTEGRATION_ENCRYPTION_KEYS`` /
``INTEGRATION_ENCRYPTION_PREVIOUS_KEYS`` ONLY once ``remaining`` is 0 and
``undecryptable`` is 0 across EVERY column encrypted with this key set. A blob
that no configured key decrypts is counted as ``undecryptable`` and left
untouched (never overwritten). No key, plaintext, or ciphertext is logged or
returned: only counts.
"""

from __future__ import annotations

import logging

from django.apps import apps
from django.db import connections, models, router, transaction

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.provider_credential import AgentccProviderCredential
from integrations.models import IntegrationConnection
from integrations.services.credentials import (
    CredentialManager,
    UnreadableCredentials,
)

log = logging.getLogger("integrations.reencrypt")

COLUMNS: tuple[tuple[type[models.Model], tuple[str, ...]], ...] = (
    (IntegrationConnection, ("encrypted_credentials",)),
    (AgentccProviderCredential, ("encrypted_credentials",)),
    (AgentccGuardrailPolicy, ("encrypted_check_configs",)),
    (AgentccEmailAlert, ("encrypted_config",)),
)
CHUNK = 500


def discover_columns() -> tuple[tuple[type[models.Model], tuple[str, ...]], ...]:
    """Return ``COLUMNS`` plus any extra installed CredentialManager-encrypted binary columns."""
    seen: dict[type[models.Model], list[str]] = {}
    order: list[type[models.Model]] = []
    for model, cols in COLUMNS:
        order.append(model)
        seen[model] = list(cols)
    if apps.ready:
        for installed_model in apps.get_models():
            if installed_model._meta.abstract or installed_model._meta.proxy:
                continue
            extra = [
                field.name
                for field in installed_model._meta.local_fields
                if isinstance(field, models.BinaryField)
                and field.name.startswith("encrypted_")
                and field.name not in seen.get(installed_model, ())
            ]
            if extra:
                if installed_model not in seen:
                    order.append(installed_model)
                    seen[installed_model] = []
                seen[installed_model].extend(extra)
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
            blobs = (
                model._base_manager.using(alias)
                .filter(**{f"{col}__isnull": False})
                .values_list(col, flat=True)
                .iterator(chunk_size=chunk)
            )
            for blob in blobs:
                raw = bytes(blob)
                if not raw:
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
    """Re-encrypt stored integration credentials under the newest key.

    Resumable and idempotent: processes rows in primary-key order in atomic
    chunks with ``SELECT ... FOR UPDATE SKIP LOCKED`` (when supported), skips
    empty/disconnected blobs and blobs already encrypted under the newest key,
    leaves undecryptable blobs untouched, and performs a fresh post-pass count
    reporting exact ``migrated``, ``remaining``, and ``undecryptable`` counts.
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
                        fields = {}
                        for col in cols:
                            blob = getattr(row, col)
                            if blob is None:
                                skipped += 1
                                continue
                            raw = bytes(blob)
                            if not raw or CredentialManager.on_newest_key(raw):
                                skipped += 1
                                continue
                            try:
                                fields[col] = CredentialManager.rotate_credentials(raw)
                            except UnreadableCredentials:
                                # Leave undecryptable blobs untouched; fresh post-pass count reports them.
                                continue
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
