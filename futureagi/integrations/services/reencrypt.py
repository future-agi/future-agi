"""``integrations_reencrypt``: rewrite every column encrypted under the
``INTEGRATION_ENCRYPTION_KEYS`` / ``INTEGRATION_ENCRYPTION_KEY`` key set under
the newest configured encryption key, in chunks, and report exact migrated,
remaining, and undecryptable counts.

Covers every store sharing this key set across installed apps:
- Raw-Fernet ``BinaryField`` columns:
  - ``integrations.IntegrationConnection.encrypted_credentials``
  - ``model_hub.RemoteEvalConfig.encrypted_credentials``
  - ``model_hub.RemoteEvalJob.encrypted_credentials``
  - ``model_hub.VersionEvaluation.encrypted_credential``
  - ``agentcc.AgentccAPIKey.encrypted_raw_key``
  - ``agentcc.AgentccProviderCredential.encrypted_credentials``
  - ``agentcc.AgentccGuardrailPolicy.encrypted_check_configs``
  - ``agentcc.AgentccEmailAlert.encrypted_config``
  - ``agentcc.AgentccAccountPoolOAuthConfig.encrypted_client_secret``
  - ``agentcc.AgentccAccountPoolRecord.encrypted_credentials``
  - ``agentcc.AgentccSIEMDestination.encrypted_secret``
  - ``agentcc.AgentccWebhook.encrypted_headers`` and ``encrypted_secret``
  - ``agentcc.AgentccMCPCredential.encrypted_secret`` and ``encrypted_refresh``
  - ``agentcc.AgentccMCPConnectState.encrypted_verifier``
  - ``agentcc.AgentccMCPUpstreamClient.encrypted_secret``
  - ``agentcc.AgentccMCPVendorBinding.encrypted_bearer``
  - ``agentcc.AgentccMCPVendorConnection.encrypted_session`` and ``encrypted_endpoint``
  - ``agentcc.AgentccMCPVendorCleanup.encrypted_session``
  - ``tracer.ProjectOtlpForwarding.headers_encrypted``
- ``enc::``-prefixed ``TextField`` columns encrypted via
  ``agentcc.services.credential_manager.encrypt_token``:
  - ``agentcc.AgentccManagedUpstreamKey.encrypted_key``
  - ``agentcc.AgentccMCPOAuthSigningKey.encrypted_private``
  - ``simulate.ProviderCredentials.api_key`` and ``api_secret``
  - ``simulate.HarnessCredentialFile.encrypted_content``
  - ``simulate.HarnessEnvironmentCredentials.encrypted_environment``
  - ``simulate.HostedHarnessSecret.encrypted_value``
  - ``simulate.HarnessAgentVersionRuntime.credential_blob``
  - ``simulate.RlSession.sandbox_token``
  - ``simulate.HarnessAuthoringKey.encrypted_key``
  - ``model_hub.ApiKey.key`` and ``model_hub.SecretModel.key``
  - ``falcon_ai.MCPConnector.auth_header_value``, ``oauth_client_secret``,
    ``oauth_access_token``, and ``oauth_refresh_token`` (when ``ee.falcon_ai``
    is installed)
- ``enc::``-prefixed auto-decrypting token/secret columns (read and rewritten
  at the SQL level because ``from_db_value`` decrypts on ORM read):
  - ``simulate.AgentDefinition.api_key`` (``EncryptedTokenField``)
  - ``accounts.OrgApiKey.secret_key`` (``SealedSecretKeyField``)
  - any other installed ``EncryptedTokenField`` or ``SealedSecretKeyField`` column
- ``enc::``-prefixed secrets stored inside ``JSONField`` trees:
  - ``model_hub.ApiKey.config_json`` and ``model_hub.CustomAIModel.key_config``
  - ``agentcc.AgentccOrgConfig.cache``, ``a2a``, ``audit``, ``alerting`` and
    ``mcp``, in every config version (active, inactive and soft-deleted): the
    leaves ``agentcc.services.org_config_secrets.iter_secret_slots`` names
- ``enc:v1:``-prefixed ``EncryptedDeliverySecretField`` columns (including
  the ``EncryptedDeliveryField`` URL subclass):
  - ``tracer.UserAlertMonitor.slack_webhook_url``, ``webhook_url``,
    ``pagerduty_routing_key``, and ``dynatrace_api_token``
- ``enc:v1:``-prefixed secrets stored inside ``JSONField`` columns:
  - ``tracer.ExternalEvalConfig.credentials["langfuse_secret_key"]``
- Any additional installed ``BinaryField``, ``TextField``, ``CharField``
  columns prefixed with ``encrypted_``, or using ``EncryptedDeliverySecretField``
  or ``EncryptedTokenField``, that share this key set.

A retired key may be removed from ``INTEGRATION_ENCRYPTION_KEYS`` /
``INTEGRATION_ENCRYPTION_PREVIOUS_KEYS`` ONLY once ``remaining`` is 0 and
``undecryptable`` is 0 across EVERY column encrypted with this key set. Any
blob or prefixed ciphertext that no configured key decrypts is counted as
``undecryptable`` and left untouched (never overwritten). No key, plaintext, or
ciphertext is logged or returned: only counts.
"""

