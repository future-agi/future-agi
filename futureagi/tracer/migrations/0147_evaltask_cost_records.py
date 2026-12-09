import uuid
from datetime import timedelta

import django.utils.timezone
from django.db import migrations, models


def mark_unrecoverable_spend(apps, schema_editor):
    """Old result rows cannot prove this week's total after overwritten runs.

    Do not invent charges from their latest metadata. Mark existing activity
    in the rollout week unknown; subsequent UTC weeks use only cost records.
    This also covers old composite parents that never stored child costs.
    """
    now = django.utils.timezone.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=now.weekday()
    )
    entries = apps.get_model("tracer", "EvalLogger")._base_manager.using(
        schema_editor.connection.alias
    )
    costs = apps.get_model("tracer", "EvalTaskCost").objects.using(
        schema_editor.connection.alias
    )
    rows = (
        entries.filter(updated_at__gte=start)
        .filter(
            models.Q(status__in=["completed", "errored", "running"])
            | models.Q(output_metadata__has_key="cost")
            | models.Q(output_metadata__has_key="children")
        )
        .exclude(eval_task_id__isnull=True)
        .exclude(eval_task_id="")
        .order_by("eval_task_id", "id")
        .distinct("eval_task_id")
        .values_list("eval_task_id", "id")
    )
    for task_id, entry_id in rows.iterator(chunk_size=1000):
        try:
            task_uuid = uuid.UUID(str(task_id))
        except ValueError:
            # Legacy eval_task_id also held non-task labels.
            continue
        costs.get_or_create(
            billable_run_id=uuid.uuid5(
                uuid.NAMESPACE_URL, f"eval-task-cost-cutover:{task_id}"
            ),
            defaults={
                "task_id": task_uuid,
                "entry_id": entry_id,
                "cost": None,
                "incurred_at": now,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("tracer", "0146_evaltask_execution_gates")]
    operations = [
        migrations.CreateModel(
            name="EvalTaskCost",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("task_id", models.UUIDField()),
                ("entry_id", models.UUIDField()),
                ("billable_run_id", models.UUIDField(unique=True)),
                ("cost", models.DecimalField(max_digits=24, decimal_places=12, null=True)),
                ("incurred_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "tracer_eval_task_cost",
                "indexes": [
                    models.Index(
                        fields=["task_id", "incurred_at"], name="eval_task_cost_week_idx"
                    )
                ],
            },
        ),
        migrations.RunPython(mark_unrecoverable_spend, migrations.RunPython.noop),
    ]
