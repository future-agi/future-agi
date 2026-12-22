"""Automatic, idempotent, rolling-deploy-safe legacy user-data reconciliation.

Invoked automatically during manage.py bootstrap_install (both Standalone
bin/install / bootstrap.py upgrades and Kubernetes/Helm pre-upgrade
hooks) right after migrate and seed_system_evals.

Expand-contract phases:
- expand (default for hosted/Helm pre-upgrade rolling deploys where older
  pods may still serve traffic): runs ONLY 100% old-pod-compatible normalizations
  for Datasets, Experiments, Evals, and Prompts. Never mutates or clears
  AgentccGuardrailPolicy encrypted secret blobs.
- post-rollout (safe after new pods are live or when API is stopped): runs
  at-rest secret encryption backfills (such as legacy plaintext
  UserAlertMonitor delivery webhook URLs when EncryptedDeliveryField is
  active, and gateway org-config secrets saved in clear) in atomic
  lock-safe batches.
- all (default for Standalone local upgrades where the API is stopped behind
  the bootstrap starting page): runs both expand and post-rollout.

Every step is batched, non-destructive, safe on empty or populated legacy
tables, and strictly idempotent across repeated runs.
"""

from __future__ import annotations

import importlib
import json
import os
import uuid
from io import StringIO
from typing import Any

import structlog
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, transaction

logger = structlog.get_logger(__name__)

HOSTED_ENV_TYPES = frozenset({"prod", "production", "staging"})
BATCH_SIZE = 500

# Mapping copied exactly from model_hub/migrations/0077_add_eval_type.py for
# restoring or upgrading pre-0077 EvalTemplate rows whose eval_type is blank.
_AGENT_EVAL_TYPE_IDS = frozenset({"AgentEvaluator"})
_AGENT_EVAL_TAGS = frozenset({"agent", "agentic", "agent_eval"})
_CODE_EVAL_TYPE_IDS = frozenset(
    {
        "CustomCodeEval",
        "Regex",
        "Contains",
        "ContainsAll",
        "ContainsAny",
        "ContainsNone",
        "Equals",
        "StartsWith",
        "EndsWith",
        "IsJson",
        "IsEmail",
        "ContainsLink",
        "ContainsValidLink",
        "NoInvalidLinks",
        "ContainsJson",
        "ContainsEmail",
        "LengthLessThan",
        "LengthGreaterThan",
        "LengthBetween",
        "OneLineLessThan",
        "JsonSchema",
        "JsonValidation",
        "ApiCall",
        "SafeForWorkText",
        "NotGibberishText",
        "OpenaiContentModeration",
        "PiiDetection",
        "PromptInjection",
        "ProfanityFree",
        "RougeScore",
        "BleuScore",
        "FidScore",
        "ClipScore",
        "RecallScore",
        "RecallAtK",
        "PrecisionAtK",
        "NdcgAtK",
        "Mrr",
        "HitRate",
        "LevenshteinSimilarity",
        "NumericSimilarity",
        "EmbeddingSimilarity",
        "SemanticListContains",
    }
)


def default_reconcile_phase(env=None) -> str:
    """Choose expand-only during hosted/Helm rolling pre-upgrade; all in standalone."""
    env = os.environ if env is None else env
    explicit = (env.get("FI_UPGRADE_RECONCILE_PHASE") or "").strip().lower()
    if explicit in ("all", "expand", "post-rollout"):
        return explicit
    env_type = (env.get("ENV_TYPE") or "local").strip().lower()
    mutation_mode = (env.get("STARTUP_DB_MUTATION_MODE") or "").strip().lower()
    service_type = (env.get("SERVICE_TYPE") or "").strip().lower()
    if env_type in HOSTED_ENV_TYPES or (
        mutation_mode == "operator" and service_type == "bootstrap"
    ):
        return "expand"
    return "all"