from __future__ import annotations

import logging

from django.apps import apps
from django.db import connections, models, router, transaction
from psycopg import sql

from accounts.models.user import OrgApiKey
from accounts.services.org_api_key_secret import SealedSecretKeyField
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
from agentcc.services.org_config_secrets import (
    CLEAR,
    SECRET_SECTIONS,
    UNREADABLE,
    iter_secret_slots,
    stored_kind,
)
from integrations.models import IntegrationConnection
from integrations.services.credentials import (
    CredentialManager,
    UnreadableCredentials,
)
from model_hub.models.api_key import ApiKey, SecretModel
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.remote_eval import RemoteEvalConfig, RemoteEvalJob
from model_hub.models.version_evaluations import VersionEvaluation
from simulate.models.agent_definition import AgentDefinition, ProviderCredentials
from simulate.models.fields import EncryptedTokenField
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
from tracer.models.external_eval_config import ExternalEvalConfig
from tracer.models.monitor import EncryptedDeliverySecretField, UserAlertMonitor
from tracer.models.otlp_forwarding import ProjectOtlpForwarding

log = logging.getLogger("integrations.reencrypt")

ENC_PREFIX = "enc::"
ENC_V1_PREFIX = "enc:v1:"

COLUMNS: tuple[tuple[type[models.Model], tuple[str, ...]], ...] = (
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
    (AgentccMCPVendorConnection, ("encrypted_session", "encrypted_endpoint")),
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

# Optional EE/feature-gated models whose columns hold ``enc::`` ciphertexts.
OPTIONAL_MODEL_COLUMNS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "falcon_ai",
        "MCPConnector",
        (
            "auth_header_value",
            "oauth_client_secret",
            "oauth_access_token",
            "oauth_refresh_token",
        ),
    ),
)

# Auto-decrypting EncryptedDeliverySecretField columns (``enc:v1:`` raw Fernet tokens)
# that must be read and updated at the SQL level so from_db_value never masks
# whether a row is still encrypted under a retired key.
DELIVERY_COLUMNS: tuple[tuple[type[models.Model], tuple[str, ...]], ...] = (
    (
        UserAlertMonitor,
        (
            "slack_webhook_url",
            "webhook_url",
            "pagerduty_routing_key",
            "dynatrace_api_token",
        ),
    ),
)

# Auto-decrypting EncryptedTokenField / SealedSecretKeyField columns
# (``enc::`` CredentialManager tokens). Like DELIVERY_COLUMNS they are read and
# updated at the SQL level: from_db_value decrypts on load and would hide rows
# encrypted under a retired key.
TOKEN_COLUMNS: tuple[tuple[type[models.Model], tuple[str, ...]], ...] = (
    (AgentDefinition, ("api_key",)),
    (OrgApiKey, ("secret_key",)),
)

# JSONField columns storing ``enc:v1:`` Fernet tokens under specific secret keys.
JSON_KEY_COLUMNS: tuple[tuple[type[models.Model], str, tuple[str, ...]], ...] = (
    (ExternalEvalConfig, "credentials", ("langfuse_secret_key",)),
)

