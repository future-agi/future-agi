"""
Move Langfuse observation rows stored before PII redaction was turned on to
their redacted ids.

A replay of a trace migrates its rows as it is upserted. This command does the
same for traces that are never sent again, so no live Postgres row keeps a raw
observation id as its key, its children's parent link or its connector link.
Each row keeps its data: its columns, tags, scores, notes, annotations, queue
items and child links move to the redacted id (``_migrate_legacy_observation_span``).
It does not touch ClickHouse.

It runs only in keyed mode (``ID_TOKEN_SECRET`` set), the mode in which the
ingest paths migrate rows, and only for projects whose traces are redacted.
Running it again changes nothing.

Usage:
    python manage.py backfill_redacted_langfuse_span_ids --dry-run
    python manage.py backfill_redacted_langfuse_span_ids --project-id <uuid>
    python manage.py backfill_redacted_langfuse_span_ids --batch-size 200
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from tracer.models.project import Project
from tracer.utils import pii_scrubber
from tracer.utils.langfuse_upsert import (
    _PII_ENGINES_UNAVAILABLE,
    backfill_legacy_observation_ids,
    langfuse_pii_redaction_enabled,
)


class Command(BaseCommand):
    help = (
        "Migrate Langfuse observation rows stored before PII redaction was "
        "turned on to their redacted ids, keeping all their data."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--project-id",
            action="append",
            dest="project_ids",
            default=[],
            help="Only this project (repeatable). Default: every project.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count the rows that would move; change nothing.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=500,
            help="Traces read per database round trip.",
        )

    def handle(self, *args, **options):
        if not settings.ID_TOKEN_SECRET:
            raise CommandError(
                "ID_TOKEN_SECRET is not set: without a key, redacted ids are "
                "not migrated, so there is nothing to backfill."
            )
        if not pii_scrubber._ensure_engines():
            raise CommandError(_PII_ENGINES_UNAVAILABLE)
        dry_run = options["dry_run"]
        projects = Project.no_workspace_objects.using("default").order_by("id")
        if options["project_ids"]:
            projects = projects.filter(id__in=options["project_ids"])
        totals: dict[str, int] = {"projects": 0}
        for project in projects.iterator():
            if not langfuse_pii_redaction_enabled(project):
                continue
            totals["projects"] += 1
            counts = backfill_legacy_observation_ids(
                project, dry_run=dry_run, batch_size=options["batch_size"]
            )
            for key, value in counts.items():
                totals[key] = totals.get(key, 0) + value
            if counts["spans_to_migrate"] or counts["traces_skipped_ambiguous"]:
                self.stdout.write(
                    f"project {project.pk}: "
                    + ", ".join(f"{k}={v}" for k, v in counts.items())
                )
        prefix = "[dry-run] " if dry_run else ""
        self.stdout.write(
            self.style.SUCCESS(
                prefix + ", ".join(f"{k}={v}" for k, v in totals.items())
            )
        )
