"""
Register the ready environments the pinned list names, as system releases.

The list is simulate/ready_environments.json, which an agent-learning-kit release updates by pull
request. The bootstrap runs this after `migrate` and `seed_system_evals` on every install and
upgrade; an environment already registered is skipped without a download.

Usage:
    python manage.py seed_ready_environments
    python manage.py seed_ready_environments --list PATH   # another list, e.g. a mirror's
    python manage.py seed_ready_environments --register-only   # defer publication explicitly
"""

from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from simulate.services import ready_environments
from simulate.services.env_hub.publishing import EnvHubPublishError
from simulate.services.ready_environments import PINNED, ReadyEnvironmentError


class Command(BaseCommand):
    help = "Register and verify-lock the pinned ready environments as system releases."

    def add_arguments(self, parser):
        parser.add_argument("--list", type=Path, default=PINNED)
        publication = parser.add_mutually_exclusive_group()
        publication.add_argument(
            "--lock",
            action="store_true",
            default=True,
            help="Verify and lock the pinned releases, including already registered ones.",
        )
        publication.add_argument(
            "--register-only",
            dest="lock",
            action="store_false",
            help="Register packages without publishing their locks.",
        )

    def handle(self, *args, **options):
        try:
            if options["lock"]:
                seeded = ready_environments.seed(options["list"], lock_releases=True)
            else:
                seeded = ready_environments.seed(options["list"])
        except (ReadyEnvironmentError, EnvHubPublishError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            f"ready environments: {len(seeded.registered)} registered, "
            f"{len(seeded.present)} already present, {len(seeded.locked)} locked, {len(seeded.failed)} failed"
        )
        if seeded.hub is not None:
            self.stdout.write(
                f"env hub official: {len(seeded.hub.published)} published, "
                f"{len(seeded.hub.unpublished)} unpublished, "
                f"{len(seeded.hub.skipped_removed)} removed"
            )
            if seeded.hub.skipped_immutable:
                self.stderr.write(
                    f"env hub official skipped immutable versions ({len(seeded.hub.skipped_immutable)}): "
                    "bump version in env_hub_official.json"
                )
                for name, reason in seeded.hub.skipped_immutable.items():
                    self.stderr.write(f"  {name}: {reason}")
        for name, reason in seeded.failed.items():
            self.stderr.write(f"  {name}: {reason}")
        if seeded.failed:
            raise CommandError(
                f"{len(seeded.failed)} ready environment(s) were not registered"
            )