# JSONField columns whose string leaves (recursively across dicts and lists)
# are stored as ``enc::`` Fernet tokens.
ENC_JSON_COLUMNS: tuple[tuple[type[models.Model], str], ...] = (
    (ApiKey, "config_json"),
    (CustomAIModel, "key_config"),
)

# JSONField sections of a gateway org config whose secret leaves are stored as
# ``enc::`` Fernet tokens. Only the leaves ``iter_secret_slots`` names are
# secrets, and one can hold a clear value that merely starts with ``enc::``,
# so the walk over every string that ENC_JSON_COLUMNS gets does not fit them.
ORG_CONFIG_SECRET_COLUMNS: tuple[tuple[type[models.Model], tuple[str, ...]], ...] = (
    (AgentccOrgConfig, SECRET_SECTIONS),
)

CHUNK = 500


def _inspect_prefixed_text(
    value, prefix: str, kind_name: str
) -> tuple[str, bytes | None]:
    if value is None or not isinstance(value, str):
        return ("skip", None)
    if not value or not value.startswith(prefix):
        return ("skip", None)
    payload = value[len(prefix) :]
    if not payload:
        return ("undecryptable", None)
    try:
        raw = payload.encode("utf-8")
    except UnicodeEncodeError:
        return ("undecryptable", None)
    return (kind_name, raw)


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
        return _inspect_prefixed_text(value, ENC_PREFIX, "enc_text")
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
                and not isinstance(
                    field,
                    (
                        EncryptedDeliverySecretField,
                        EncryptedTokenField,
                        SealedSecretKeyField,
                    ),
                )
                and field.name.startswith("encrypted_")
                and field.name not in seen.get(installed_model, ())
            ]
            if extra:
                _register(installed_model, extra)
    return tuple((m, tuple(seen[m])) for m in order)


def _discover_field_columns(
    static: tuple[tuple[type[models.Model], tuple[str, ...]], ...],
    field_class: type[models.Field] | tuple[type[models.Field], ...],
) -> tuple[tuple[type[models.Model], tuple[str, ...]], ...]:
    """Return ``static`` plus any other installed column of ``field_class``."""
    seen: dict[type[models.Model], list[str]] = {}
    order: list[type[models.Model]] = []

    def _register(model: type[models.Model], cols: tuple[str, ...] | list[str]) -> None:
        if model not in seen:
            order.append(model)
            seen[model] = []
        for col in cols:
            if col not in seen[model]:
                seen[model].append(col)

    for model, cols in static:
        _register(model, cols)

    if apps.ready:
        for installed_model in apps.get_models():
            if installed_model._meta.abstract or installed_model._meta.proxy:
                continue
            extra = [
                field.name
                for field in installed_model._meta.local_fields
                if isinstance(field, field_class)
                and field.name not in seen.get(installed_model, ())
            ]
            if extra:
                _register(installed_model, extra)
    return tuple((m, tuple(seen[m])) for m in order)


def discover_delivery_columns() -> tuple[
    tuple[type[models.Model], tuple[str, ...]], ...
]:
    """Return ``DELIVERY_COLUMNS`` plus any other installed EncryptedDeliverySecretField columns."""
    return _discover_field_columns(DELIVERY_COLUMNS, EncryptedDeliverySecretField)


_DEFAULT_TOKEN_COLUMNS = TOKEN_COLUMNS


def discover_token_columns() -> tuple[tuple[type[models.Model], tuple[str, ...]], ...]:
    """Return ``TOKEN_COLUMNS`` plus any installed EncryptedTokenField/SealedSecretKeyField columns."""
    if TOKEN_COLUMNS != _DEFAULT_TOKEN_COLUMNS:
        return TOKEN_COLUMNS
    return _discover_field_columns(
        TOKEN_COLUMNS, (EncryptedTokenField, SealedSecretKeyField)
    )


def _use_default_extra_targets(columns) -> bool:
    return columns is None and COLUMNS == _DEFAULT_COLUMNS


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


def _column_name(model, col: str) -> str:
    field = model._meta.get_field(col)
    column = getattr(field, "column", None)
    if not isinstance(column, str):
        raise TypeError(f"{model._meta.label}.{col} has no concrete database column")
    return column


