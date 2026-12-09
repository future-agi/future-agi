import django.contrib.postgres.operations
import django.db.models.expressions
from django.db import migrations, models


class Migration(migrations.Migration):
    """A pending eval-task entry may wait until a time before it is claimed.

    Additive: nullable columns (no rewrite, no default) and a partial index
    over pending rows in the claim's order, built concurrently so the table is
    not locked.
    """

    atomic = False

    dependencies = [("tracer", "0147_evaltask_cost_records")]

    operations = [
        migrations.AddField(
            model_name="evallogger",
            name="next_attempt_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="evallogger",
            name="upstream_wait",
            field=models.JSONField(blank=True, null=True),
        ),
        django.contrib.postgres.operations.AddIndexConcurrently(
            model_name="evallogger",
            index=models.Index(
                django.db.models.expressions.F("eval_task_id"),
                django.db.models.expressions.OrderBy(
                    django.db.models.expressions.F("next_attempt_at"),
                    nulls_first=True,
                ),
                django.db.models.expressions.F("created_at"),
                django.db.models.expressions.F("id"),
                name="eval_log_pending_due_idx",
                condition=models.Q(status="pending"),
            ),
        ),
    ]
