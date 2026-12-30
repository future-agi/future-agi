"""Expire unspent balances of expired promotional managed-credit grants."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from ee.usage.services import managed_credits

_MICROS_PER_USD = Decimal("1000000")


def _parse_as_of(raw: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise CommandError(f"Invalid --as-of timestamp: {raw!r}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class Command(BaseCommand):
    help = (
        "Expire unspent balances of expired promotional managed-credit grants. "
        "Use --dry-run to preview balances that would expire without modifying "
        "the ledger."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview expired promotional credit balances without writing expiry entries.",
        )
        parser.add_argument(
            "--org-id",
            default="",
            metavar="UUID",
            help="Restrict expiry sweep to a single organization UUID.",
        )
        parser.add_argument(
            "--as-of",
            default="",
            metavar="ISO8601",
            help="Evaluate expiry against this UTC timestamp instead of now. "
            "A future one needs --dry-run.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Emit machine-readable JSON output.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        org_id: uuid.UUID | None = None
        if options["org_id"]:
            try:
                org_id = uuid.UUID(str(options["org_id"]).strip())
            except ValueError as exc:
                raise CommandError(
                    f"Invalid --org-id UUID: {options['org_id']!r}"
                ) from exc

        as_of = _parse_as_of(options["as_of"]) if options["as_of"] else None

        try:
            result = managed_credits.expire_promotional_credits(
                as_of=as_of,
                dry_run=dry_run,
                organization_id=org_id,
            )
        except managed_credits.ManagedCreditError as exc:
            raise CommandError(str(exc)) from exc

        if options["as_json"]:
            self.stdout.write(json.dumps(result, sort_keys=True))
            return

        prefix = "[DRY RUN] " if dry_run else ""
        total_usd = Decimal(result["expired_micros"]) / _MICROS_PER_USD
        self.stdout.write(
            f"{prefix}checked_orgs={result['checked_orgs']} "
            f"orgs_with_expiry={result['orgs_with_expiry']} "
            f"expired_grants={result['expired_grants']} "
            f"expired_usd=${total_usd:.6f} "
            f"held_grants={result['held_grants']} "
            f"errors={result['errors']}"
        )
        for org_detail in result["details"]:
            for grant_item in org_detail["grants"]:
                grant_usd = Decimal(grant_item["amount_micros"]) / _MICROS_PER_USD
                self.stdout.write(
                    f"  {prefix}org={org_detail['org_id']} "
                    f"grant={grant_item['grant_id']} "
                    f"amount_usd=${grant_usd:.6f} "
                    f"expires_at={grant_item['expires_at']}"
                )
            for grant_item in org_detail["held"]:
                grant_usd = Decimal(grant_item["amount_micros"]) / _MICROS_PER_USD
                self.stdout.write(
                    f"  {prefix}held org={org_detail['org_id']} "
                    f"grant={grant_item['grant_id']} "
                    f"amount_usd=${grant_usd:.6f} "
                    f"expires_at={grant_item['expires_at']} "
                    f"reason={grant_item['reason']}"
                )