def _is_ephemeral_integration_key() -> bool:
    explicit = getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", None)
    if explicit is not None:
        return bool(explicit)
    if getattr(settings, "TESTING", False):
        return False
    env_type = (
        str(getattr(settings, "ENV_TYPE", os.environ.get("ENV_TYPE", "local")))
        .strip()
        .lower()
    )
    has_persistent_key = bool(
        os.environ.get("INTEGRATION_ENCRYPTION_KEY", "").strip()
        or os.environ.get("INTEGRATION_ENCRYPTION_KEYS", "").strip()
        or str(getattr(settings, "INTEGRATION_ENCRYPTION_KEY", "") or "").strip()
        or str(getattr(settings, "INTEGRATION_ENCRYPTION_KEYS", "") or "").strip()
    )
    return env_type == "local" and not has_persistent_key


def _batched_null_update(qs, field: str, default: Any, *, using: str) -> int:
    """Update ``field=default`` on ``isnull`` rows in bounded keyset chunks."""
    updated = 0
    last_pk: Any = None
    while True:
        chunk_qs = qs.filter(**{f"{field}__isnull": True})
        if last_pk is not None:
            chunk_qs = chunk_qs.filter(pk__gt=last_pk)
        pks = list(chunk_qs.order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE])
        if not pks:
            break
        with transaction.atomic(using=using):
            updated += qs.filter(pk__in=pks, **{f"{field}__isnull": True}).update(
                **{field: default}
            )
        last_pk = pks[-1]
        if len(pks) < BATCH_SIZE:
            break
    return updated


def _prune_dataset_column_order_chunk(
    qs,
    chunk: list[tuple[Any, list[Any], list[uuid.UUID]]],
    *,
    using: str,
) -> int:
    """Batch Column lookups for a chunk and compare-and-swap each pruned column_order."""
    from model_hub.models.develop_dataset import Column

    all_uuids: set[uuid.UUID] = set()
    for _, _, valid_uuids in chunk:
        all_uuids.update(valid_uuids)
    existing = (
        set(
            Column._base_manager.using(using)
            .filter(id__in=all_uuids)
            .values_list("id", flat=True)
        )
        if all_uuids
        else set()
    )

    pruned = 0
    for pk, raw_order, valid_uuids in chunk:
        cleaned = [str(uid) for uid in valid_uuids if uid in existing]
        if cleaned != raw_order:
            with transaction.atomic(using=using):
                # Compare-and-swap against raw_order so a concurrently added column
                # is never dropped if the row changed since our read.
                pruned += qs.filter(pk=pk, column_order=raw_order).update(
                    column_order=cleaned
                )
    return pruned


def reconcile_datasets(using: str = DEFAULT_DB_ALIAS) -> dict[str, int]:
    """Normalize NULL JSON configs and prune dangling column_order UUIDs on legacy Datasets."""
    from model_hub.models.develop_dataset import Dataset

    null_fixed = 0
    order_pruned = 0
    qs = Dataset._base_manager.using(using)

    null_fixed += _batched_null_update(qs, "dataset_config", {}, using=using)
    null_fixed += _batched_null_update(qs, "column_config", {}, using=using)
    null_fixed += _batched_null_update(qs, "eval_reasons", [], using=using)

    chunk: list[tuple[Any, list[Any], list[uuid.UUID]]] = []
    for dataset in (
        qs.exclude(column_order=[])
        .only("id", "column_order")
        .iterator(chunk_size=BATCH_SIZE)
    ):
        raw_order = list(dataset.column_order or [])
        valid_uuids: list[uuid.UUID] = []
        for entry in raw_order:
            try:
                valid_uuids.append(uuid.UUID(str(entry)))
            except (ValueError, TypeError):
                continue
        chunk.append((dataset.pk, raw_order, valid_uuids))
        if len(chunk) >= BATCH_SIZE:
            order_pruned += _prune_dataset_column_order_chunk(qs, chunk, using=using)
            chunk.clear()

    if chunk:
        order_pruned += _prune_dataset_column_order_chunk(qs, chunk, using=using)

    return {"null_json_normalized": null_fixed, "column_order_pruned": order_pruned}


def reconcile_experiments(using: str = DEFAULT_DB_ALIAS) -> dict[str, int]:
    """Ensure legacy v1/v2 experiment rows never hold NULL JSON configs."""
    from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable

    legacy_table_fixed = _batched_null_update(
        ExperimentsTable._base_manager.using(using),
        "prompt_config",
        [],
        using=using,
    )
    dataset_table_fixed = _batched_null_update(
        ExperimentDatasetTable._base_manager.using(using),
        "legacy_prompt_config",
        {},
        using=using,
    )
    return {
        "legacy_experiments_normalized": legacy_table_fixed,
        "experiment_dataset_tables_normalized": dataset_table_fixed,
    }


