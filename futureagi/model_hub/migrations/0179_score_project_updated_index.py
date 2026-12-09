"""Index a project's scores by update time for the public scores listing.

With ``window_on=updated_at`` the listing reads one project's scores, deleted
ones included, in a ``[from, to)`` window on ``updated_at``, ordered by
``(updated_at, id)``. Deleted rows are read too, so the index keeps them; a
score with no project is never listed, so the index leaves it out. It is built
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
        "(tracer_project_id, updated_at, id) WHERE tracer_project_id IS NOT "
        "NULL, so deleted rows are covered and rows with no project are not, "
        "built CONCURRENTLY so reads and writes continue while it builds. No "
        "row is updated or rewritten. A failed build "
        "leaves an INVALID index that must be dropped concurrently before "
        "rerunning; reverse drops the index concurrently."
    ),
    "reviewer": "<actual-github-login>",
    "review": "<actual-PR-review-discussion-permalink>",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("model_hub", "0178_score_project_created_index")]
    operations = [
        AddIndexConcurrently(
            model_name="score",
            index=models.Index(
                fields=["tracer_project_id", "updated_at", "id"],
                name="score_proj_updated_idx",
                condition=models.Q(tracer_project_id__isnull=False),
            ),
        ),
    ]
