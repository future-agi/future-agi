"""Print the platform's train/test roster for a pinned ready world as JSON."""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from simulate.models import HarnessSuiteRelease
from simulate.services.ready_environments import PINNED
from simulate.services.rl_corpora import CORPUS_SOURCE, is_corpus_suite
from simulate.services.rl_sessions import release_roster


class Command(BaseCommand):
    help = "Print the platform's release_roster(suite) JSON for a ready world."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--world", required=True, help="Ready world name (e.g. retail)."
        )
        parser.add_argument(
            "--pinned",
            default=str(PINNED),
            help="Path to ready_environments.json for digest verification.",
        )

    def handle(self, *args, **options) -> None:
        world = options["world"]
        pinned_path = Path(options["pinned"])
        try:
            manifest = json.loads(pinned_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CommandError(
                f"could not read pinned manifest {pinned_path}: {exc}"
            ) from exc
        entry = next(
            (e for e in (manifest.get("environments") or []) if e.get("name") == world),
            None,
        )
        if entry is None:
            raise CommandError(f"world {world!r} not found in {pinned_path}")
        if entry.get("source") == CORPUS_SOURCE:
            raise CommandError(
                f"world {world!r} is a corpus release; corpus rosters are not enumerable "
                "— use /task_groups and /task instead"
            )

        env_digest = entry.get("environment")
        suite_digest = entry.get("suite")
        suite = (
            HarnessSuiteRelease.no_workspace_objects.filter(
                organization__isnull=True,
                deleted=False,
                environment__organization__isnull=True,
                environment__deleted=False,
                environment__parent__isnull=True,
                environment__name=world,
                environment__digest=env_digest,
                digest=suite_digest,
            )
            .select_related("environment")
            .order_by("-created_at")
            .first()
        )
        if suite is None:
            raise CommandError(
                f"no ready release found for world {world!r} matching pinned digests "
                f"({env_digest}, {suite_digest}); "
                "re-run seed_ready_environments or pass --pinned matching the registered release"
            )
        if is_corpus_suite(suite):
            raise CommandError(
                f"world {world!r} is a corpus release; corpus rosters are not enumerable "
                "— use /task_groups and /task instead"
            )
        self.stdout.write(json.dumps(release_roster(suite), indent=2, sort_keys=True))
