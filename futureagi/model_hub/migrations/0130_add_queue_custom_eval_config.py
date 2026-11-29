from django.db import migrations, models


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:model_hub_annotationqueue",
        "postgres:tracer_custom_eval_config",
    ],
    "mitigation": (
        "Adds a nullable UUID column without a default or backfill, so existing queue "
        "rows read NULL without a table rewrite. A guarded, NOT VALID foreign key is "
        "validated separately; the index is built concurrently, and an invalid "
        "leftover index is dropped concurrently before retry. The short DDL sets a "
        "5s lock_timeout and resets it in the same DO block. Production counts are "
        "US: 231 annotationqueue and 49,017 custom_eval_config rows; EU: 4 and 533. "
        "Reverse drops the index concurrently and removes the nullable column with "
        "the same lock timeout."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/1684#discussion_r4732773372",
    "large_volume_rehearsal": True,
}


def _queue_index(schema_editor):
    # Resolve the index in the queue table's schema, not a fallback schema.
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """SELECT format('%I.%I', ns.nspname, 'annotationqueue_eval_idx'),
                      idx.indisvalid
               FROM pg_class AS target
               JOIN pg_namespace AS ns ON ns.oid = target.relnamespace
               LEFT JOIN pg_class AS named_index
                 ON named_index.relnamespace = ns.oid
                AND named_index.relname = 'annotationqueue_eval_idx'
               LEFT JOIN pg_index AS idx ON idx.indexrelid = named_index.oid
                AND idx.indrelid = target.oid
               WHERE target.oid = 'model_hub_annotationqueue'::regclass"""
        )
        return cursor.fetchone()


def drop_invalid_index(apps, schema_editor):
    if schema_editor.collect_sql:
        schema_editor.collected_sql.append(
            "-- migrate checks pg_index and drops an invalid leftover concurrently before building."
        )
        return
    index, valid = _queue_index(schema_editor)
    # Concurrent DDL must run as a standalone statement, not inside a DO block.
    if valid is False:
        schema_editor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index}")


def drop_index(apps, schema_editor):
    if schema_editor.collect_sql:
        schema_editor.collected_sql.append(
            "-- migrate drops the queue's schema-qualified index concurrently if present."
        )
        return
    index, valid = _queue_index(schema_editor)
    if valid is not None:
        schema_editor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index}")


class Migration(migrations.Migration):
    # Commit the short DDL before validating or indexing the existing rows.
    atomic = False
    dependencies = [
        ("model_hub", "0129_skill_usage_sdk_language"),
        ("tracer", "0001_initial"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name="annotationqueue",
                    name="custom_eval_config",
                    field=models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=models.SET_NULL,
                        related_name="annotation_queues",
                        to="tracer.customevalconfig",
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    # SET, DDL and RESET share the DO statement's transaction.
                    # Failure rolls back SET too, without leaking into the session.
                    # No default means existing rows read NULL without a rewrite.
                    """DO $$
                    BEGIN
                        SET lock_timeout = '5s';
                        ALTER TABLE model_hub_annotationqueue
                            ADD COLUMN IF NOT EXISTS custom_eval_config_id uuid;
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'annotationqueue_eval_fk'
                              AND conrelid = 'model_hub_annotationqueue'::regclass
                        ) THEN
                            ALTER TABLE model_hub_annotationqueue
                                ADD CONSTRAINT annotationqueue_eval_fk
                                FOREIGN KEY (custom_eval_config_id)
                                REFERENCES tracer_custom_eval_config (id) ON DELETE SET NULL
                                DEFERRABLE INITIALLY DEFERRED NOT VALID;
                        END IF;
                        RESET lock_timeout;
                    END;
                    $$""",
                    """DO $$
                    BEGIN
                        SET lock_timeout = '5s';
                        ALTER TABLE model_hub_annotationqueue DROP COLUMN IF EXISTS custom_eval_config_id;
                        RESET lock_timeout;
                    END;
                    $$""",
                ),
                migrations.RunSQL(
                    "ALTER TABLE model_hub_annotationqueue VALIDATE CONSTRAINT annotationqueue_eval_fk",
                    migrations.RunSQL.noop,
                ),
                migrations.RunPython(drop_invalid_index, drop_index),
                migrations.RunSQL(
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS annotationqueue_eval_idx "
                    "ON model_hub_annotationqueue (custom_eval_config_id)",
                    migrations.RunSQL.noop,
                ),
            ],
        ),
    ]
