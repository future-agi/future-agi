from django.db import migrations, models


class BoundedLockSQL(migrations.RunSQL):
    def _run_with_lock_budget(self, schema_editor, run):
        schema_editor.execute("SET lock_timeout = '5s'")
        try:
            run()
        finally:
            # This migration is non-atomic; the connection is reused even on failure.
            schema_editor.execute("RESET lock_timeout")

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        run = super().database_forwards
        self._run_with_lock_budget(
            schema_editor, lambda: run(app_label, schema_editor, from_state, to_state)
        )

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        run = super().database_backwards
        self._run_with_lock_budget(
            schema_editor, lambda: run(app_label, schema_editor, from_state, to_state)
        )


class RetryableIndexSQL(migrations.RunSQL):
    def _index(self, schema_editor):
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

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.collect_sql:
            schema_editor.collected_sql.append(
                "-- migrate checks pg_index and drops an invalid leftover concurrently before building."
            )
        else:
            index, valid = self._index(schema_editor)
            # DROP INDEX CONCURRENTLY must run separately, outside a DO/transaction.
            if valid is False:
                schema_editor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index}")
        super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.collect_sql:
            super().database_backwards(app_label, schema_editor, from_state, to_state)
        else:
            index, _ = self._index(schema_editor)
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
                BoundedLockSQL(
                    # No default: pre-existing rows read NULL with no heap rewrite.
                    # Database SET NULL also works when rolling back just the code:
                    # the old ORM does not know this reverse relation exists.
                    """DO $$
                    BEGIN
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
                    END;
                    $$""",
                    "ALTER TABLE model_hub_annotationqueue DROP COLUMN IF EXISTS custom_eval_config_id",
                ),
                migrations.RunSQL(
                    "ALTER TABLE model_hub_annotationqueue VALIDATE CONSTRAINT annotationqueue_eval_fk",
                    migrations.RunSQL.noop,
                ),
                RetryableIndexSQL(
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS annotationqueue_eval_idx "
                    "ON model_hub_annotationqueue (custom_eval_config_id)",
                    "DROP INDEX CONCURRENTLY IF EXISTS annotationqueue_eval_idx",
                ),
            ],
        ),
    ]
