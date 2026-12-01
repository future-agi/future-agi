"""Index each environment started from a prebuilt one as release-backed versions.

Adds the ``release`` hash kind, archive layout and origin, then lands one environment and
one suite version for each live composition's current releases, so it can be locked. The
job's default pointers stay null. Copies made after this runs land their own at creation;
``harness_versions_backfill --releases`` re-runs the same step for any that missed it.
"""

import structlog
from django.db import migrations, models

logger = structlog.get_logger(__name__)

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:simulate_hosted_harness_job",
        "postgres:simulate_hosted_harness_scenario",
        "postgres:simulate_harness_suite_release",
        "postgres:simulate_harness_environment_version",
        "postgres:simulate_harness_suite_version",
        "postgres:simulate_harness_suite_member",
    ],
    "mitigation": (
        "Non-atomic RunPython. Reads live composition head ids in keyset pages of 200"
        " (filtered on payload metadata having release_composition). Each job is landed"
        " in its own short transaction holding only that job's row lock"
        " (SELECT ... FOR UPDATE): at most 2 version rows and one member row per"
        " scenario (about 100 for the largest prebuilt suite). No table-wide lock, no"
        " UPDATE of existing rows. Idempotent: a version is found by (job, hash,"
        " hash_kind) before it is created, and members are written only with a new"
        " suite version, so a rerun or the backfill command lands only what is"
        " missing. A job that fails is logged and skipped; it never fails the deploy."
        " Reverse is a noop: the rows are additive. Old pods (and a rollback) read"
        " them by job in three views: a copy's History, a scenario's revisions and the"
        " chat's removed scenarios. None of them changes a run, a lock or a publish."
        " Copy count was not measured before review."
    ),
    "reviewer": "KarthikAvinashFI",
    "review": "PENDING",
    "large_volume_rehearsal": True,
}


def index_releases(apps, schema_editor):
    from collections import Counter

    from simulate.services.harness_versioning.release_versions import (
        ReleaseModels,
        backfill_release_versions,
    )

    outcomes = Counter(
        result.outcome
        for result in backfill_release_versions(models=ReleaseModels.from_apps(apps))
    )
    if outcomes["error"]:
        # The deploy goes on; these copies stay unlockable until the command is re-run.
        logger.error(
            "harness_release_versions_index_failed",
            outcomes=dict(outcomes),
            rerun="harness_versions_backfill --releases",
        )
    else:
        logger.info("harness_release_versions_indexed", outcomes=dict(outcomes))


VERSION_ORIGINS = [
    ("authoring", "Authoring"),
    ("nudge", "Nudge"),
    ("manual", "Manual"),
    ("chat", "Chat"),
    ("backfill", "Backfill"),
    ("extend", "Extend"),
    ("fix", "Fix"),
    ("release", "Release"),
]
HASH_KINDS = [
    ("tree_v1", "Tree v1"),
    ("legacy_combined", "Legacy combined"),
    ("legacy_key", "Legacy key"),
    ("release", "Release"),
]
ARCHIVE_LAYOUTS = [("split", "Split"), ("combined", "Combined"), ("release", "Release")]


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("simulate", "0132_merge_readiness_fix_and_locked_version_index"),
    ]

    operations = [
        migrations.AlterField(
            model_name="harnessenvironmentversion",
            name="origin",
            field=models.CharField(choices=VERSION_ORIGINS, max_length=24),
        ),
        migrations.AlterField(
            model_name="harnessenvironmentversion",
            name="hash_kind",
            field=models.CharField(
                choices=HASH_KINDS, default="tree_v1", max_length=24
            ),
        ),
        migrations.AlterField(
            model_name="harnessenvironmentversion",
            name="archive_layout",
            field=models.CharField(
                choices=ARCHIVE_LAYOUTS, default="split", max_length=16
            ),
        ),
        migrations.AlterField(
            model_name="harnesssuiteversion",
            name="origin",
            field=models.CharField(choices=VERSION_ORIGINS, max_length=24),
        ),
        migrations.AlterField(
            model_name="harnesssuiteversion",
            name="hash_kind",
            field=models.CharField(
                choices=HASH_KINDS, default="tree_v1", max_length=24
            ),
        ),
        migrations.AlterField(
            model_name="harnesssuiteversion",
            name="archive_layout",
            field=models.CharField(
                choices=ARCHIVE_LAYOUTS, default="split", max_length=16
            ),
        ),
        migrations.RunPython(index_releases, migrations.RunPython.noop),
    ]
