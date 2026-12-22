"""Preserve queue items and their annotations; do not guess a source project.

Any unresolved legacy items without a project belong to a distinct
unknown-project namespace: one active row per queue/kind/ID, not a wildcard
that blocks a subsequently verified project. Keep existing stamps (including
the soft ID on project erasure). No new CH reads or row rewrites. The old
index is strictly stronger, so existing data satisfies the new indexes.

Rollback after IDs have been reused across projects requires operators to
resolve those collisions first. Do not silently remove items or move their
annotations.
"""

from django.db import migrations, models

# The release gate requires an actual human review URL and reviewer before
# rollout; leave both unset until that review exists.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["constraint"],
    "tables": ["postgres:model_hub_queueitem"],
    "mitigation": (
        "Schedule a maintenance window: building the partial unique indexes blocks queue "
        "item writes until commit. Rehearse on production-sized data before rollout. "
        "The stricter old indexes remain until every replacement exists; failure rolls "
        "back atomically. Rollback after cross-project IDs coexist needs collision review."
    ),
    "reviewer": "",
    "review": "",
    "large_volume_rehearsal": True,
}

TELEMETRY_FKS = ("trace", "observation_span", "trace_session")


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0151_annotationexportjob")]

    operations = [
        migrations.AlterField(
            model_name="queueitem",
            name="project",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=models.DO_NOTHING,
                related_name="+",
                to="tracer.project",
            ),
        ),
        *[
            migrations.AddConstraint(
                model_name="queueitem",
                constraint=models.UniqueConstraint(
                    fields=["queue", fk] if legacy else ["queue", "project", fk],
                    condition=models.Q(
                        deleted=False,
                        project__isnull=legacy,
                        **{f"{fk}__isnull": False},
                    ),
                    name=f"unique_queue_{'legacy' if legacy else 'project'}_{fk}",
                ),
            )
            for fk in TELEMETRY_FKS
            for legacy in (False, True)
        ],
        *[
            migrations.RemoveConstraint(
                model_name="queueitem", name=f"unique_queue_{fk}"
            )
            for fk in TELEMETRY_FKS
        ],
    ]