def reconcile_evals(using: str = DEFAULT_DB_ALIAS) -> dict[str, int]:
    """Backfill blank eval_type on legacy EvalTemplate rows matching migration 0077."""
    from model_hub.models.evaluation import EvalTemplate

    updated = 0
    qs = EvalTemplate._base_manager.using(using)
    if not hasattr(EvalTemplate, "eval_type"):
        return {"eval_templates_normalized": 0}

    candidates = qs.filter(eval_type__in=["", None]).only(
        "id", "config", "eval_type", "eval_tags"
    )
    for tpl in candidates.iterator(chunk_size=BATCH_SIZE):
        cfg = tpl.config if isinstance(tpl.config, dict) else {}
        type_id = str(cfg.get("eval_type_id") or "").strip()
        tags = {str(tag).lower() for tag in (tpl.eval_tags or []) if tag}
        if tags & _AGENT_EVAL_TAGS or type_id in _AGENT_EVAL_TYPE_IDS:
            inferred = "agent"
        elif type_id in _CODE_EVAL_TYPE_IDS:
            inferred = "code"
        else:
            inferred = "llm"
        with transaction.atomic(using=using):
            updated += qs.filter(pk=tpl.pk, eval_type__in=["", None]).update(
                eval_type=inferred
            )

    return {"eval_templates_normalized": updated}


def reconcile_prompts(using: str = DEFAULT_DB_ALIAS) -> dict[str, int]:
    """Idempotently ensure default prompt labels and sample base templates exist."""
    from model_hub.models.prompt_label import PromptLabel

    labels_created = 0
    templates_created = 0
    if hasattr(PromptLabel, "create_default_system_labels"):
        created = PromptLabel.create_default_system_labels()
        labels_created = len(created) if created else 0

    try:
        from model_hub.models.prompt_base_template import PromptBaseTemplate

        if hasattr(PromptBaseTemplate, "create_default_sample_templates"):
            created_tpls = PromptBaseTemplate.create_default_sample_templates()
            templates_created = len(created_tpls) if created_tpls else 0
    except ImportError:
        templates_created = 0

    return {
        "default_labels_created": labels_created,
        "default_base_templates_created": templates_created,
    }


