"""Give every cell that shares another import image slot's object its own copy.

    manage.py adopt_shared_image_slot_objects [--organization ID]
        [--batch-size N] [--max-batches N] [--after ORG_ID,CLAIM_ID] [--dry-run]

Cells copied before copies got their own objects (duplicate rows, duplicate
dataset, merge, clone and other copies of a cell's value) reference the source
slot's object. The sweeper and the post_delete purge keep any object a cell
still references, so nothing is lost while such references remain; this
command moves each such cell onto its own copy so the source slot can be
reclaimed with its dataset, row or column.

Claims with a committed object are walked by (tenant, id) in batches of
``--batch-size`` (default 100, at most 500). For each one, the cells of the
same tenant other than the slot's own whose value contains the object's key
are adopted one at a time, each in its own transaction: the cell is locked
(a busy cell is left for the next run), rechecked, the object copied
server-side within the upload bucket into a new slot of the cell, a claim
recorded for it and the value rewritten. Source objects, claims and cells
are never deleted or changed. A rerun finds nothing left to adopt.
A run stopped by ``--max-batches`` prints ``next: ORG_ID,CLAIM_ID``; pass it
as ``--after`` to continue from there (``next: none`` means the walk is
complete). Claims whose tenant is unknown are never adopted; they and the
cells referencing them are counted apart and stay protected by the delete
guard. ``--dry-run`` only counts. Exits non-zero if any cell failed. Prints
counts and claim ids only.
"""

import uuid

from django.core.management.base import BaseCommand, CommandError

from model_hub.services.import_image_slots import adopt_shared_references

MAX_BATCH_SIZE = 500


class Command(BaseCommand):
    help = (
        "Copy import image slot objects that other cells share into slots of "
        "their own (counts only; --dry-run changes nothing)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--organization", default=None)
        parser.add_argument("--batch-size", type=int, default=100)
        parser.add_argument("--max-batches", type=int, default=None)
        parser.add_argument("--after", default=None)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        batch_size = options["batch_size"]
        if not 1 <= batch_size <= MAX_BATCH_SIZE:
            raise CommandError(f"--batch-size must be between 1 and {MAX_BATCH_SIZE}")
        max_batches = options["max_batches"]
        if max_batches is not None and max_batches < 1:
            raise CommandError("--max-batches must be at least 1")
        after = None
        if options["after"]:
            try:
                tenant, claim = options["after"].split(",")
                after = (uuid.UUID(tenant), uuid.UUID(claim))
            except ValueError as error:
                raise CommandError("--after must be ORG_ID,CLAIM_ID") from error
        totals = adopt_shared_references(
            organization_id=options["organization"],
            batch_size=batch_size,
            max_batches=max_batches,
            dry_run=options["dry_run"],
            after=after,
        )
        cursor = totals.pop("next")
        for name in sorted(totals):
            self.stdout.write(f"{name}: {totals[name]}")
        self.stdout.write(
            "next: none" if cursor is None else f"next: {cursor[0]},{cursor[1]}"
        )
        if totals.get("failed"):
            raise CommandError(f"{totals['failed']} cells were not adopted")