def _raw_delivery_rows(model, cols, after, chunk: int, *, using: str):
    """Fetch raw database strings for auto-decrypting columns with row locks."""
    conn = connections[using]
    tbl_ident = sql.Identifier(model._meta.db_table)
    pk_ident = sql.Identifier(model._meta.pk.column)
    col_idents = [sql.Identifier(_column_name(model, col)) for col in cols]
    select_cols = sql.SQL(", ").join([pk_ident, *col_idents])
    params: list = []
    where: sql.Composable = sql.SQL("")
    if after is not None:
        where = sql.SQL(" WHERE {pk} > %s").format(pk=pk_ident)
        params.append(after)
    lock_clause = sql.SQL("")
    if conn.features.has_select_for_update:
        lock_clause = (
            sql.SQL(" FOR UPDATE SKIP LOCKED")
            if conn.features.has_select_for_update_skip_locked
            else sql.SQL(" FOR UPDATE")
        )
    params.append(chunk)
    query = sql.SQL(
        "SELECT {cols} FROM {tbl}{where} ORDER BY {pk} LIMIT %s{lock}"
    ).format(
        cols=select_cols, tbl=tbl_ident, where=where, pk=pk_ident, lock=lock_clause
    )
    with conn.cursor() as cursor:
        cursor.execute(query, params)
        return cursor.fetchall()


def _count_delivery_columns(
    remaining: dict[str, int],
    undecryptable: dict[str, int],
    *,
    using: str | None = None,
    targets=None,
    prefix: str = ENC_V1_PREFIX,
) -> None:
    """Count raw ``prefix`` ciphertexts in auto-decrypting columns via SQL.

    ``targets`` defaults to the EncryptedDeliverySecretField columns; pass the
    EncryptedTokenField columns with ``prefix=ENC_PREFIX`` for those.
    """
    if targets is None:
        targets = discover_delivery_columns()
    for model, cols in targets:
        alias = using or router.db_for_read(model)
        conn = connections[alias]
        tbl_ident = sql.Identifier(model._meta.db_table)
        for col in cols:
            key_name = f"{model._meta.db_table}.{col}"
            col_ident = sql.Identifier(_column_name(model, col))
            rem_count = 0
            undec_count = 0
            with conn.cursor() as cursor:
                cursor.execute(
                    sql.SQL("SELECT {col} FROM {tbl} WHERE {col} IS NOT NULL").format(
                        col=col_ident, tbl=tbl_ident
                    )
                )
                for (value,) in cursor.fetchall():
                    kind, raw = _inspect_prefixed_text(value, prefix, "raw_text")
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


def _rotate_delivery_columns(
    chunk: int,
    *,
    using: str | None = None,
    targets=None,
    prefix: str = ENC_V1_PREFIX,
) -> tuple[int, int]:
    """Rotate raw ``prefix`` ciphertexts in auto-decrypting columns via SQL."""
    if targets is None:
        targets = discover_delivery_columns()
    migrated = 0
    skipped = 0
    for model, cols in targets:
        alias = using or router.db_for_write(model)
        conn = connections[alias]
        tbl_ident = sql.Identifier(model._meta.db_table)
        pk_ident = sql.Identifier(model._meta.pk.column)
        after = None
        while True:
            with transaction.atomic(using=alias):
                rows = _raw_delivery_rows(model, cols, after, chunk, using=alias)
                if not rows:
                    break
                for row in rows:
                    pk = row[0]
                    updates: dict[str, str] = {}
                    for col, value in zip(cols, row[1:], strict=True):
                        kind, raw = _inspect_prefixed_text(value, prefix, "raw_text")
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
                            continue
                        updates[col] = prefix + rotated.decode("utf-8")
                    if updates:
                        assignment_parts: list[sql.Composable] = [
                            sql.SQL("{col} = %s").format(
                                col=sql.Identifier(_column_name(model, c))
                            )
                            for c in updates
                        ]
                        assignments = sql.SQL(", ").join(assignment_parts)
                        with conn.cursor() as cursor:
                            cursor.execute(
                                sql.SQL(
                                    "UPDATE {tbl} SET {assignments} WHERE {pk} = %s"
                                ).format(
                                    tbl=tbl_ident, assignments=assignments, pk=pk_ident
                                ),
                                [*updates.values(), pk],
                            )
                        migrated += len(updates)
                after = rows[-1][0]
    return migrated, skipped