def reconcile_monitor_delivery_credentials(
    using: str = DEFAULT_DB_ALIAS,
    *,
    encrypt_fn=None,
    prefix: str | None = None,
    batch_size: int = BATCH_SIZE,
) -> dict[str, Any]:
    """Idempotently encrypt any legacy plaintext UserAlertMonitor delivery URLs at rest.

    Filters plaintext candidates directly in SQL using keyset pagination in short
    atomic batches with ``FOR UPDATE``, leaving NULL, empty, and already-encrypted
    rows untouched and never encrypting under ephemeral local keys.
    """
    from integrations.services.credentials import EncryptionKeyNotConfigured
    from tracer.models import monitor as monitor_mod
    from tracer.models.monitor import UserAlertMonitor

    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    resolved_encrypt = encrypt_fn or getattr(
        monitor_mod, "encrypt_delivery_credential", None
    )
    resolved_prefix: str = str(
        prefix or getattr(monitor_mod, "ENCRYPTED_DELIVERY_PREFIX", "enc:v1:")
    )
    if resolved_encrypt is None:
        return {"monitor_rows_encrypted": 0, "status": "field_not_encrypted_yet"}

    from django.db import connections
    from psycopg import sql

    conn = connections[using]
    table_name = UserAlertMonitor._meta.db_table
    tbl_ident = sql.Identifier(table_name)
    pk_ident = sql.Identifier(UserAlertMonitor._meta.pk.column)
    candidate_fields = getattr(
        monitor_mod,
        "MONITOR_DELIVERY_CREDENTIAL_FIELDS",
        (
            "slack_webhook_url",
            "webhook_url",
            "pagerduty_routing_key",
            "dynatrace_api_token",
        ),
    )
    with conn.cursor() as cursor:
        existing_cols = {
            col.name
            for col in conn.introspection.get_table_description(cursor, table_name)
        }
    cred_fields = tuple(f for f in candidate_fields if f in existing_cols)
    if not cred_fields:
        return {"monitor_rows_encrypted": 0, "status": "clean"}

    col_idents = sql.SQL(", ").join(sql.Identifier(f) for f in cred_fields)
    prefix_like = f"{resolved_prefix}%"
    plaintext_pred = sql.SQL(" OR ").join(
        sql.SQL("({col} IS NOT NULL AND {col} <> '' AND {col} NOT LIKE %s)").format(
            col=sql.Identifier(f)
        )
        for f in cred_fields
    )

    def _pending_plaintext_count() -> int:
        with conn.cursor() as cursor:
            cursor.execute(
                sql.SQL("SELECT COUNT(*) FROM {tbl} WHERE {pred}").format(
                    tbl=tbl_ident, pred=plaintext_pred
                ),
                [prefix_like] * len(cred_fields),
            )
            return int(cursor.fetchone()[0])

    skip_status: str | None = None
    if encrypt_fn is None and _is_ephemeral_integration_key():
        skip_status = "skipped_ephemeral_key"
    elif encrypt_fn is None:
        # A malformed key (or an ephemeral one outside local/test) raises here.
        # Report and skip this step so the rest of the reconcile pass still runs.
        try:
            if monitor_mod._delivery_fernet() is None:
                skip_status = "skipped_no_key"
        except EncryptionKeyNotConfigured:
            skip_status = "skipped_invalid_key"
    if skip_status is not None:
        pending_count = _pending_plaintext_count()
        # An invalid key is a configuration error even with nothing pending:
        # keep reporting it so the command exits non-zero (see handle()).
        if not pending_count and skip_status != "skipped_invalid_key":
            return {"monitor_rows_encrypted": 0, "status": "clean"}
        if skip_status == "skipped_invalid_key":
            logger.warning(
                "monitor_delivery_credentials_encrypt_skipped",
                reason="invalid_encryption_key",
                pending_rows=pending_count,
            )
        return {
            "monitor_rows_encrypted": 0,
            "pending_plaintext_rows": pending_count,
            "status": skip_status,
        }

    encrypted_rows = 0
    last_pk: Any = None
    while True:
        with transaction.atomic(using=using):
            where_sql = sql.SQL("({pred})").format(pred=plaintext_pred)
            params: list[Any] = [prefix_like] * len(cred_fields)
            if last_pk is not None:
                where_sql = sql.SQL("{pk} > %s AND ({pred})").format(
                    pk=pk_ident, pred=plaintext_pred
                )
                params = [last_pk, *params]
            params.append(batch_size)
            with conn.cursor() as cursor:
                cursor.execute(
                    sql.SQL(
                        "SELECT {pk}, {cols} FROM {tbl} "
                        "WHERE {where} ORDER BY {pk} LIMIT %s FOR UPDATE"
                    ).format(
                        pk=pk_ident,
                        cols=col_idents,
                        tbl=tbl_ident,
                        where=where_sql,
                    ),
                    params,
                )
                locked_rows = cursor.fetchall()
            if not locked_rows:
                break
            for row in locked_rows:
                pk = row[0]
                last_pk = pk
                assignments: list[sql.Composable] = []
                update_params: list[Any] = []
                for field, val in zip(cred_fields, row[1:], strict=True):
                    if (
                        isinstance(val, str)
                        and val
                        and not val.startswith(resolved_prefix)
                    ):
                        encrypted_val = resolved_encrypt(val)
                        if (
                            isinstance(encrypted_val, str)
                            and encrypted_val != val
                            and encrypted_val.startswith(resolved_prefix)
                        ):
                            assignments.append(
                                sql.SQL("{col} = %s").format(col=sql.Identifier(field))
                            )
                            update_params.append(encrypted_val)
                if assignments:
                    update_params.append(pk)
                    with conn.cursor() as cursor:
                        cursor.execute(
                            sql.SQL("UPDATE {tbl} SET {sets} WHERE {pk} = %s").format(
                                tbl=tbl_ident,
                                sets=sql.SQL(", ").join(assignments),
                                pk=pk_ident,
                            ),
                            update_params,
                        )
                    encrypted_rows += 1
        if len(locked_rows) < batch_size:
            break

    if encrypted_rows == 0:
        return {"monitor_rows_encrypted": 0, "status": "clean"}
    return {"monitor_rows_encrypted": encrypted_rows, "status": "encrypted"}


