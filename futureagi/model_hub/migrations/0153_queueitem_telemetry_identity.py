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
- Following ``accounts/0026_authtoken_scope.py``, each replacement partial
  unique index checks ``pg_index.indisvalid`` first: a valid index is kept, an
  ``INVALID`` leftover from an interrupted concurrent build is dropped
  concurrently, and the index is built via ``CREATE UNIQUE INDEX CONCURRENTLY``
  (without ``IF NOT EXISTS``).
- Only after confirming all six replacement indexes exist with
  ``indisvalid = true`` are the three old indexes dropped via
  ``DROP INDEX CONCURRENTLY IF EXISTS``.
- Reverse migration runs a preflight collision check for ``(queue_id, <fk>_id)``
  first, restores the three old indexes using the same ``indisvalid`` check and
  verifies all three are valid before dropping the six new indexes concurrently.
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
        "and fails fast with offending keys without modifying data; each of "
        "the six partial unique indexes checks pg_index.indisvalid (dropping "
        "any INVALID leftover from an interrupted build) and builds via "
        "CREATE UNIQUE INDEX CONCURRENTLY without IF NOT EXISTS while the "
        "stricter old indexes stay active; all six are confirmed indisvalid "
        "before the three old indexes are dropped via DROP INDEX CONCURRENTLY "
        "IF EXISTS. Django state is synced via SeparateDatabaseAndState. "
        "Rehearse on production-sized data before rollout. Reverse runs a "
        "preflight collision check, restores and validates all three old "
        "indexes via the same indisvalid-safe concurrent build, and only then "
        "drops the six new indexes."
    ),
    "reviewer": "",
    "review": "",
    "large_volume_rehearsal": True,
}

TABLE = "model_hub_queueitem"
TELEMETRY_FKS = ("trace", "observation_span", "trace_session")
PREFLIGHT_SAMPLE_LIMIT = 10

NEW_INDEXES = (
    (
        "unique_queue_project_trace",
        '("queue_id", "project_id", "trace_id")',
        '(NOT "deleted" AND "project_id" IS NOT NULL AND "trace_id" IS NOT NULL)',
    ),
    (
        "unique_queue_legacy_trace",
        '("queue_id", "trace_id")',
        '(NOT "deleted" AND "project_id" IS NULL AND "trace_id" IS NOT NULL)',
    ),
    (
        "unique_queue_project_observation_span",
        '("queue_id", "project_id", "observation_span_id")',
        '(NOT "deleted" AND "project_id" IS NOT NULL '
        'AND "observation_span_id" IS NOT NULL)',
    ),
    (
        "unique_queue_legacy_observation_span",
        '("queue_id", "observation_span_id")',
        '(NOT "deleted" AND "project_id" IS NULL '
        'AND "observation_span_id" IS NOT NULL)',
    ),
    (
        "unique_queue_project_trace_session",
        '("queue_id", "project_id", "trace_session_id")',
        '(NOT "deleted" AND "project_id" IS NOT NULL '
        'AND "trace_session_id" IS NOT NULL)',
    ),
    (
        "unique_queue_legacy_trace_session",
        '("queue_id", "trace_session_id")',
        '(NOT "deleted" AND "project_id" IS NULL AND "trace_session_id" IS NOT NULL)',
    ),
)

OLD_INDEXES = (
    (
        "unique_queue_trace",
        '("queue_id", "trace_id")',
        '(NOT "deleted" AND "trace_id" IS NOT NULL)',
    ),
    (
        "unique_queue_observation_span",
        '("queue_id", "observation_span_id")',
        '(NOT "deleted" AND "observation_span_id" IS NOT NULL)',
    ),
    (
        "unique_queue_trace_session",
        '("queue_id", "trace_session_id")',
        '(NOT "deleted" AND "trace_session_id" IS NOT NULL)',
    ),
)


def _new_index_name(fk: str, *, legacy: bool) -> str:
    return f"unique_queue_{'legacy' if legacy else 'project'}_{fk}"


def _old_index_name(fk: str) -> str:
    return f"unique_queue_{fk}"


def _index_is_valid(schema_editor, name: str) -> bool | None:
    """Return True if valid, False if INVALID on this table, None if absent."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT indisvalid FROM pg_index
            WHERE indexrelid = to_regclass(%s)
              AND indrelid = '"model_hub_queueitem"'::regclass
            """,
            [name],
        )
        row = cursor.fetchone()
    if row is None:
        return None
    return bool(row[0])


