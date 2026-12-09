"""Index a project's live scores by creation time for the public scores listing.

The listing reads one project's live scores in a ``[from, to)`` window on
``created_at``, ordered by ``(created_at, id)``. The partial index is built
CONCURRENTLY, so score writes are not blocked while it builds.
"""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

# The release gate requires an actual human review URL and reviewer before
# rollout; leave both as placeholders until that review exists.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["index"],
    "tables": ["postgres:model_hub_score"],
    "mitigation": (
        "Non-atomic migration: one partial index on model_hub_score "
        "(tracer_project_id, created_at, id) WHERE deleted = false, built "
        "CONCURRENTLY so reads and writes continue while it builds. No row is "
        "updated or rewritten. A failed build leaves an INVALID index that must "
        "be dropped concurrently before rerunning; reverse drops the index "
        "concurrently."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("model_hub", "0177_dataset_import_job_new_target")]
    operations = [
        AddIndexConcurrently(
            model_name="score",
            index=models.Index(
                fields=["tracer_project_id", "created_at", "id"],
                name="score_proj_created_live_idx",
                condition=models.Q(deleted=False),
            ),
        ),
    ]