def reconcile_model_hub_credentials(
    using: str = DEFAULT_DB_ALIAS,
) -> dict[str, Any]:
    """Idempotently encrypt any legacy Model Hub provider, secret, and custom model credentials.

    Runs in the post-rollout (or standalone ``all``) phase, after every pod can
    read ``enc::``. Fernet is the default; it is skipped only when the operator
    set ``FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=false``, when the integration key
    is ephemeral, or when no persistent, valid key is configured. A row that
    cannot be converted keeps its readable stored value and is reported in
    ``failed_rows``; the step never logs or returns credential values.
    """
    from model_hub.utils.credential_encryption import (
        backfill_provider_credentials,
        count_pending_provider_credentials,
        fernet_writes_opted_out,
        has_persistent_encryption_key,
    )

    pending = count_pending_provider_credentials(using=using)
    if pending["total"] == 0:
        return {
            "status": "clean",
            "api_keys_encrypted": 0,
            "secrets_encrypted": 0,
            "custom_models_encrypted": 0,
        }

    skipped = {
        "pending_rows": pending["total"],
        "api_keys_encrypted": 0,
        "secrets_encrypted": 0,
        "custom_models_encrypted": 0,
    }
    if fernet_writes_opted_out():
        return {"status": "skipped_write_fernet_disabled", **skipped}

    if _is_ephemeral_integration_key():
        return {"status": "skipped_ephemeral_key", **skipped}

    try:
        key_ok = has_persistent_encryption_key()
    except ValueError:
        key_ok = False
    if not key_ok:
        logger.warning(
            "model_hub_credentials_reencrypt_skipped",
            reason="no_persistent_valid_encryption_key",
            pending_rows=pending["total"],
        )
        return {"status": "skipped_no_encryption_key", **skipped}

    counts = backfill_provider_credentials(using=using, continue_on_error=True)
    failed = counts.get("failed", 0)
    if failed:
        logger.warning(
            "model_hub_credentials_reencrypt_partial",
            failed_rows=failed,
            encrypted_rows=counts["encrypted"],
        )
    return {
        "status": "partial" if failed else "encrypted",
        "api_keys_encrypted": counts["api_keys_encrypted"],
        "secrets_encrypted": counts["secrets_encrypted"],
        "custom_models_encrypted": counts["custom_models_encrypted"],
        "failed_rows": failed,
    }


def reconcile_org_config_secrets(using: str = DEFAULT_DB_ALIAS) -> dict[str, Any]:
    """Idempotently encrypt gateway org-config secrets still stored in clear.

    The config writer encrypts the cache, a2a, audit and alerting secrets of
    each version it saves; versions saved before it did, inactive and
    soft-deleted ones included, keep them in clear. Runs in the post-rollout
    (or standalone ``all``) phase: a pod of an earlier release pushes a stored
    secret as it is, so it must not find ciphertext. Skipped, with the rows
    left for a later run, when the integration key is ephemeral or no
    persistent, valid key is configured. Returns counts only, never a value.
    """
    try:
        from agentcc.services.org_config_secrets import (
            encrypt_stored_org_config_secrets,
        )
    except ImportError:
        return {"status": "clean", "rows_encrypted": 0, "values_encrypted": 0}
    from model_hub.utils.credential_encryption import has_persistent_encryption_key

    pending = encrypt_stored_org_config_secrets(using=using, dry_run=True)
    if pending["values_encrypted"] == 0:
        return {"status": "clean", "rows_encrypted": 0, "values_encrypted": 0}
    skipped = {
        "pending_rows": pending["rows_encrypted"],
        "pending_values": pending["values_encrypted"],
        "rows_encrypted": 0,
        "values_encrypted": 0,
    }
    if _is_ephemeral_integration_key():
        return {"status": "skipped_ephemeral_key", **skipped}
    if not has_persistent_encryption_key():
        logger.warning(
            "org_config_secrets_encrypt_skipped",
            reason="no_persistent_valid_encryption_key",
            pending_rows=pending["rows_encrypted"],
        )
        return {"status": "skipped_no_encryption_key", **skipped}
    counts = encrypt_stored_org_config_secrets(using=using)
    return {
        "status": "encrypted",
        "rows_encrypted": counts["rows_encrypted"],
        "values_encrypted": counts["values_encrypted"],
    }


