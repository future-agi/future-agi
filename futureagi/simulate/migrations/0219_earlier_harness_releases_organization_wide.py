"""Keep environments built before releases had a workspace usable in every workspace.

0199 put each earlier design and customization release in the workspace of the job
that built it. This makes those releases organization-wide again, as they were when
they were built. A release stored after 0199 keeps its workspace.
"""

from django.db import migrations
from django.db.migrations.recorder import MigrationRecorder

# The review is open: name the real reviewer and the review comment before merge.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:simulate_harness_environment_release",
        "postgres:simulate_harness_suite_release",
    ],
    "mitigation": (
        "One UPDATE per table sets workspace_id to NULL on rows created before 0199 was "
        "applied, the only rows 0199 can have filled. NULL means organization-wide, the "
        "scope these rows had before 0198. No other column changes, a rerun finds "
        "nothing left to change, and the reverse is a noop. Neither table is a "
        "registered high-volume table: one row per sealed environment or suite."
    ),
    "large_volume_rehearsal": True,
    "reviewer": "PENDING",
    "review": "PENDING",
}

_BACKFILL = "0199_backfill_harness_release_workspace"


def _make_earlier_releases_organization_wide(apps, schema_editor):
    connection = schema_editor.connection
    backfilled_at = (
        MigrationRecorder(connection)
        .migration_qs.filter(app="simulate", name=_BACKFILL)
        .values_list("applied", flat=True)
        .first()
    )
    if backfilled_at is None:
        return
    for name in ("HarnessEnvironmentRelease", "HarnessSuiteRelease"):
        apps.get_model("simulate", name)._base_manager.using(connection.alias).filter(
            workspace__isnull=False, created_at__lt=backfilled_at
        ).update(workspace=None)


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0218_agentversion_activated_at"),
    ]

    operations = [
        migrations.RunPython(
            _make_earlier_releases_organization_wide, migrations.RunPython.noop
        ),
    ]
