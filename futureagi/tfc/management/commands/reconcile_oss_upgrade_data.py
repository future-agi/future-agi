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
  active) in atomic lock-safe batches.
- all (default for Standalone local upgrades where the API is stopped behind
  the bootstrap starting page): runs both expand and post-rollout.

Every step is batched, non-destructive, safe on empty or populated legacy
tables, and strictly idempotent across repeated runs.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import DEFAULT_DB_ALIAS, DatabaseError, transaction
from django.db.models import Q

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
    return (
        env_type == "local"
        and not os.environ.get("INTEGRATION_ENCRYPTION_KEY", "").strip()
    )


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

    with transaction.atomic(using=using):
        null_fixed += qs.filter(dataset_config__isnull=True).update(dataset_config={})
        null_fixed += qs.filter(column_config__isnull=True).update(column_config={})
        null_fixed += qs.filter(eval_reasons__isnull=True).update(eval_reasons=[])

    last_pk: Any = None
    while True:
        page_qs = qs.exclude(column_order=[]).only("id", "column_order").order_by("pk")
        if last_pk is not None:
            page_qs = page_qs.filter(pk__gt=last_pk)
        batch = list(page_qs[:BATCH_SIZE])
        if not batch:
            break
        last_pk = batch[-1].pk
        chunk: list[tuple[Any, list[Any], list[uuid.UUID]]] = []
        for dataset in batch:
            raw_order = list(dataset.column_order or [])
            valid_uuids: list[uuid.UUID] = []
            for entry in raw_order:
                try:
                    valid_uuids.append(uuid.UUID(str(entry)))
                except (ValueError, TypeError):
                    continue
            chunk.append((dataset.pk, raw_order, valid_uuids))
        order_pruned += _prune_dataset_column_order_chunk(qs, chunk, using=using)

    return {"null_json_normalized": null_fixed, "column_order_pruned": order_pruned}