def _ensure_unique_index_concurrently(
    schema_editor, name: str, columns: str, where_clause: str
) -> None:
    state = _index_is_valid(schema_editor, name)
    if state is True:
        return
    if state is False:
        # Interrupted concurrent builds leave INVALID indexes; IF NOT EXISTS
        # would silently skip them forever. Drop only our invalid leftover.
        schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')
    # No IF NOT EXISTS: a conflicting object not belonging to this table must
    # fail rather than be mistaken for a valid unique index.
    schema_editor.execute(
        f'CREATE UNIQUE INDEX CONCURRENTLY "{name}" '
        f'ON "{TABLE}" {columns} WHERE {where_clause}'
    )


def _require_all_valid(schema_editor, names: tuple[str, ...]) -> None:
    not_valid = [
        name for name in names if _index_is_valid(schema_editor, name) is not True
    ]
    if not_valid:
        raise RuntimeError(
            "Refusing to drop previous unique indexes on model_hub_queueitem "
            "because replacement unique index(es) are missing or INVALID: "
            + ", ".join(not_valid)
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


def swap_to_project_scoped_indexes(apps, schema_editor) -> None:
    """Build and validate all six new indexes concurrently before dropping old three."""
    if schema_editor.connection.vendor != "postgresql":
        return
    preflight_check_new_uniqueness(apps, schema_editor)
    for name, columns, where_clause in NEW_INDEXES:
        _ensure_unique_index_concurrently(schema_editor, name, columns, where_clause)
    _require_all_valid(schema_editor, tuple(name for name, _, _ in NEW_INDEXES))
    for name, _, _ in OLD_INDEXES:
        schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')


def swap_to_legacy_indexes(apps, schema_editor) -> None:
    """Rebuild and validate all three old indexes concurrently before dropping new six."""
    if schema_editor.connection.vendor != "postgresql":
        return
    preflight_check_old_uniqueness(apps, schema_editor)
    for name, columns, where_clause in OLD_INDEXES:
        _ensure_unique_index_concurrently(schema_editor, name, columns, where_clause)
    _require_all_valid(schema_editor, tuple(name for name, _, _ in OLD_INDEXES))
    for name, _, _ in NEW_INDEXES:
        schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')


class Migration(migrations.Migration):
    # CREATE/DROP INDEX CONCURRENTLY cannot run inside a transaction and avoid
    # write-blocking locks on high-volume model_hub_queueitem.
    atomic = False

    dependencies = [("model_hub", "0152_score_end_user_feedback")]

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
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    swap_to_project_scoped_indexes,
                    reverse_code=swap_to_legacy_indexes,
                    atomic=False,
                )
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="queueitem",
                    constraint=models.UniqueConstraint(
                        fields=["queue", "project", "trace"],
                        condition=models.Q(
                            deleted=False,
                            project__isnull=False,
                            trace__isnull=False,
                        ),
                        name="unique_queue_project_trace",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="queueitem",
                    constraint=models.UniqueConstraint(
                        fields=["queue", "trace"],
                        condition=models.Q(
                            deleted=False,
                            project__isnull=True,
                            trace__isnull=False,
                        ),
                        name="unique_queue_legacy_trace",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="queueitem",
                    constraint=models.UniqueConstraint(
                        fields=["queue", "project", "observation_span"],
                        condition=models.Q(
                            deleted=False,
                            project__isnull=False,
                            observation_span__isnull=False,
                        ),
                        name="unique_queue_project_observation_span",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="queueitem",
                    constraint=models.UniqueConstraint(
                        fields=["queue", "observation_span"],
                        condition=models.Q(
                            deleted=False,
                            project__isnull=True,
                            observation_span__isnull=False,
                        ),
                        name="unique_queue_legacy_observation_span",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="queueitem",
                    constraint=models.UniqueConstraint(
                        fields=["queue", "project", "trace_session"],
                        condition=models.Q(
                            deleted=False,
                            project__isnull=False,
                            trace_session__isnull=False,
                        ),
                        name="unique_queue_project_trace_session",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="queueitem",
                    constraint=models.UniqueConstraint(
                        fields=["queue", "trace_session"],
                        condition=models.Q(
                            deleted=False,
                            project__isnull=True,
                            trace_session__isnull=False,
                        ),
                        name="unique_queue_legacy_trace_session",
                    ),
                ),
                migrations.RemoveConstraint(
                    model_name="queueitem",
                    name="unique_queue_trace",
                ),
                migrations.RemoveConstraint(
                    model_name="queueitem",
                    name="unique_queue_observation_span",
                ),
                migrations.RemoveConstraint(
                    model_name="queueitem",
                    name="unique_queue_trace_session",
                ),
            ],
        ),
    ]
