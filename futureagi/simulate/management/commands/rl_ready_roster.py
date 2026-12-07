"""Print the platform's train/test roster for a pinned ready world as JSON."""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from simulate.models import HarnessSuiteRelease
from simulate.services.rl_sessions import release_roster


class Command(BaseCommand):
    help = "Print the platform's release_roster(suite) JSON for a ready world."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--world", required=True, help="Ready world name (e.g. retail).")

    def handle(self, *args, **options) -> None:
        world = options["world"]
        suite = (
            HarnessSuiteRelease.no_workspace_objects.filter(
                organization__isnull=True,
                deleted=False,
                environment__organization__isnull=True,
                environment__deleted=False,
                environment__parent__isnull=True,
                environment__name=world,
            )
            .select_related("environment")
            .order_by("-created_at")
            .first()
        )
        if suite is None:
            raise CommandError(f"no ready release found for world {world!r}")
        self.stdout.write(json.dumps(release_roster(suite), indent=2, sort_keys=True))