def reconcile_experiments(using: str = DEFAULT_DB_ALIAS) -> dict[str, int]:
    """Ensure legacy v1/v2 experiment rows never hold NULL JSON configs."""
    from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable

    legacy_table_fixed = 0
    dataset_table_fixed = 0
    with transaction.atomic(using=using):
        legacy_table_fixed += (
            ExperimentsTable._base_manager.using(using)
            .filter(prompt_config__isnull=True)
            .update(prompt_config=[])
        )
        dataset_table_fixed += (
            ExperimentDatasetTable._base_manager.using(using)
            .filter(legacy_prompt_config__isnull=True)
            .update(legacy_prompt_config={})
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

    blank_eval_type_q = Q(eval_type="") | Q(eval_type__isnull=True)
    last_pk: Any = None
    while True:
        page_qs = (
            qs.filter(blank_eval_type_q)
            .only("id", "config", "eval_type", "eval_tags")
            .order_by("pk")
        )
        if last_pk is not None:
            page_qs = page_qs.filter(pk__gt=last_pk)
        batch = list(page_qs[:BATCH_SIZE])
        if not batch:
            break
        last_pk = batch[-1].pk
        grouped_pks: dict[str, list[Any]] = {}
        for tpl in batch:
            cfg = tpl.config if isinstance(tpl.config, dict) else {}
            type_id = str(cfg.get("eval_type_id") or "").strip()
            tags = {str(tag).lower() for tag in (tpl.eval_tags or []) if tag}
            if tags & _AGENT_EVAL_TAGS or type_id in _AGENT_EVAL_TYPE_IDS:
                inferred = "agent"
            elif type_id in _CODE_EVAL_TYPE_IDS:
                inferred = "code"
            else:
                inferred = "llm"
            grouped_pks.setdefault(inferred, []).append(tpl.pk)
        with transaction.atomic(using=using):
            for inferred, pks in grouped_pks.items():
                updated += (
                    qs.filter(pk__in=pks)
                    .filter(blank_eval_type_q)
                    .update(eval_type=inferred)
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
    except (ImportError, DatabaseError):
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
) -> dict[str, Any]:
    """Idempotently encrypt any legacy plaintext UserAlertMonitor delivery URLs at rest.

    Only runs when EncryptedDeliveryField / encrypt_delivery_credential is active
    on tracer.models.monitor (or explicitly supplied in tests) and a persistent
    encryption key is configured. Safe to run repeatedly; leaves NULL/empty/already-
    encrypted rows untouched and never leaks webhook URLs in logs.
    """
    from tracer.models import monitor as monitor_mod
    from tracer.models.monitor import UserAlertMonitor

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

    qs = UserAlertMonitor._base_manager.using(using)
    conn = connections[using]
    tbl_ident = sql.Identifier(UserAlertMonitor._meta.db_table)
    pk_ident = sql.Identifier(UserAlertMonitor._meta.pk.column)
    ephemeral_key = encrypt_fn is None and _is_ephemeral_integration_key()
    pending_count = 0
    encrypted_rows = 0
    last_pk: Any = None

    while True:
        with conn.cursor() as cursor:
            if last_pk is None:
                cursor.execute(
                    sql.SQL(
                        "SELECT {pk}, slack_webhook_url, webhook_url FROM {tbl} "
                        "WHERE slack_webhook_url IS NOT NULL OR webhook_url IS NOT NULL "
                        "ORDER BY {pk} LIMIT %s"
                    ).format(pk=pk_ident, tbl=tbl_ident),
                    [BATCH_SIZE],
                )
            else:
                cursor.execute(
                    sql.SQL(
                        "SELECT {pk}, slack_webhook_url, webhook_url FROM {tbl} "
                        "WHERE {pk} > %s AND (slack_webhook_url IS NOT NULL OR webhook_url IS NOT NULL) "
                        "ORDER BY {pk} LIMIT %s"
                    ).format(pk=pk_ident, tbl=tbl_ident),
                    [last_pk, BATCH_SIZE],
                )
            raw_rows = cursor.fetchall()

        if not raw_rows:
            break
        last_pk = raw_rows[-1][0]

        batch_pks: list[Any] = []
        for pk, slack_raw, webhook_raw in raw_rows:
            needs_enc = (
                isinstance(slack_raw, str)
                and bool(slack_raw)
                and not slack_raw.startswith(resolved_prefix)
            ) or (
                isinstance(webhook_raw, str)
                and bool(webhook_raw)
                and not webhook_raw.startswith(resolved_prefix)
            )
            if needs_enc:
                batch_pks.append(pk)

        if not batch_pks:
            continue

        pending_count += len(batch_pks)
        if ephemeral_key:
            continue

        with transaction.atomic(using=using):
            with conn.cursor() as cursor:
                cursor.execute(
                    sql.SQL(
                        "SELECT {pk}, slack_webhook_url, webhook_url FROM {tbl} "
                        "WHERE {pk} = ANY(%s) ORDER BY {pk} FOR UPDATE"
                    ).format(pk=pk_ident, tbl=tbl_ident),
                    [batch_pks],
                )
                locked = {
                    r[0]: {"slack_webhook_url": r[1], "webhook_url": r[2]}
                    for r in cursor.fetchall()
                }
            for pk in batch_pks:
                row = locked.get(pk)
                if row is None:
                    continue
                updates: dict[str, str] = {}
                for field in ("slack_webhook_url", "webhook_url"):
                    val = row.get(field)
                    if (
                        isinstance(val, str)
                        and val
                        and not val.startswith(resolved_prefix)
                    ):
                        updates[field] = resolved_encrypt(val)
                if updates:
                    qs.filter(pk=pk).update(**updates)
                    encrypted_rows += 1

    if pending_count == 0:
        return {"monitor_rows_encrypted": 0, "status": "clean"}

    if ephemeral_key:
        return {
            "monitor_rows_encrypted": 0,
            "pending_plaintext_rows": pending_count,
            "status": "skipped_ephemeral_key",
        }

    return {"monitor_rows_encrypted": encrypted_rows, "status": "encrypted"}


def reconcile_all(
    *,
    phase: str | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> dict[str, Any]:
    """Run all requested reconciliation steps idempotently and return a structured summary."""
    effective_phase = phase or default_reconcile_phase()
    summary: dict[str, Any] = {"phase": effective_phase}

    if effective_phase in ("all", "expand"):
        summary["datasets"] = reconcile_datasets(using=using)
        summary["experiments"] = reconcile_experiments(using=using)
        summary["evals"] = reconcile_evals(using=using)
        summary["prompts"] = reconcile_prompts(using=using)

    if effective_phase in ("all", "post-rollout"):
        summary["monitors"] = reconcile_monitor_delivery_credentials(using=using)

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
        summary = reconcile_all(
            phase=options.get("phase"),
            using=options.get("database") or DEFAULT_DB_ALIAS,
        )
        self.stdout.write(json.dumps(summary, sort_keys=True))
