"""Concurrent partial indexes on model_hub_score for dataset/experiment lookups."""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

UPDATE_SCOPE = ("postgres:model_hub_score",)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("model_hub", "0135_datasets_experiments_v2_schema"),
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
