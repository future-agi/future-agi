"""Management command to reconcile stuck Running/Uploading dataset columns.

Defaults to dry-run mode (prints counts without writing). Pass ``--apply`` to
persist transitions under row-level locks.
"""

from __future__ import annotations

import json
import uuid

from django.core.management.base import BaseCommand, CommandError

from model_hub.services.column_state_reconciler import (
    DEFAULT_RECOVERY_BATCH_SIZE,
    reconcile_stuck_columns_batch,
)


class Command(BaseCommand):
    help = (
        "Reconcile dataset columns (and stale UserEvalMetric rows) stuck in "
        "active Running/Uploading states. Dry-run by default; pass --apply to write."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Report candidate stuck columns without writing (default when --apply is omitted).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Apply reconciliation updates to the database.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_RECOVERY_BATCH_SIZE,
            help=f"Maximum datasets/metrics per sweep (default: {DEFAULT_RECOVERY_BATCH_SIZE}).",
        )
        parser.add_argument(
            "--dataset-id",
            type=str,
            default=None,
            help="Optional single dataset UUID to reconcile.",
        )
        parser.add_argument(
            "--skip-evals",
            action="store_true",
            default=False,
            help="Skip stale UserEvalMetric reconciliation.",
        )

    def handle(self, *args, **options):
        apply_changes = bool(options["apply"])
        if apply_changes and options["dry_run"]:
            raise CommandError("Pass either --dry-run or --apply, not both.")

        batch_size = int(options["batch_size"])
        if batch_size < 1:
            raise CommandError("--batch-size must be >= 1.")

        dataset_id = options["dataset_id"]
        if dataset_id is not None:
            try:
                uuid.UUID(str(dataset_id))
            except ValueError as exc:
                raise CommandError("--dataset-id must be a valid UUID.") from exc

        summary = reconcile_stuck_columns_batch(
            batch_size=batch_size,
            apply=apply_changes,
            include_evals=not bool(options["skip_evals"]),
            dataset_id=dataset_id,
        )
        payload = {
            "mode": "apply" if apply_changes else "dry_run",
            **summary,
        }
        self.stdout.write(json.dumps(payload, sort_keys=True))
