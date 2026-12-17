"""Concurrent partial indexes on model_hub_score for dataset/experiment lookups."""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

UPDATE_SCOPE = ("postgres:model_hub_score",)


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["index"],
    "tables": ["postgres:model_hub_score"],
    "mitigation": (
        "Non-atomic migration (atomic=False) adding two partial indexes on "
        "model_hub_score with AddIndexConcurrently: CREATE INDEX CONCURRENTLY "
        "takes SHARE UPDATE EXCLUSIVE, so reads and writes continue during the "
        "build. Build time scales with live score rows; a failed or interrupted "
        "build leaves an INVALID index that must be dropped before re-running. "
        "No data is changed and nothing is written to ClickHouse."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/11906#discussion_r4958335015",
    "large_volume_rehearsal": True,
}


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
