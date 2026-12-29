"""Idempotently scrub legacy plaintext ``user_api_key`` values from simulate call metadata."""

from __future__ import annotations

from django.core.management.base import BaseCommand

from simulate.models import CallExecution
from simulate.models.run_test import CreateCallExecution


def _scrub_table(
    model_cls,
    field_name: str,
    *,
    batch_size: int,
    dry_run: bool,
) -> int:
    """Scrub ``user_api_key`` from JSON field ``field_name`` using keyset pagination."""
    page_size = max(1, int(batch_size))
    scrubbed = 0
    last_pk = None
    has_key_filter = {f"{field_name}__has_key": "user_api_key"}

    while True:
        qs = (
            model_cls._base_manager.filter(**has_key_filter)
            .only("pk", field_name)
            .order_by("pk")
        )
        if last_pk is not None:
            qs = qs.filter(pk__gt=last_pk)
        page = list(qs[:page_size])
        if not page:
            break
        for row in page:
            meta = dict(getattr(row, field_name) or {})
            if "user_api_key" not in meta:
                continue
            scrubbed += 1
            if not dry_run:
                meta.pop("user_api_key", None)
                model_cls._base_manager.filter(pk=row.pk).update(**{field_name: meta})
        if len(page) < page_size:
            break
        last_pk = page[-1].pk

    return scrubbed


def scrub_legacy_user_api_keys(
    *, batch_size: int = 500, dry_run: bool = False
) -> dict[str, int]:
    """Remove legacy ``user_api_key`` entries without touching other metadata keys."""
    return {
        "create_call_execution": _scrub_table(
            CreateCallExecution, "metadata", batch_size=batch_size, dry_run=dry_run
        ),
        "call_execution": _scrub_table(
            CallExecution, "call_metadata", batch_size=batch_size, dry_run=dry_run
        ),
    }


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
