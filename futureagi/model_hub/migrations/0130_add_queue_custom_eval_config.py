from django.db import migrations, models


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
                    # No default: pre-existing rows read NULL with no heap rewrite.
                    # Database SET NULL also works when rolling back just the code:
                    # the old ORM does not know this reverse relation exists.
                    """ALTER TABLE model_hub_annotationqueue
                       ADD COLUMN custom_eval_config_id uuid,
                       ADD CONSTRAINT annotationqueue_eval_fk
                       FOREIGN KEY (custom_eval_config_id)
                       REFERENCES tracer_custom_eval_config (id) ON DELETE SET NULL
                       DEFERRABLE INITIALLY DEFERRED NOT VALID""",
                    "ALTER TABLE model_hub_annotationqueue DROP COLUMN custom_eval_config_id",
                ),
                migrations.RunSQL(
                    "ALTER TABLE model_hub_annotationqueue VALIDATE CONSTRAINT annotationqueue_eval_fk",
                    migrations.RunSQL.noop,
                ),
                migrations.RunSQL(
                    "CREATE INDEX CONCURRENTLY annotationqueue_eval_idx "
                    "ON model_hub_annotationqueue (custom_eval_config_id)",
                    "DROP INDEX CONCURRENTLY annotationqueue_eval_idx",
                ),
            ],
        ),
    ]
