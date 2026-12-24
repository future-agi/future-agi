from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["constraint", "data_migration"],
    "tables": ["postgres:model_hub_score"],
    "mitigation": (
        "Non-atomic migration (atomic=False). Updates Score.score_source choices "
        "(metadata-only, no table rewrite) and replaces the two null-annotator "
        "partial unique indexes on model_hub_score "
        "(unique_score_trace_label_null_annotator and "
        "unique_score_span_label_null_annotator) to exclude end_user feedback rows "
        "(score_source <> 'end_user') using SeparateDatabaseAndState. Each index is "
        "built with CREATE UNIQUE INDEX CONCURRENTLY under a temporary name (taking "
        "SHARE UPDATE EXCLUSIVE so reads and writes continue), followed by "
        "DROP INDEX CONCURRENTLY of the old index and a metadata-only ALTER INDEX "
        "RENAME. Re-running after an interrupted build drops any INVALID temporary "
        "index before rebuilding and skips indexes already swapped to the new "
        "predicate. Reversing fails clearly if multiple live null-annotator or "
        "end_user rows share (trace, label) or (observation_span, label) before "
        "rebuilding the original indexes concurrently."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/14714#discussion_r5012996994",
    "large_volume_rehearsal": True,
}

_INDEX_SPECS = (
    {
        "name": "unique_score_trace_label_null_annotator",
        "tmp_fwd": "unique_score_trace_label_null_annotator_v2_tmp",
        "tmp_rev": "unique_score_trace_label_null_annotator_v1_tmp",
        "col": "trace_id",
        "old_where": (
            "(NOT deleted AND trace_id IS NOT NULL AND annotator_id IS NULL)"
        ),
        "new_where": (
            "(NOT deleted AND trace_id IS NOT NULL AND annotator_id IS NULL "
            "AND NOT (score_source = 'end_user'))"
        ),
    },
    {
        "name": "unique_score_span_label_null_annotator",
        "tmp_fwd": "unique_score_span_label_null_annotator_v2_tmp",
        "tmp_rev": "unique_score_span_label_null_annotator_v1_tmp",
        "col": "observation_span_id",
        "old_where": (
            "(NOT deleted AND observation_span_id IS NOT NULL AND annotator_id IS NULL)"
        ),
        "new_where": (
            "(NOT deleted AND observation_span_id IS NOT NULL "
            "AND annotator_id IS NULL AND NOT (score_source = 'end_user'))"
        ),
    },
)


def _index_info(cursor, index_name: str) -> tuple[bool, bool, str]:
    cursor.execute(
        """
        SELECT i.indisvalid, pg_get_indexdef(i.indexrelid)
        FROM pg_class c
        JOIN pg_index i ON i.indexrelid = c.oid
        WHERE c.relkind = 'i'
          AND c.relname = %s
          AND pg_table_is_visible(c.oid)
        """,
        [index_name],
    )
    row = cursor.fetchone()
    if row is None:
        return False, False, ""
    return True, bool(row[0]), row[1] or ""


def _swap_index_concurrently(
    schema_editor,
    *,
    name: str,
    tmp_name: str,
    col: str,
    target_where: str,
    expect_end_user: bool,
) -> None:
    with schema_editor.connection.cursor() as cursor:
        exists, is_valid, indexdef = _index_info(cursor, name)
        tmp_exists, tmp_valid, tmp_def = _index_info(cursor, tmp_name)

    already_target = (
        exists and is_valid and (("end_user" in indexdef) == expect_end_user)
    )
    if already_target:
        if tmp_exists:
            schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{tmp_name}"')
        return

    if tmp_exists and (not tmp_valid or (("end_user" in tmp_def) != expect_end_user)):
        schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{tmp_name}"')
        tmp_exists = False

    if not tmp_exists:
        schema_editor.execute(
            f'CREATE UNIQUE INDEX CONCURRENTLY "{tmp_name}" '
            f'ON "model_hub_score" ("{col}", "label_id") '
            f"WHERE {target_where}"
        )

    if exists:
        schema_editor.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')

    schema_editor.execute(f'ALTER INDEX "{tmp_name}" RENAME TO "{name}"')


def _rebuild_indexes_forwards(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    for spec in _INDEX_SPECS:
        _swap_index_concurrently(
            schema_editor,
            name=spec["name"],
            tmp_name=spec["tmp_fwd"],
            col=spec["col"],
            target_where=spec["new_where"],
            expect_end_user=True,
        )


def _rebuild_indexes_backwards(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    # Verify both scopes before dropping/renaming either index so a duplicate
    # end_user submission fails clearly without partially reversing the schema.
    for spec in _INDEX_SPECS:
        col = spec["col"]
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) FROM ("
                f'  SELECT "{col}", "label_id" '
                '  FROM "model_hub_score" '
                f'  WHERE NOT "deleted" AND "{col}" IS NOT NULL '
                '    AND "annotator_id" IS NULL '
                f'  GROUP BY "{col}", "label_id" '
                "  HAVING COUNT(*) > 1"
                ") AS duplicate_groups"
            )
            duplicate_groups = cursor.fetchone()[0]
        if duplicate_groups:
            raise RuntimeError(
                "Cannot reverse model_hub.0152_score_end_user_feedback: "
                f"{duplicate_groups} ({col}, label_id) group(s) on model_hub_score "
                "contain multiple live null-annotator/end_user rows, which would "
                f"violate {spec['name']}. Deduplicate or soft-delete those "
                "end_user rows before reversing this migration."
            )

    for spec in _INDEX_SPECS:
        _swap_index_concurrently(
            schema_editor,
            name=spec["name"],
            tmp_name=spec["tmp_rev"],
            col=spec["col"],
            target_where=spec["old_where"],
            expect_end_user=False,
        )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("model_hub", "0151_annotationexportjob"),
    ]

    operations = [
        migrations.AlterField(
            model_name="score",
            name="score_source",
            field=models.CharField(
                choices=[
                    ("human", "Human"),
                    ("api", "Api"),
                    ("auto", "Auto"),
                    ("imported", "Imported"),
                    ("end_user", "End User"),
                ],
                default="human",
                max_length=20,
            ),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    _rebuild_indexes_forwards,
                    _rebuild_indexes_backwards,
                ),
            ],
            state_operations=[
                migrations.RemoveConstraint(
                    model_name="score",
                    name="unique_score_trace_label_null_annotator",
                ),
                migrations.RemoveConstraint(
                    model_name="score",
                    name="unique_score_span_label_null_annotator",
                ),
                migrations.AddConstraint(
                    model_name="score",
                    constraint=models.UniqueConstraint(
                        fields=("trace", "label"),
                        condition=models.Q(
                            deleted=False,
                            trace__isnull=False,
                            annotator__isnull=True,
                        )
                        & ~models.Q(score_source="end_user"),
                        name="unique_score_trace_label_null_annotator",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="score",
                    constraint=models.UniqueConstraint(
                        fields=("observation_span", "label"),
                        condition=models.Q(
                            deleted=False,
                            observation_span__isnull=False,
                            annotator__isnull=True,
                        )
                        & ~models.Q(score_source="end_user"),
                        name="unique_score_span_label_null_annotator",
                    ),
                ),
            ],
        ),
    ]
