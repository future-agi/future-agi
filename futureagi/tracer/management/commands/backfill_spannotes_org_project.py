"""Batched backfill of ``organization`` and ``project`` on legacy ``SpanNotes``.

Resolves each unstamped ``SpanNotes`` row (where ``organization`` or
``project`` is ``NULL``) against its relational ``ObservationSpan`` primary key
in bounded primary-key batches. Rows whose ``span_id`` has no matching
``ObservationSpan`` or conflicts with an already-stamped column are skipped
without modification.

Usage:
    python manage.py backfill_spannotes_org_project
    python manage.py backfill_spannotes_org_project --apply --batch-size 1000
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from tracer.models.observation_span import ObservationSpan
from tracer.models.span_notes import SpanNotes


def backfill_spannotes_org_project(
    *, batch_size: int = 1000, apply_changes: bool = False
) -> dict[str, int]:
    """Backfill ``organization_id`` and ``project_id`` on legacy ``SpanNotes``."""
    if batch_size <= 0:
        raise ValueError("batch_size must be a positive integer")

    stats = {
        "scanned": 0,
        "updated": 0,
        "skipped_unmapped": 0,
        "skipped_conflict": 0,
    }
    base_qs = SpanNotes._base_manager.filter(
        Q(organization_id__isnull=True) | Q(project_id__isnull=True)
    ).order_by("id")

    last_id = None
    while True:
        qs = base_qs if last_id is None else base_qs.filter(id__gt=last_id)
        batch = list(qs[:batch_size])
        if not batch:
            break

        last_id = batch[-1].id
        stats["scanned"] += len(batch)

        span_ids = {note.span_id for note in batch}
        span_map = {
            span_id: (project_id, org_id)
            for span_id, project_id, org_id in ObservationSpan._base_manager.filter(
                id__in=span_ids,
                project_id__isnull=False,
                project__organization_id__isnull=False,
            ).values_list("id", "project_id", "project__organization_id")
        }

        to_update: list[SpanNotes] = []
        for note in batch:
            resolved = span_map.get(note.span_id)
            if resolved is None:
                stats["skipped_unmapped"] += 1
                continue
            span_project_id, span_org_id = resolved
            if (
                note.organization_id is not None
                and note.organization_id != span_org_id
            ) or (
                note.project_id is not None and note.project_id != span_project_id
            ):
                stats["skipped_conflict"] += 1
                continue
            if note.organization_id is None:
                note.organization_id = span_org_id
            if note.project_id is None:
                note.project_id = span_project_id
            to_update.append(note)

        if to_update:
            if apply_changes:
                with transaction.atomic():
                    SpanNotes._base_manager.bulk_update(
                        to_update,
                        ["organization", "project"],
                    )
            stats["updated"] += len(to_update)

    return stats


class Command(BaseCommand):
    help = (
        "Backfill organization and project columns on unstamped SpanNotes rows "
        "in batches (dry-run by default; pass --apply to write)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Persist backfilled organization and project values.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=1000,
            help="Rows per primary-key batch (default: 1000).",
        )

    def handle(self, *args, **options):
        apply_changes = bool(options["apply"])
        batch_size = int(options["batch_size"])
        if batch_size <= 0:
            raise CommandError("--batch-size must be a positive integer.")

        stats = backfill_spannotes_org_project(
            batch_size=batch_size,
            apply_changes=apply_changes,
        )
        mode = "apply" if apply_changes else "dry_run"
        self.stdout.write(
            self.style.SUCCESS(
                f"mode={mode} scanned={stats['scanned']} "
                f"updated={stats['updated']} "
                f"skipped_unmapped={stats['skipped_unmapped']} "
                f"skipped_conflict={stats['skipped_conflict']}"
            )
        )
