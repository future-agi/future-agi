"""Preserve queue items and their annotations; do not guess a source project.

Any unresolved legacy items without a project belong to a distinct
unknown-project namespace: one active row per queue/kind/ID, not a wildcard
that blocks a subsequently verified project. Keep existing stamps (including
the soft ID on project erasure). No new CH reads or row rewrites.

Production-safety design for high-volume ``model_hub_queueitem``:
- ``atomic = False`` so every index build and drop runs ``CONCURRENTLY``
  without taking a write-blocking ``ACCESS EXCLUSIVE`` or long ``SHARE`` lock.
- A read-only preflight duplicate check runs first and raises an actionable
  ``RuntimeError`` naming offending ``(queue_id, ...)`` rows rather than
  silently dropping data.
- All six replacement partial unique indexes are built via
  ``CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS`` while the three stricter
  old indexes remain in place; only after all six succeed are the three old
  indexes dropped via ``DROP INDEX CONCURRENTLY IF EXISTS``.
- Reverse migration runs a preflight collision check for ``(queue_id, <fk>_id)``
  first, then restores the three old indexes concurrently before dropping the
  six new indexes concurrently.
"""

from django.db import migrations, models

# The release gate requires an actual human review URL and reviewer before
# rollout; leave both unset until that review exists.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["constraint", "data_migration"],
    "tables": ["postgres:model_hub_queueitem"],
    "mitigation": (
        "Non-atomic (atomic=False) online rollout on model_hub_queueitem: a "
        "read-only preflight RunPython check detects any duplicate active "
        "(queue_id, project_id, <fk>_id) or legacy (queue_id, <fk>_id) rows "
        "and fails fast with offending keys without modifying data; all six "
        "partial unique indexes are built via CREATE UNIQUE INDEX CONCURRENTLY "
        "IF NOT EXISTS (no write-blocking table lock) while the stricter old "
        "indexes stay active; the three old indexes are then dropped via DROP "
        "INDEX CONCURRENTLY IF EXISTS. Django state is synced via "
        "SeparateDatabaseAndState. Rehearse on production-sized data before "
        "rollout. Reverse runs a preflight collision check before restoring "
        "the old indexes concurrently and dropping the six new indexes."
    ),
    "reviewer": "",
    "review": "",
    "large_volume_rehearsal": True,
}

TABLE = "model_hub_queueitem"
TELEMETRY_FKS = ("trace", "observation_span", "trace_session")
PREFLIGHT_SAMPLE_LIMIT = 10


def _new_index_name(fk: str, *, legacy: bool) -> str:
    return f"unique_queue_{'legacy' if legacy else 'project'}_{fk}"


def _old_index_name(fk: str) -> str:
    return f"unique_queue_{fk}"


def _create_new_index_sql(fk: str, *, legacy: bool) -> str:
    name = _new_index_name(fk, legacy=legacy)
    col = f"{fk}_id"
    if legacy:
        return (
            f'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "{name}" '
            f'ON "{TABLE}" ("queue_id", "{col}") '
            f'WHERE (NOT "deleted" AND "project_id" IS NULL AND "{col}" IS NOT NULL);'
        )
    return (
        f'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "{name}" '
        f'ON "{TABLE}" ("queue_id", "project_id", "{col}") '
        f'WHERE (NOT "deleted" AND "project_id" IS NOT NULL AND "{col}" IS NOT NULL);'
    )


def _create_old_index_sql(fk: str) -> str:
    name = _old_index_name(fk)
    col = f"{fk}_id"
    return (
        f'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "{name}" '
        f'ON "{TABLE}" ("queue_id", "{col}") '
        f'WHERE (NOT "deleted" AND "{col}" IS NOT NULL);'
    )


def _drop_index_sql(name: str) -> str:
    return f'DROP INDEX CONCURRENTLY IF EXISTS "{name}";'


def _new_state_constraint(fk: str, *, legacy: bool) -> models.UniqueConstraint:
    return models.UniqueConstraint(
        fields=["queue", fk] if legacy else ["queue", "project", fk],
        condition=models.Q(
            deleted=False,
            project__isnull=legacy,
            **{f"{fk}__isnull": False},
        ),
        name=_new_index_name(fk, legacy=legacy),
    )


