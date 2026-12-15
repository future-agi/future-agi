"""Backfill workspace ownership on existing design and customization releases."""

from django.db import migrations, models

# `reviewer` and `review` are left out until a reviewer has reviewed this file: they must
# name that person's GitHub login and their review-comment URL on it
# (deploy/update/UPDATE_SAFETY.md). The update-safety gate refuses the migration until then.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:simulate_hosted_harness_job",
        "postgres:simulate_harness_environment_release",
        "postgres:simulate_harness_suite_release",
    ],
    "mitigation": (
        "Runs after 0186, which only adds the two nullable workspace_id columns, so no "
        "DDL lock (including the FK's SHARE ROW EXCLUSIVE on accounts_workspace) is held "
        "during the scan. atomic=False: no transaction spans the migration. "
        "simulate_hosted_harness_job is only read: jobs with a workspace and a design or "
        "customization result, four values each (organization_id, workspace_id and the "
        "two result JSON paths, never the full payload), streamed 500 rows at a time. "
        "Each release row is then written by its own single-row UPDATE, guarded by "
        "organization_id and workspace_id IS NULL, so a rerun after an interruption only "
        "fills what is still empty and never overwrites. A release built from jobs in "
        "more than one workspace, or with no surviving job, stays NULL (organization-wide, "
        "today's behaviour). The reverse is a noop. None of the three tables is a "
        "registered high-volume table; the work is one pass over design and customize "
        "jobs plus one UPDATE per designed release."
    ),
    "large_volume_rehearsal": True,
}


def _backfill(apps, schema_editor):
    """Put each design's and customization's releases in the workspace of the job that built
    them. A release built from jobs in more than one workspace stays organization-wide."""
    Job = apps.get_model("simulate", "HostedHarnessJob")
    Environment = apps.get_model("simulate", "HarnessEnvironmentRelease")
    Suite = apps.get_model("simulate", "HarnessSuiteRelease")
    owners = {Environment: {}, Suite: {}}
    jobs = (
        Job._base_manager.filter(workspace__isnull=False)
        .filter(
            models.Q(payload__metadata__design_result__isnull=False)
            | models.Q(payload__metadata__customization_result__isnull=False)
        )
        .values_list(
            "organization_id",
            "workspace_id",
            "payload__metadata__design_result",
            "payload__metadata__customization_result",
        )
        .iterator(chunk_size=500)
    )
    for organization_id, workspace_id, design_result, customization_result in jobs:
        design = design_result if isinstance(design_result, dict) else {}
        copy = customization_result if isinstance(customization_result, dict) else {}
        found = {
            Environment: [
                (design.get("environment") or {}).get("id"),
                copy.get("environment_release_id"),
            ],
            Suite: [
                (design.get("suite") or {}).get("id"),
                copy.get("suite_release_id"),
            ],
        }
        for model, ids in found.items():
            for release_id in filter(None, ids):
                key = (str(release_id), organization_id)
                seen = owners[model].get(key, workspace_id)
                owners[model][key] = workspace_id if seen == workspace_id else None
    for model, by_release in owners.items():
        for (release_id, organization_id), workspace_id in by_release.items():
            if workspace_id is None:
                continue
            model._base_manager.filter(
                id=release_id,
                organization_id=organization_id,
                workspace__isnull=True,
            ).update(workspace_id=workspace_id)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("simulate", "0186_harness_release_workspace"),
    ]

    operations = [
        migrations.RunPython(_backfill, migrations.RunPython.noop),
    ]