def reconcile_org_api_keys(*, using: str = DEFAULT_DB_ALIAS) -> dict[str, Any]:
    """Idempotently seal legacy plaintext OrgApiKey secrets once persistent keys exist."""
    from accounts import api_secrets
    from accounts.management.commands.seal_org_api_keys import (
        inspect_status,
        run_backfill,
        seal_columns_present,
    )
    from accounts.services.org_api_key_secret import (
        has_api_secret_pepper,
        has_persistent_encryption_key,
    )
    from integrations.services.credentials import EncryptionKeyNotConfigured

    if not seal_columns_present(using=using):
        return {
            "sealed": 0,
            "updated": 0,
            "status": "skipped_schema_not_migrated",
        }

    status_counts = inspect_status(using=using)
    if (
        status_counts["legacy_plaintext"] == 0
        and status_counts["needs_hash_or_hint"] == 0
    ):
        return {"sealed": 0, "updated": 0, **status_counts, "status": "clean"}

    try:
        has_key = has_persistent_encryption_key()
    except EncryptionKeyNotConfigured:
        return {
            "sealed": 0,
            "updated": 0,
            **status_counts,
            "status": "skipped_invalid_key",
        }
    if not has_key:
        return {
            "sealed": 0,
            "updated": 0,
            **status_counts,
            "status": "skipped_ephemeral_key",
        }

    try:
        has_pepper = has_api_secret_pepper()
    except api_secrets.ApiSecretConfigError:
        return {
            "sealed": 0,
            "updated": 0,
            **status_counts,
            "status": "skipped_invalid_pepper",
        }
    if not has_pepper:
        return {
            "sealed": 0,
            "updated": 0,
            **status_counts,
            "status": "skipped_unconfigured_pepper",
        }

    return run_backfill(batch_size=BATCH_SIZE, using=using)


def _seal_command_supports_check(seal_mod: Any) -> bool:
    """Return True when seal_org_api_keys exposes the --check status gate."""
    if hasattr(seal_mod, "check_status"):
        return True
    cmd_cls = getattr(seal_mod, "Command", None)
    if cmd_cls is None:
        return False
    parser = cmd_cls().create_parser("manage.py", "seal_org_api_keys")
    return "--check" in parser._option_string_actions


def verify_org_api_keys_sealed(*, using: str = DEFAULT_DB_ALIAS) -> dict[str, Any]:
    """Run the read-only OrgApiKey seal/hash status check and fail closed on pending rows."""
    from accounts import api_secrets
    from accounts.management.commands import seal_org_api_keys as seal_mod
    from accounts.services.org_api_key_secret import has_api_secret_pepper

    if not seal_mod.seal_columns_present(using=using):
        return {"status": "skipped_schema_not_migrated"}

    if _seal_command_supports_check(seal_mod):
        out = StringIO()
        call_command(
            "seal_org_api_keys",
            "--status",
            "--check",
            "--database",
            using,
            stdout=out,
        )
        raw = out.getvalue().strip()
        return json.loads(raw) if raw else {"status": "clean"}

    try:
        pepper_configured = has_api_secret_pepper()
    except api_secrets.ApiSecretConfigError as exc:
        raise CommandError(str(exc)) from exc
    counts = seal_mod.inspect_status(using=using)
    if not pepper_configured:
        return counts
    pending_keys = (
        "legacy_plaintext",
        "missing_hash",
        "rehash_needed",
        "missing_hint",
        "undecryptable",
    )
    failing = [f"{key}={counts[key]}" for key in pending_keys if counts[key] > 0]
    if failing:
        raise CommandError(
            "OrgApiKey seal/hash check failed ("
            + ", ".join(failing)
            + "). Run `python manage.py seal_org_api_keys` to seal and hash remaining keys."
        )
    return counts


