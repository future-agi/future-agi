"""Seed or refresh live ``ManagedToolPriceRate`` rows from defaults or JSON feed."""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from agentcc.services.managed_tool_price_rates import (
    load_rates_from_json_source,
    seed_default_managed_tool_rates,
)
from agentcc.services.managed_tool_pricing import sync_managed_tool_rates


class Command(BaseCommand):
    help = (
        "Seed or refresh ManagedToolPriceRate rows for platform-managed MCP tools "
        "from verified defaults and/or a JSON pricing feed."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--seed-defaults",
            action="store_true",
            help="Seed/update the 26 canonical Instant-Managed connector default rates.",
        )
        parser.add_argument(
            "--from-json",
            dest="from_json",
            default="",
            help="Path or HTTP(S) URL to a JSON pricing feed.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Overwrite existing rates even when is_custom_override=True.",
        )

    def handle(self, *args, **options):
        seed_defaults = bool(options.get("seed_defaults"))
        from_json = str(options.get("from_json") or "").strip()
        force = bool(options.get("force"))

        if not seed_defaults and not from_json:
            seed_defaults = True

        total_created = 0
        total_updated = 0
        total_skipped = 0
        stale: list[str] = []

        if seed_defaults:
            res = seed_default_managed_tool_rates(force=force)
            total_created += res["created"]
            total_updated += res["updated"]
            total_skipped += res["skipped_custom"]
            stale = res["stale"]

        if from_json:
            try:
                entries = load_rates_from_json_source(from_json)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                raise CommandError(
                    f"Failed to load pricing feed {from_json!r}: {exc}"
                ) from exc
            res = sync_managed_tool_rates(entries, force=force)
            total_created += res["created"]
            total_updated += res["updated"]
            total_skipped += res["skipped_custom"]
            stale = res["stale"]

        self.stdout.write(
            self.style.SUCCESS(
                f"ManagedToolPriceRate sync complete: "
                f"created={total_created} updated={total_updated} "
                f"skipped_custom={total_skipped} stale={len(stale)}"
            )
        )
        if stale:
            self.stdout.write(
                self.style.WARNING(
                    "Stale rates past price_effective_until: " + ", ".join(stale)
                )
            )
