"""Automatic, idempotent, rolling-deploy-safe legacy user-data reconciliation.

Invoked automatically during manage.py bootstrap_install (both Standalone
bin/install / bootstrap.py upgrades and Kubernetes/Helm pre-upgrade
hooks) right after migrate and seed_system_evals.

Expand-contract phases:
- expand (default for hosted/Helm pre-upgrade rolling deploys where older
  pods may still serve traffic): runs ONLY 100% old-pod-compatible normalizations
  for Datasets, Experiments, Evals, Prompts, and Guardrails.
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

HOSTED_ENV_TYPES = frozenset({"prod", "production", "staging"})
BATCH_SIZE = 500

# Mapping frozen from model_hub/migrations/0077_add_eval_type.py for restoring
# or upgrading pre-0077 EvalTemplate rows whose eval_type is blank.
_AGENT_EVAL_TYPE_IDS = frozenset({"AgentEvaluator"})
_LLM_EVAL_TYPE_IDS = frozenset(
    {
        "CustomPromptEvaluator",
        "CustomPrompt",
        "Groundedness",
        "GroundedEvaluator",
        "LlmEvaluator",
        "BaseEvaluator",
        "OutputEvaluator",
        "PerplexityEvaluator",
        "ChunkUtilization",
        "ChunkAttribution",
        "ConversationResolution",
        "PiiDetection",
        "AudioTranscriptionEvaluator",
        "ImageInstructionEvaluator",
        "ContextSimilarity",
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


def reconcile_datasets(using: str = DEFAULT_DB_ALIAS) -> dict[str, int]:
    """Normalize NULL JSON configs and prune dangling column_order UUIDs on legacy Datasets."""
    from model_hub.models.develop_dataset import Column, Dataset

    null_fixed = 0
    order_pruned = 0
    qs = Dataset._base_manager.using(using)

    with transaction.atomic(using=using):
        null_fixed += qs.filter(dataset_config__isnull=True).update(dataset_config={})
        null_fixed += qs.filter(column_config__isnull=True).update(column_config={})
        null_fixed += qs.filter(eval_reasons__isnull=True).update(eval_reasons=[])

    for dataset in (
        qs.exclude(column_order=[])
        .only("id", "column_order")
        .iterator(chunk_size=BATCH_SIZE)
    ):
        raw_order = dataset.column_order or []
        valid_uuids: list[uuid.UUID] = []
        for entry in raw_order:
            try:
                valid_uuids.append(uuid.UUID(str(entry)))
            except (ValueError, TypeError):
                continue
        existing = (
            set(
                Column._base_manager.using(using)
                .filter(id__in=valid_uuids)
                .values_list("id", flat=True)
            )
            if valid_uuids
            else set()
        )
        cleaned = [str(uid) for uid in valid_uuids if uid in existing]
        if cleaned != list(raw_order):
            with transaction.atomic(using=using):
                qs.filter(pk=dataset.pk).update(column_order=cleaned)
            order_pruned += 1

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
    """Backfill blank eval_type on any legacy EvalTemplate rows without mutating valid rows."""
    from model_hub.models.evaluation import EvalTemplate

    updated = 0
    qs = EvalTemplate._base_manager.using(using)
    if not hasattr(EvalTemplate, "eval_type"):
        return {"eval_templates_normalized": 0}

    candidates = qs.filter(eval_type__in=["", None]).only("id", "config", "eval_type")
    for tpl in candidates.iterator(chunk_size=BATCH_SIZE):
        cfg = tpl.config if isinstance(tpl.config, dict) else {}
        type_id = str(cfg.get("eval_type_id") or "").strip()
        if type_id in _AGENT_EVAL_TYPE_IDS:
            inferred = "agent"
        elif type_id in _LLM_EVAL_TYPE_IDS:
            inferred = "llm"
        elif type_id:
            inferred = "code"
        else:
            continue
        with transaction.atomic(using=using):
            qs.filter(pk=tpl.pk).update(eval_type=inferred)
        updated += 1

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


def reconcile_guardrails(using: str = DEFAULT_DB_ALIAS) -> dict[str, int]:
    """Ensure legacy __ui_guardrails__ rows do not keep stale encrypted_check_configs."""
    try:
        from agentcc.models import AgentccGuardrailPolicy
    except ImportError:
        return {"stuck_guardrail_configs_cleared": 0}

    with transaction.atomic(using=using):
        cleared = (
            AgentccGuardrailPolicy._base_manager.using(using)
            .filter(name="__ui_guardrails__", encrypted_check_configs__isnull=False)
            .update(encrypted_check_configs=None)
        )
    return {"stuck_guardrail_configs_cleared": cleared}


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
    with conn.cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT {pk}, slack_webhook_url, webhook_url FROM {tbl}").format(
                pk=pk_ident, tbl=tbl_ident
            )
        )
        raw_rows = cursor.fetchall()
    pending: list[tuple[Any, dict[str, str]]] = []
    for pk, slack_raw, webhook_raw in raw_rows:
        updates: dict[str, str] = {}
        if (
            isinstance(slack_raw, str)
            and slack_raw
            and not slack_raw.startswith(resolved_prefix)
        ):
            updates["slack_webhook_url"] = slack_raw
        if (
            isinstance(webhook_raw, str)
            and webhook_raw
            and not webhook_raw.startswith(resolved_prefix)
        ):
            updates["webhook_url"] = webhook_raw
        if updates:
            pending.append((pk, updates))

    if not pending:
        return {"monitor_rows_encrypted": 0, "status": "clean"}

    if encrypt_fn is None and _is_ephemeral_integration_key():
        return {
            "monitor_rows_encrypted": 0,
            "pending_plaintext_rows": len(pending),
            "status": "skipped_ephemeral_key",
        }

    encrypted_rows = 0
    for idx in range(0, len(pending), BATCH_SIZE):
        chunk = pending[idx : idx + BATCH_SIZE]
        with transaction.atomic(using=using):
            pks = [pk for pk, _ in chunk]
            with conn.cursor() as cursor:
                cursor.execute(
                    sql.SQL(
                        "SELECT {pk}, slack_webhook_url, webhook_url FROM {tbl} "
                        "WHERE {pk} = ANY(%s) FOR UPDATE"
                    ).format(pk=pk_ident, tbl=tbl_ident),
                    [pks],
                )
                locked = {
                    r[0]: {"slack_webhook_url": r[1], "webhook_url": r[2]}
                    for r in cursor.fetchall()
                }
            for pk, _ in chunk:
                row = locked.get(pk)
                if row is None:
                    continue
                updates = {}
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
        summary["guardrails"] = reconcile_guardrails(using=using)

    if effective_phase in ("all", "post-rollout"):
        summary["monitors"] = reconcile_monitor_delivery_credentials(using=using)

    return summary


class Command(BaseCommand):
    help = (
        "Idempotently reconcile legacy OSS/Cloud user data formats after schema "
        "migrations (Datasets, Experiments, Evals, Prompts, Guardrails, Alerts)."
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
