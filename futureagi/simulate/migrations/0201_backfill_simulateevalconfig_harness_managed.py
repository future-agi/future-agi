"""Backfill ``SimulateEvalConfig.harness_managed`` for existing harness result columns.

Scans ``SimulateEvalConfig`` rows with ``harness_managed=False`` in keyset-paginated
batches of 500 under ``atomic = False`` (with short per-batch transactions only when
rows match). Uses frozen constants and historical models only:

1. Primary signal: deterministic UUID5 match against the harness evaluation namespace
   ``uuid5(_HARNESS_EVAL_NAMESPACE, f"{run_test_id}:{eval_template_id}:{name}")``.
2. Secondary fallback: for candidate rows that did not match (1) — either a UUID5
   primary key outside the selected-eval namespace (catching renamed hosted/SDK
   harness columns, including mapped ones) or an unmapped config on a hosted harness
   run — verify concrete harness verdict evidence via a run-test-scoped ``EXISTS``
   query on ``CallExecution.eval_outputs`` (``source == "harness"`` or
   ``held.source == "harness"``). A UUID5 shape alone never flips the flag without
   stored harness output evidence.
3. Ambiguous rows remain ``harness_managed=False`` (fail-safe editable).

Reverse is a no-op so rolling back this backfill does not clear live writes from
running pods.
"""

import uuid

import structlog
from django.db import migrations, transaction
from django.db.models import F, Q
from django.db.models.fields.json import KeyTextTransform, KeyTransform

logger = structlog.get_logger(__name__)

# Frozen copies of live constants so future service changes never alter migration behavior.
_HARNESS_EVAL_NAMESPACE = uuid.UUID("754ea237-3306-4c91-a718-c3e1c304689c")
_SELECTED_EVAL_NAMESPACE = uuid.UUID("2b0f2f19-2c65-4b1e-9c9a-2f1a3b4c5d6e")
BATCH_SIZE = 500


def _has_harness_eval_output(CallExecution, alias: str, run_test_id, config_id) -> bool:
    config_key = str(config_id)
    entry = KeyTransform(config_key, F("eval_outputs"))
    return (
        CallExecution._base_manager.using(alias)
        .filter(
            test_execution__run_test_id=run_test_id,
            eval_outputs__has_key=config_key,
        )
        .annotate(
            _src=KeyTextTransform("source", entry),
            _held_src=KeyTextTransform("source", KeyTransform("held", entry)),
        )
        .filter(Q(_src="harness") | Q(_held_src="harness"))
        .exists()
    )


def backfill_harness_managed_eval_configs(apps, schema_editor) -> None:
    alias = schema_editor.connection.alias
    SimulateEvalConfig = apps.get_model("simulate", "SimulateEvalConfig")
    HostedHarnessJob = apps.get_model("simulate", "HostedHarnessJob")
    CallExecution = apps.get_model("simulate", "CallExecution")

    after_id = None
    updated_total = 0

    while True:
        page = (
            SimulateEvalConfig._base_manager.using(alias)
            .filter(harness_managed=False)
            .only("id", "run_test_id", "eval_template_id", "name", "mapping")
            .order_by("id")
        )
        if after_id is not None:
            page = page.filter(id__gt=after_id)
        rows = list(page[:BATCH_SIZE])
        if not rows:
            break

        matched_ids: list[uuid.UUID] = []
        uuid5_candidates = []
        unmapped_candidates = []

        for row in rows:
            if row.name and row.id == uuid.uuid5(
                _HARNESS_EVAL_NAMESPACE,
                f"{row.run_test_id}:{row.eval_template_id}:{row.name}",
            ):
                matched_ids.append(row.id)
                continue

            if isinstance(row.id, uuid.UUID) and row.id.version == 5:
                selected_id = uuid.uuid5(
                    _SELECTED_EVAL_NAMESPACE,
                    f"{row.run_test_id}:{row.eval_template_id}",
                )
                if row.id != selected_id:
                    uuid5_candidates.append(row)
                    continue

            if not (isinstance(row.mapping, dict) and bool(row.mapping)):
                unmapped_candidates.append(row)

        fallback_candidates = list(uuid5_candidates)
        if unmapped_candidates:
            hosted_run_test_ids = set(
                HostedHarnessJob._base_manager.using(alias)
                .filter(
                    run_test_id__in={row.run_test_id for row in unmapped_candidates}
                )
                .values_list("run_test_id", flat=True)
                .distinct()
            )
            fallback_candidates.extend(
                row
                for row in unmapped_candidates
                if row.run_test_id in hosted_run_test_ids
            )

        for row in fallback_candidates:
            if _has_harness_eval_output(CallExecution, alias, row.run_test_id, row.id):
                matched_ids.append(row.id)

        if matched_ids:
            with transaction.atomic(using=alias):
                updated_total += (
                    SimulateEvalConfig._base_manager.using(alias)
                    .filter(id__in=matched_ids, harness_managed=False)
                    .update(harness_managed=True)
                )

        if len(rows) < BATCH_SIZE:
            break
        after_id = rows[-1].id

    logger.info(
        "backfill_simulateevalconfig_harness_managed_completed",
        updated=updated_total,
    )


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:simulate_call_execution",
        "postgres:simulate_eval_config",
        "postgres:simulate_hosted_harness_job",
        "postgres:simulate_test_execution",
    ],
    "mitigation": (
        "Non-atomic migration (atomic=False) walking SimulateEvalConfig rows "
        "with harness_managed=False via indexed id__gt keyset pagination in "
        "500-row batches; opens a short per-batch transaction.atomic() only "
        "when matched_ids is non-empty, uses a run-test-scoped EXISTS check on "
        "CallExecution.eval_outputs for fallback candidates, is strictly "
        "idempotent on re-run, and uses a no-op reverse to preserve live writes."
    ),
    "reviewer": "khushalsonawat",
    "review": (
        "https://github.com/future-agi/future-agi/pull/12406#discussion_r4986738564"
    ),
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("simulate", "0200_simulateevalconfig_harness_managed"),
    ]

    operations = [
        migrations.RunPython(
            backfill_harness_managed_eval_configs,
            migrations.RunPython.noop,
            atomic=False,
        ),
    ]