def reconcile_mcp_usage(using: str = DEFAULT_DB_ALIAS) -> dict[str, int]:
    """Idempotently replace raw publish_skill file payloads in legacy MCPUsageRecords with digests."""
    try:
        from mcp_server.usage_helpers import scrub_publish_skill_usage_records
    except ImportError:
        return {"publish_skill_records_scrubbed": 0}
    return {
        "publish_skill_records_scrubbed": scrub_publish_skill_usage_records(using=using)
    }


def _keyset_null_update(qs, field: str, default: Any, *, using: str) -> int:
    """Update ``field=default`` where ``isnull`` in bounded 500-row keyset chunks."""
    updated = 0
    last_pk: Any = None
    while True:
        chunk_qs = qs.filter(**{f"{field}__isnull": True})
        if last_pk is not None:
            chunk_qs = chunk_qs.filter(pk__gt=last_pk)
        pks = list(chunk_qs.order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE])
        if not pks:
            break
        with transaction.atomic(using=using):
            updated += qs.filter(pk__in=pks, **{f"{field}__isnull": True}).update(
                **{field: default}
            )
        last_pk = pks[-1]
        if len(pks) < BATCH_SIZE:
            break
    return updated


def reconcile_v2_dataset_experiment_state(
    using: str = DEFAULT_DB_ALIAS,
) -> dict[str, int]:
    """Normalize legacy NULL JSON fields on DatasetVersion / ExperimentRun in bounded batches."""
    normalized = {
        "dataset_versions_normalized": 0,
        "dataset_version_items_normalized": 0,
        "experiment_runs_normalized": 0,
    }
    try:
        dv_mod = importlib.import_module("model_hub.models.dataset_versions")
        DatasetVersion = getattr(dv_mod, "DatasetVersion", None)
        DatasetVersionItem = getattr(dv_mod, "DatasetVersionItem", None)
    except ImportError:
        DatasetVersion = None
        DatasetVersionItem = None
    if DatasetVersion is not None:
        normalized["dataset_versions_normalized"] = _keyset_null_update(
            DatasetVersion._base_manager.using(using),
            "metadata",
            {},
            using=using,
        )
    if DatasetVersionItem is not None:
        mgr = DatasetVersionItem._base_manager.using(using)
        normalized["dataset_version_items_normalized"] = _keyset_null_update(
            mgr, "input", {}, using=using
        ) + _keyset_null_update(mgr, "metadata", {}, using=using)

    try:
        exp_mod = importlib.import_module("model_hub.models.experiments")
        ExperimentRun = getattr(exp_mod, "ExperimentRun", None)
    except ImportError:
        ExperimentRun = None
    if ExperimentRun is not None:
        mgr = ExperimentRun._base_manager.using(using)
        normalized["experiment_runs_normalized"] = (
            _keyset_null_update(mgr, "metadata", {}, using=using)
            + _keyset_null_update(mgr, "model_config", {}, using=using)
            + _keyset_null_update(mgr, "evaluator_versions", [], using=using)
        )
    return normalized


def _guardrail_secret_blob_count(using: str) -> int | None:
    """Count guardrail policies that hold an encrypted credential blob.

    Read only. Returns None when the table cannot be read (for example on a
    partial migrate), so the caller never fails because of this check.
    """
    try:
        gp_mod = importlib.import_module("agentcc.models.guardrail_policy")
        Policy = getattr(gp_mod, "AgentccGuardrailPolicy", None)
        if Policy is None:
            return None
        with transaction.atomic(using=using):
            return int(
                Policy._base_manager.using(using)
                .filter(encrypted_check_configs__isnull=False)
                .exclude(encrypted_check_configs=b"")
                .count()
            )
    except Exception:
        logger.warning("guardrail_secret_blob_count_unavailable", exc_info=True)
        return None


