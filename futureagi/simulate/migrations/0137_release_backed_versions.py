"""Index each environment started from a prebuilt one as release-backed versions.

Adds the ``release`` hash kind, archive layout and origin, then lands one environment and
one suite version for each live composition's current releases, so it can be locked. The
job's default pointers stay null. Copies made after this runs land their own at creation;
``harness_versions_backfill --releases`` re-runs the same step for any that missed it.

The fill is frozen here, on historical models only: a later change to the live
``release_versions.land_release_pair`` never changes what this migration does.
"""

from collections import Counter

import structlog
from django.db import migrations, models, transaction
from django.db.models import Max, Q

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
        "Non-atomic RunPython on historical models only (the fill is frozen in the"
        " migration; it calls no service code). Reads live composition head ids in"
        " keyset pages of 200 (filtered on payload metadata having"
        " release_composition). Each job is landed in its own short transaction"
        " holding only that job's row lock (SELECT ... FOR UPDATE): at most 2 version"
        " rows and one member row per scenario (about 100 for the largest prebuilt"
        " suite). No table-wide lock, no UPDATE of existing rows. Idempotent: a"
        " version is found by (job, hash, hash_kind) before it is created, and members"
        " are written only with a new suite version, so a rerun or the backfill"
        " command lands only what is missing. A job that fails is logged with its"
        " stack and skipped; it never fails the deploy. Reverse is a noop: the rows"
        " are additive. Old pods (and a rollback) read them by job in three views: a"
        " copy's History, a scenario's revisions and the chat's removed scenarios."
        " None of them changes a run, a lock or a publish. Copy count was not"
        " measured before review."
    ),
    "reviewer": "KarthikAvinashFI",
    "review": "https://github.com/future-agi/future-agi/pull/5143#discussion_r4757561830",
    "large_volume_rehearsal": True,
}

# Frozen copies of the live values, as of this migration.
RELEASE = "release"
ACTIVE = "active"
COMPLETED = "completed"
PAGE = 200
ROW_MEMBER_FIELDS = (
    "name",
    "instruction",
    "use_case",
    "branch",
    "tests",
    "folder",
    "persona",
    "coverage",
    "sub_goals",
    "keywords",
    "background_noise",
    "max_turns",
    "actors",
    "faults",
)
NO_ARCHIVE = {
    "origin": RELEASE,
    "archive_layout": RELEASE,
    "archive_object_key": "",
    "archive_sha256": "",
    "archive_size": 0,
    "documents": {},
}


class Unnumbered(Exception):
    """Scenario rows with no number; a member needs one, so the copy is skipped."""


def _land(model, job, digest, values):
    """The active release-backed version with this digest, or a new one numbered next."""
    existing = (
        model._base_manager.filter(
            deleted=False,
            job=job,
            hash=digest,
            hash_kind=RELEASE,
            status=ACTIVE,
        )
        .order_by("-version_number")
        .first()
    )
    if existing is not None:
        return existing, False
    top = model._base_manager.filter(job=job).aggregate(top=Max("version_number"))
    created = model._base_manager.create(
        job=job,
        organization_id=job.organization_id,
        workspace_id=job.workspace_id,
        status=ACTIVE,
        version_number=int(top["top"] or 0) + 1,
        hash=digest,
        hash_kind=RELEASE,
        **values,
    )
    return created, True


def _land_pair(apps, job):
    """Land the job's current environment and suite releases; True if either is new."""
    composition = ((job.payload or {}).get("metadata") or {}).get("release_composition")
    if not isinstance(composition, dict):
        raise ValueError("not a composition")
    environment_digest = str(composition["environment"][-1]["digest"])
    suite_digest = str(composition["suite"]["digest"])
    manifest = (
        apps.get_model("simulate", "HarnessSuiteRelease")
        ._base_manager.filter(digest=suite_digest)
        .filter(
            Q(organization_id__isnull=True) | Q(organization_id=job.organization_id)
        )
        .values_list("manifest", flat=True)
        .first()
    )
    if manifest is None:
        raise ValueError(f"no suite release {suite_digest}")
    keys = [str(entry["key"]) for entry in (manifest or {}).get("scenarios") or []]
    rows = {
        row.scenario_key: row
        for row in apps.get_model(
            "simulate", "HostedHarnessScenario"
        )._base_manager.filter(job_id=job.id, deleted=False, scenario_key__in=keys)
    }
    missing = [key for key in keys if key not in rows]
    if missing:
        raise ValueError(f"no scenario rows for {', '.join(missing)}")
    unnumbered = [key for key in keys if rows[key].number is None]
    if unnumbered:
        raise Unnumbered(f"scenario rows with no number: {', '.join(unnumbered)}")
    environment, environment_created = _land(
        apps.get_model("simulate", "HarnessEnvironmentVersion"),
        job,
        environment_digest,
        NO_ARCHIVE,
    )
    suite, created = _land(
        apps.get_model("simulate", "HarnessSuiteVersion"),
        job,
        suite_digest,
        {
            **NO_ARCHIVE,
            "parent_id": None,
            "authored_against_id": environment.id,
            "scenario_count": len(keys),
            "lifecycle_legacy": False,
        },
    )
    if created:
        member = apps.get_model("simulate", "HarnessSuiteMember")
        member._base_manager.bulk_create(
            [
                member(
                    suite_version_id=suite.id,
                    scenario_id=rows[key].id,
                    scenario_key=key,
                    number=rows[key].number,
                    content={
                        field: getattr(rows[key], field)
                        for field in ROW_MEMBER_FIELDS
                        if getattr(rows[key], field) not in (None, "", [], {})
                    },
                )
                for key in keys
            ]
        )
    return environment_created or created


def _heads(apps):
    """Live, completed compositions' ids, a page at a time in id order."""
    heads = apps.get_model("simulate", "HostedHarnessJob")._base_manager.filter(
        deleted=False,
        state=COMPLETED,
        environment__isnull=True,
        payload__metadata__has_key="release_composition",
    )
    after = None
    while True:
        page = heads.order_by("id")
        if after is not None:
            page = page.filter(id__gt=after)
        ids = list(page.values_list("id", flat=True)[:PAGE])
        yield from ids
        if len(ids) < PAGE:
            return
        after = ids[-1]


def _index_one(apps, job_id):
    """Land one composition's pair in its own transaction, under its row lock."""
    try:
        with transaction.atomic():
            job = (
                apps.get_model("simulate", "HostedHarnessJob")
                ._base_manager.select_for_update()
                .filter(id=job_id, deleted=False)
                .first()
            )
            if job is None:
                return "present"
            return "landed" if _land_pair(apps, job) else "present"
    except Unnumbered as exc:
        logger.warning(
            "harness_release_versions_index_unnumbered",
            job_id=str(job_id),
            note=str(exc),
        )
        return "unnumbered"
    except Exception:  # noqa: BLE001 - one environment never stops the rest
        logger.exception(
            "harness_release_versions_index_job_failed", job_id=str(job_id)
        )
        return "error"


def index_releases(apps, schema_editor):
    outcomes = Counter(_index_one(apps, job_id) for job_id in _heads(apps))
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
        ("simulate", "0136_merge_call_snapshot_costs_and_source_review"),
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