def preflight_check_new_uniqueness(apps, schema_editor) -> None:
    """Abort before index creation if any active rows violate the new uniqueness."""
    del apps
    offenders: list[str] = []
    with schema_editor.connection.cursor() as cursor:
        for fk in TELEMETRY_FKS:
            col = f"{fk}_id"
            cursor.execute(
                f'SELECT "queue_id", "project_id", "{col}", COUNT(*) '
                f'FROM "{TABLE}" '
                f'WHERE NOT "deleted" AND "project_id" IS NOT NULL '
                f'AND "{col}" IS NOT NULL '
                f'GROUP BY "queue_id", "project_id", "{col}" '
                f"HAVING COUNT(*) > 1 "
                f"LIMIT {PREFLIGHT_SAMPLE_LIMIT}"
            )
            project_dups = cursor.fetchall()
            if project_dups:
                sample = ", ".join(
                    f"(queue_id={q}, project_id={p}, {col}={v}, count={c})"
                    for q, p, v, c in project_dups
                )
                offenders.append(f"{_new_index_name(fk, legacy=False)}: {sample}")

            cursor.execute(
                f'SELECT "queue_id", "{col}", COUNT(*) '
                f'FROM "{TABLE}" '
                f'WHERE NOT "deleted" AND "project_id" IS NULL '
                f'AND "{col}" IS NOT NULL '
                f'GROUP BY "queue_id", "{col}" '
                f"HAVING COUNT(*) > 1 "
                f"LIMIT {PREFLIGHT_SAMPLE_LIMIT}"
            )
            legacy_dups = cursor.fetchall()
            if legacy_dups:
                sample = ", ".join(
                    f"(queue_id={q}, {col}={v}, count={c})" for q, v, c in legacy_dups
                )
                offenders.append(f"{_new_index_name(fk, legacy=True)}: {sample}")

    if offenders:
        details = "; ".join(offenders)
        raise RuntimeError(
            "Cannot build project-scoped unique indexes on model_hub_queueitem: "
            "existing active duplicate rows would violate per-queue uniqueness. "
            "Resolve these duplicate rows manually (do not silently drop data) "
            f"before re-running migration 0152: {details}"
        )


def preflight_check_old_uniqueness(apps, schema_editor) -> None:
    """Abort rollback if cross-project IDs coexist under the same queue."""
    del apps
    offenders: list[str] = []
    with schema_editor.connection.cursor() as cursor:
        for fk in TELEMETRY_FKS:
            col = f"{fk}_id"
            cursor.execute(
                f'SELECT "queue_id", "{col}", COUNT(*) '
                f'FROM "{TABLE}" '
                f'WHERE NOT "deleted" AND "{col}" IS NOT NULL '
                f'GROUP BY "queue_id", "{col}" '
                f"HAVING COUNT(*) > 1 "
                f"LIMIT {PREFLIGHT_SAMPLE_LIMIT}"
            )
            dups = cursor.fetchall()
            if dups:
                sample = ", ".join(
                    f"(queue_id={q}, {col}={v}, count={c})" for q, v, c in dups
                )
                offenders.append(f"{_old_index_name(fk)}: {sample}")

    if offenders:
        details = "; ".join(offenders)
        raise RuntimeError(
            "Cannot restore legacy queue-wide unique indexes on model_hub_queueitem: "
            "active cross-project rows share the same (queue_id, source_id). "
            "Resolve these collisions manually before rolling back migration 0152: "
            f"{details}"
        )


class Migration(migrations.Migration):
    # CREATE/DROP INDEX CONCURRENTLY cannot run inside a transaction and avoid
    # write-blocking locks on high-volume model_hub_queueitem.
    atomic = False

    dependencies = [("model_hub", "0151_annotationexportjob")]

    operations = [
        migrations.AlterField(
            model_name="queueitem",
            name="project",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=models.DO_NOTHING,
                related_name="+",
                to="tracer.project",
            ),
        ),
        migrations.RunPython(
            preflight_check_new_uniqueness,
            reverse_code=migrations.RunPython.noop,
        ),
        *[
            migrations.SeparateDatabaseAndState(
                state_operations=[
                    migrations.AddConstraint(
                        model_name="queueitem",
                        constraint=_new_state_constraint(fk, legacy=legacy),
                    )
                ],
                database_operations=[
                    migrations.RunSQL(
                        sql=_create_new_index_sql(fk, legacy=legacy),
                        reverse_sql=_drop_index_sql(_new_index_name(fk, legacy=legacy)),
                    )
                ],
            )
            for fk in TELEMETRY_FKS
            for legacy in (False, True)
        ],
        *[
            migrations.SeparateDatabaseAndState(
                state_operations=[
                    migrations.RemoveConstraint(
                        model_name="queueitem",
                        name=_old_index_name(fk),
                    )
                ],
                database_operations=[
                    migrations.RunSQL(
                        sql=_drop_index_sql(_old_index_name(fk)),
                        reverse_sql=_create_old_index_sql(fk),
                    )
                ],
            )
            for fk in TELEMETRY_FKS
        ],
        migrations.RunPython(
            migrations.RunPython.noop,
            reverse_code=preflight_check_old_uniqueness,
        ),
    ]