def reconcile_all(
    *,
    phase: str | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> dict[str, Any]:
    """Run all requested reconciliation steps idempotently and return a structured summary.

    No step may change guardrail credential blobs. Their count is read before
    and after the steps and reported in the summary; a drop is logged as a
    warning. It is not raised: during a rolling deploy, live traffic can
    legitimately change the count, and the post_migrate hook re-raises.
    """
    effective_phase = phase or default_reconcile_phase()
    summary: dict[str, Any] = {"phase": effective_phase}
    blobs_before = _guardrail_secret_blob_count(using)

    if effective_phase in ("all", "expand"):
        summary["datasets"] = reconcile_datasets(using=using)
        summary["experiments"] = reconcile_experiments(using=using)
        summary["dataset_experiment_v2"] = reconcile_v2_dataset_experiment_state(
            using=using
        )
        summary["evals"] = reconcile_evals(using=using)
        summary["prompts"] = reconcile_prompts(using=using)

    if effective_phase in ("all", "post-rollout"):
        summary["monitors"] = reconcile_monitor_delivery_credentials(using=using)
        summary["model_hub_credentials"] = reconcile_model_hub_credentials(using=using)
        summary["org_config_secrets"] = reconcile_org_config_secrets(using=using)
        summary["org_api_keys"] = reconcile_org_api_keys(using=using)
        summary["mcp_usage"] = reconcile_mcp_usage(using=using)

    # A step that skips (for example because the encryption key is missing or
    # invalid) leaves its rows for a later run; the other steps still run.
    # Name those steps so the pass reports a clear partial result.
    skipped_steps = [
        name
        for name, result in summary.items()
        if isinstance(result, dict)
        and str(result.get("status", "")).startswith("skipped_")
    ]
    summary["skipped_steps"] = skipped_steps
    summary["status"] = "partial" if skipped_steps else "complete"
    if skipped_steps:
        logger.warning(
            "oss_upgrade_reconcile_partial",
            phase=effective_phase,
            skipped_steps=skipped_steps,
        )

    blobs_after = _guardrail_secret_blob_count(using)
    summary["guardrail_secret_blobs"] = {
        "before": blobs_before,
        "after": blobs_after,
    }
    if (
        blobs_before is not None
        and blobs_after is not None
        and blobs_after < blobs_before
    ):
        logger.warning(
            "guardrail_secret_blobs_dropped_during_reconcile",
            phase=effective_phase,
            before=blobs_before,
            after=blobs_after,
        )

    return summary


class Command(BaseCommand):
    help = (
        "Idempotently reconcile legacy OSS/Cloud user data formats after schema "
        "migrations (Datasets, Experiments, Evals, Prompts, Alerts)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--phase",
            choices=("all", "expand", "post-rollout"),
            default=None,
            help=(
                "Reconciliation phase: expand (rolling pre-upgrade safe), "
                "post-rollout (secret encryption backfill), or all (standalone)."
            ),
        )
        parser.add_argument(
            "--database",
            default=DEFAULT_DB_ALIAS,
            help="Django database alias to reconcile (default: default).",
        )

    def handle(self, *args, **options):
        using = options.get("database") or DEFAULT_DB_ALIAS
        summary = reconcile_all(
            phase=options.get("phase"),
            using=using,
        )
        if summary.get("phase") in ("all", "post-rollout"):
            summary["org_api_keys_check"] = verify_org_api_keys_sealed(using=using)
        self.stdout.write(json.dumps(summary, sort_keys=True))
        # Every step has run and the summary is written. An invalid
        # INTEGRATION_ENCRYPTION_KEY still fails the command, so the
        # post-upgrade Job fails and the operator fixes the key and re-runs.
        # Name the steps only; never the key or any stored value.
        invalid_key_steps = [
            name
            for name, result in summary.items()
            if isinstance(result, dict)
            and result.get("status") == "skipped_invalid_key"
        ]
        if invalid_key_steps:
            raise CommandError(
                "INTEGRATION_ENCRYPTION_KEY is not a valid Fernet key (or is "
                "ephemeral outside local/test mode); skipped steps: "
                + ", ".join(invalid_key_steps)
                + ". The other steps ran. Fix the key and re-run "
                "`python manage.py reconcile_oss_upgrade_data --phase post-rollout`."
            )
