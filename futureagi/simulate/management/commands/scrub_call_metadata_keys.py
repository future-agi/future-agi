"""Idempotently scrub legacy plaintext  values from simulate call metadata."""

from __future__ import annotations

from django.core.management.base import BaseCommand

from simulate.models import CallExecution
from simulate.models.run_test import CreateCallExecution


def scrub_legacy_user_api_keys(
    *, batch_size: int = 500, dry_run: bool = False
) -> dict[str, int]:
    """Remove legacy  entries without touching ."""
    counts = {"create_call_execution": 0, "call_execution": 0}

    queue_qs = CreateCallExecution._base_manager.filter(
        metadata__has_key="user_api_key"
    ).only("pk", "metadata")
    for queue_row in queue_qs.iterator(chunk_size=batch_size):
        meta = dict(queue_row.metadata or {})
        if "user_api_key" not in meta:
            continue
        counts["create_call_execution"] += 1
        if not dry_run:
            meta.pop("user_api_key", None)
            CreateCallExecution._base_manager.filter(pk=queue_row.pk).update(
                metadata=meta
            )

    call_qs = CallExecution._base_manager.filter(
        call_metadata__has_key="user_api_key"
    ).only("pk", "call_metadata")
    for call_row in call_qs.iterator(chunk_size=batch_size):
        meta = dict(call_row.call_metadata or {})
        if "user_api_key" not in meta:
            continue
        counts["call_execution"] += 1
        if not dry_run:
            meta.pop("user_api_key", None)
            CallExecution._base_manager.filter(pk=call_row.pk).update(
                call_metadata=meta
            )

    return counts


class Command(BaseCommand):
    help = (
        "Idempotently remove legacy user_api_key entries from simulate call metadata."
    )

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=500)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        counts = scrub_legacy_user_api_keys(
            batch_size=options["batch_size"],
            dry_run=options["dry_run"],
        )
        mode = "would scrub" if options["dry_run"] else "scrubbed"
        self.stdout.write(
            f"{mode} create_call_execution={counts['create_call_execution']} "
            f"call_execution={counts['call_execution']}"
        )
