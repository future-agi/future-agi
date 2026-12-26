from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["index"],
    "tables": ["postgres:tracer_eval_logger"],
    "mitigation": (
        "Uses AddIndexConcurrently with atomic=False in an isolated migration "
        "to build partial index eval_logger_task_updated_idx on "
        "(eval_task_id, updated_at) WHERE eval_task_id IS NOT NULL AND NOT "
        "deleted, online without blocking reads or writes on "
        "tracer_eval_logger."
    ),
    "reviewer": "KarthikAvinashFI",
    "review": "https://github.com/future-agi/future-agi/pull/12461#discussion_r4976617386",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("tracer", "0169_workspaceevalblocknotification"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="evallogger",
            index=models.Index(
                fields=["eval_task_id", "updated_at"],
                name="eval_logger_task_updated_idx",
                condition=models.Q(eval_task_id__isnull=False, deleted=False),
            ),
        ),
    ]
