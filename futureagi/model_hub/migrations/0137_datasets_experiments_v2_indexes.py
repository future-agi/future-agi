"""Concurrent partial indexes on model_hub_score for dataset/experiment lookups."""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["index"],
    "tables": ["postgres:model_hub_score"],
    "mitigation": (
        "Non-transactional (atomic = False) AddIndexConcurrently builds both partial "
        "indexes on model_hub_score without blocking concurrent reads or writes."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/9711#discussion_r1",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("model_hub", "0136_datasets_experiments_v2_triggers"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="score",
            index=models.Index(
                condition=models.Q(("deleted", False)),
                fields=["tracer_project_id", "created_at", "id"],
                name="score_proj_created_live_idx",
            ),
        ),
        AddIndexConcurrently(
            model_name="score",
            index=models.Index(
                condition=models.Q(("tracer_project_id__isnull", False)),
                fields=["tracer_project_id", "updated_at", "id"],
                name="score_proj_updated_idx",
            ),
        ),
    ]