def _count_json_key_columns(
    chunk: int,
    remaining: dict[str, int],
    undecryptable: dict[str, int],
    *,
    using: str | None = None,
) -> None:
    for model, col, secret_keys in JSON_KEY_COLUMNS:
        alias = using or router.db_for_read(model)
        rem_counts = dict.fromkeys(secret_keys, 0)
        undec_counts = dict.fromkeys(secret_keys, 0)
        values = (
            model._base_manager.using(alias)
            .filter(**{f"{col}__isnull": False})
            .values_list(col, flat=True)
            .iterator(chunk_size=chunk)
        )
        for doc in values:
            if not isinstance(doc, dict):
                continue
            for secret_key in secret_keys:
                kind, raw = _inspect_prefixed_text(
                    doc.get(secret_key), ENC_V1_PREFIX, "enc_v1_json"
                )
                if kind == "skip":
                    continue
                if kind == "undecryptable" or raw is None:
                    undec_counts[secret_key] += 1
                    continue
                if CredentialManager.on_newest_key(raw):
                    continue
                if CredentialManager.needs_reencryption(raw):
                    rem_counts[secret_key] += 1
                else:
                    undec_counts[secret_key] += 1
        for secret_key in secret_keys:
            key_name = f"{model._meta.db_table}.{col}.{secret_key}"
            remaining[key_name] = rem_counts[secret_key]
            undecryptable[key_name] = undec_counts[secret_key]


def _rotate_json_key_columns(
    chunk: int, *, using: str | None = None
) -> tuple[int, int]:
    migrated = 0
    skipped = 0
    for model, col, secret_keys in JSON_KEY_COLUMNS:
        alias = using or router.db_for_write(model)
        after = None
        while True:
            with transaction.atomic(using=alias):
                rows = _rows(model, (col,), after, chunk, using=alias)
                if not rows:
                    break
                for row in rows:
                    doc = getattr(row, col)
                    if not isinstance(doc, dict):
                        skipped += len(secret_keys)
                        continue
                    updated_doc = dict(doc)
                    changed = 0
                    for secret_key in secret_keys:
                        kind, raw = _inspect_prefixed_text(
                            doc.get(secret_key), ENC_V1_PREFIX, "enc_v1_json"
                        )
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
                            continue
                        updated_doc[secret_key] = ENC_V1_PREFIX + rotated.decode(
                            "ascii"
                        )
                        changed += 1
                    if changed:
                        model._base_manager.using(alias).filter(pk=row.pk).update(
                            **{col: updated_doc}
                        )
                        migrated += changed
                after = rows[-1].pk
    return migrated, skipped


def _count_enc_json_node(node) -> tuple[int, int]:
    if isinstance(node, dict):
        rem, undec = 0, 0
        for value in node.values():
            r, u = _count_enc_json_node(value)
            rem += r
            undec += u
        return rem, undec
    if isinstance(node, list):
        rem, undec = 0, 0
        for item in node:
            r, u = _count_enc_json_node(item)
            rem += r
            undec += u
        return rem, undec
    if not isinstance(node, str):
        return 0, 0
    kind, raw = _inspect_prefixed_text(node, ENC_PREFIX, "enc_json")
    if kind == "skip":
        return 0, 0
    if kind == "undecryptable" or raw is None:
        return 0, 1
    if CredentialManager.on_newest_key(raw):
        return 0, 0
    if CredentialManager.needs_reencryption(raw):
        return 1, 0
    return 0, 1


