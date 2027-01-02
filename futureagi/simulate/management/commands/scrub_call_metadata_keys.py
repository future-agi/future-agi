"""Idempotently scrub legacy plaintext ``user_api_key`` values from simulate call metadata.

``migrate`` runs the call part itself before migration 0186 (see
``simulate.migration_preconditions``). Run this once more, as an operator
one-shot, when no process of the earlier release is left:

    SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator python manage.py scrub_call_metadata_keys
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.core.management.base import BaseCommand
from django.db import connections, models, router
from django.db.models import F
from django.db.models.functions import Cast, Substr

from simulate.models import CallExecution
from simulate.models.run_test import CreateCallExecution


def _long_columns_rewritten(
    model_cls, scrubbed_field: str, *, using: str | None = None
) -> dict[str, Any]:
    """Every other JSON and text column of the table, set to its own value.

    Postgres stores a long value out of line and logs an UPDATE that leaves it
    alone without the value. A logical replication consumer then receives the
    row without it unless the table has full replica identity, and the ClickHouse
    mirror keeps an empty value as the newest version of the row. A plain
    ``SET column = column`` keeps the stored value too, so each expression builds
    a new one: the content is the same, and Postgres logs it in full.

    Only columns the table has are named: this runs before the migrations of the
    release it ships with.
    """
    connection = connections[using or router.db_for_write(model_cls)]
    with connection.cursor() as cursor:
        present = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor, model_cls._meta.db_table
            )
        }
    rewritten: dict[str, Any] = {}
    for field in model_cls._meta.concrete_fields:
        if field.name == scrubbed_field or field.column not in present:
            continue
        if isinstance(field, models.JSONField):
            rewritten[field.name] = Cast(
                Cast(F(field.name), models.TextField()), models.JSONField()
            )
        elif isinstance(field, (models.CharField, models.TextField)):
            rewritten[field.name] = Substr(F(field.name), 1)
    return rewritten


def _scrub_table(
    model_cls,
    field_name: str,
    *,
    batch_size: int,
    dry_run: bool,
    rewritten: Mapping[str, Any] | None = None,
    using: str | None = None,
) -> int:
    """Scrub ``user_api_key`` from JSON field ``field_name`` using keyset pagination.

    ``rewritten`` holds the other columns each UPDATE sets, with their values.
    ``using`` names the database; without it the router chooses.
    """
    page_size = max(1, int(batch_size))
    scrubbed = 0
    last_pk = None
    has_key_filter = {f"{field_name}__has_key": "user_api_key"}

    while True:
        qs = (
            model_cls._base_manager.using(using)
            .filter(**has_key_filter)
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
                model_cls._base_manager.using(using).filter(pk=row.pk).update(
                    **{**(rewritten or {}), field_name: meta}
                )
        if len(page) < page_size:
            break
        last_pk = page[-1].pk

    return scrubbed


def scrub_call_executions(
    *, batch_size: int = 500, dry_run: bool = False, using: str | None = None
) -> int:
    """Remove the key from the calls and write their long columns again."""
    return _scrub_table(
        CallExecution,
        "call_metadata",
        batch_size=batch_size,
        dry_run=dry_run,
        rewritten=_long_columns_rewritten(CallExecution, "call_metadata", using=using),
        using=using,
    )


def scrub_legacy_user_api_keys(
    *, batch_size: int = 500, dry_run: bool = False
) -> dict[str, int]:
    """Remove legacy ``user_api_key`` entries without touching other metadata keys."""
    return {
        # Not mirrored, so its other columns need no rewrite.
        "create_call_execution": _scrub_table(
            CreateCallExecution, "metadata", batch_size=batch_size, dry_run=dry_run
        ),
        "call_execution": scrub_call_executions(batch_size=batch_size, dry_run=dry_run),
    }


class Command(BaseCommand):
    help = (
        "Idempotently remove legacy user_api_key entries from simulate call metadata. "
        "Where simulate_call_execution is mirrored to ClickHouse, run it from the new "
        "image before migrate, and repeat it until it reports call_execution=0."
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