def _rotate_enc_json_node(node) -> tuple[object, int, int]:
    if isinstance(node, dict):
        updated = {}
        changed, skipped = 0, 0
        for k, v in node.items():
            nv, c, s = _rotate_enc_json_node(v)
            updated[k] = nv
            changed += c
            skipped += s
        return updated, changed, skipped
    if isinstance(node, list):
        updated_list = []
        changed, skipped = 0, 0
        for item in node:
            nv, c, s = _rotate_enc_json_node(item)
            updated_list.append(nv)
            changed += c
            skipped += s
        return updated_list, changed, skipped
    if not isinstance(node, str):
        return node, 0, 0
    kind, raw = _inspect_prefixed_text(node, ENC_PREFIX, "enc_json")
    if kind == "skip":
        return node, 0, 1
    if kind == "undecryptable" or raw is None:
        return node, 0, 0
    if CredentialManager.on_newest_key(raw):
        return node, 0, 1
    try:
        rotated = CredentialManager.rotate_credentials(raw)
    except UnreadableCredentials:
        return node, 0, 0
    return ENC_PREFIX + rotated.decode("ascii"), 1, 0


def _count_enc_json_columns(
    chunk: int,
    remaining: dict[str, int],
    undecryptable: dict[str, int],
    *,
    using: str | None = None,
) -> None:
    for model, col in ENC_JSON_COLUMNS:
        alias = using or router.db_for_read(model)
        key_name = f"{model._meta.db_table}.{col}"
        rem_count = 0
        undec_count = 0
        values = (
            model._base_manager.using(alias)
            .filter(**{f"{col}__isnull": False})
            .values_list(col, flat=True)
            .iterator(chunk_size=chunk)
        )
        for doc in values:
            r, u = _count_enc_json_node(doc)
            rem_count += r
            undec_count += u
        remaining[key_name] = rem_count
        undecryptable[key_name] = undec_count


def _rotate_enc_json_columns(
    chunk: int, *, using: str | None = None
) -> tuple[int, int]:
    migrated = 0
    skipped = 0
    for model, col in ENC_JSON_COLUMNS:
        alias = using or router.db_for_write(model)
        after = None
        while True:
            with transaction.atomic(using=alias):
                rows = _rows(model, (col,), after, chunk, using=alias)
                if not rows:
                    break
                for row in rows:
                    doc = getattr(row, col)
                    if not isinstance(doc, (dict, list)):
                        skipped += 1
                        continue
                    updated_doc, changed, row_skipped = _rotate_enc_json_node(doc)
                    skipped += row_skipped
                    if changed:
                        model._base_manager.using(alias).filter(pk=row.pk).update(
                            **{col: updated_doc}
                        )
                        migrated += changed
                after = rows[-1].pk
    return migrated, skipped


def _org_config_tokens(sections: dict):
    """Yield ``(slot, section, raw)`` for each secret leaf of an org config's
    ``sections`` stored as ciphertext. ``raw`` is its Fernet token, or None when
    no configured key opens it. A value in clear is not yielded, even one that
    starts with ``enc::``."""
    for slot in iter_secret_slots(sections):
        kind = stored_kind(slot.value)
        if kind == CLEAR:
            continue
        section = slot.pointer.split("/")[1]
        if kind == UNREADABLE:
            yield slot, section, None
        else:
            yield slot, section, slot.value[len(ENC_PREFIX) :].encode("utf-8")


def _count_org_config_columns(
    chunk: int,
    remaining: dict[str, int],
    undecryptable: dict[str, int],
    *,
    using: str | None = None,
) -> None:
    for model, cols in ORG_CONFIG_SECRET_COLUMNS:
        alias = using or router.db_for_read(model)
        rem_counts = dict.fromkeys(cols, 0)
        undec_counts = dict.fromkeys(cols, 0)
        rows = (
            model._base_manager.using(alias)
            .values_list(*cols)
            .iterator(chunk_size=chunk)
        )
        for row in rows:
            sections = dict(zip(cols, row, strict=True))
            for _slot, col, raw in _org_config_tokens(sections):
                if raw is None:
                    undec_counts[col] += 1
                elif not CredentialManager.on_newest_key(raw):
                    rem_counts[col] += 1
        for col in cols:
            key_name = f"{model._meta.db_table}.{col}"
            remaining[key_name] = rem_counts[col]
            undecryptable[key_name] = undec_counts[col]


def _rotate_org_config_columns(
    chunk: int, *, using: str | None = None
) -> tuple[int, int]:
    """Rotate the secret leaves of every stored org-config version.

    Leaves and versions that hold one ciphertext hold one again after the pass:
    a read-back mask is a fingerprint of the ciphertext, and a save looks up
    every leaf that shares it.
    """
    migrated = 0
    skipped = 0
    for model, cols in ORG_CONFIG_SECRET_COLUMNS:
        alias = using or router.db_for_write(model)
        rotated: dict[bytes, str] = {}
        after = None
        while True:
            with transaction.atomic(using=alias):
                rows = _rows(model, cols, after, chunk, using=alias)
                if not rows:
                    break
                for row in rows:
                    sections = {col: getattr(row, col) for col in cols}
                    changed: set[str] = set()
                    for slot, col, raw in _org_config_tokens(sections):
                        if raw is None:
                            continue
                        if CredentialManager.on_newest_key(raw):
                            skipped += 1
                            continue
                        if raw not in rotated:
                            token = CredentialManager.rotate_credentials(raw)
                            rotated[raw] = ENC_PREFIX + token.decode("ascii")
                        slot.set(rotated[raw])
                        changed.add(col)
                        migrated += 1
                    if changed:
                        model._base_manager.using(alias).filter(pk=row.pk).update(
                            **{col: sections[col] for col in sorted(changed)}
                        )
                after = rows[-1].pk
    return migrated, skipped


def count_status(
    chunk: int = CHUNK, columns=None, *, using: str | None = None
) -> dict[str, dict[str, int]]:
    """Count stored ciphertexts still on older keys vs undecryptable, per table.column and total."""
    if chunk < 1:
        raise ValueError("chunk must be at least 1")
    # Fail fast if encryption keys are missing, ephemeral, or malformed.
    CredentialManager._get_fernet()
    include_extras = _use_default_extra_targets(columns)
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
    if include_extras:
        _count_delivery_columns(remaining, undecryptable, using=using)
        _count_delivery_columns(
            remaining,
            undecryptable,
            using=using,
            targets=discover_token_columns(),
            prefix=ENC_PREFIX,
        )
        _count_json_key_columns(chunk, remaining, undecryptable, using=using)
        _count_enc_json_columns(chunk, remaining, undecryptable, using=using)
        _count_org_config_columns(chunk, remaining, undecryptable, using=using)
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
    """Re-encrypt stored credentials under the newest key.

    Covers BinaryField, ``enc::`` TextField, ``enc::`` EncryptedTokenField,
    ``enc:v1:`` EncryptedDeliveryField, ``enc::`` and ``enc:v1:`` JSONField
    secrets, and gateway org-config secret leaves. Resumable and idempotent:
    processes rows in primary-key order in atomic chunks with
    ``SELECT ... FOR UPDATE SKIP LOCKED`` (when supported), skips empty/
    disconnected/plaintext values and values already encrypted under the newest
    key, leaves undecryptable values untouched, and performs a fresh post-pass
    count reporting exact ``migrated``, ``remaining``, and ``undecryptable``
    counts.
    """
    if chunk < 1:
        raise ValueError("chunk must be at least 1")
    # Fail fast if encryption keys are missing, ephemeral, or malformed.
    CredentialManager._get_fernet()
    include_extras = _use_default_extra_targets(columns)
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
        if include_extras:
            deliv_migrated, deliv_skipped = _rotate_delivery_columns(chunk, using=using)
            migrated += deliv_migrated
            skipped += deliv_skipped
            token_migrated, token_skipped = _rotate_delivery_columns(
                chunk, using=using, targets=discover_token_columns(), prefix=ENC_PREFIX
            )
            migrated += token_migrated
            skipped += token_skipped
            json_migrated, json_skipped = _rotate_json_key_columns(chunk, using=using)
            migrated += json_migrated
            skipped += json_skipped
            enc_json_migrated, enc_json_skipped = _rotate_enc_json_columns(
                chunk, using=using
            )
            migrated += enc_json_migrated
            skipped += enc_json_skipped
            org_config_migrated, org_config_skipped = _rotate_org_config_columns(
                chunk, using=using
            )
            migrated += org_config_migrated
            skipped += org_config_skipped
    status = count_status(chunk=chunk, columns=columns, using=using)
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
