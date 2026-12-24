"""Verify and register a sealed corpus release directory as a system release.

System corpus releases must declare ``commercial_use: true`` and an SPDX license in
``HOSTABLE_CORPUS_LICENSES``. Non-commercial corpora are refused with
``corpus_license_not_hostable`` (no flag overrides this).

Usage:
    python manage.py register_corpus_release --dir /path/to/sealed-corpus [--lock]
    python manage.py register_corpus_release --environment DIR/environment --suite DIR/suite [--lock]
"""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from simulate.services.harness_release_locks import lock_release, lock_summary
from simulate.services.harness_releases import register_release
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.rl_corpora import is_corpus_manifest


class Command(BaseCommand):
    help = "Verify and register a sealed corpus directory as a system release."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--dir",
            type=Path,
            dest="bundle_dir",
            help="Sealed corpus directory containing environment/ and suite/.",
        )
        parser.add_argument("--environment", type=Path)
        parser.add_argument("--suite", type=Path)
        parser.add_argument(
            "--lock",
            action="store_true",
            help="Create the futureagi.corpus-release-lock.v1 release lock after registering.",
        )

    def handle(self, *args, **options) -> None:
        bundle_dir: Path | None = options.get("bundle_dir")
        env_dir: Path | None = options.get("environment")
        suite_dir: Path | None = options.get("suite")

        if bundle_dir is not None:
            if env_dir is not None or suite_dir is not None:
                raise CommandError(
                    "pass either --dir or --environment/--suite, not both"
                )
            env_dir = bundle_dir / "environment"
            suite_dir = bundle_dir / "suite"
        elif env_dir is None or suite_dir is None:
            raise CommandError("give --dir DIR or both --environment and --suite")

        suite_manifest_path = suite_dir / "suite.json"
        if not suite_manifest_path.is_file():
            raise CommandError(f"release_invalid: missing {suite_manifest_path}")
        try:
            suite_manifest = json.loads(suite_manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CommandError(
                f"release_invalid: could not parse suite.json: {exc}"
            ) from exc
        if not is_corpus_manifest(suite_manifest):
            raise CommandError(
                "not_a_corpus_release: suite.json must declare source='corpus'"
            )

        try:
            environment, suite = register_release(env_dir, suite_dir, organization=None)
            lock = lock_release(suite) if options.get("lock") else None
        except HostedHarnessError as exc:
            raise CommandError(f"{exc.code}: {exc.message}") from exc

        payload = {
            "environment": {
                "id": str(environment.id),
                "name": environment.name,
                "digest": environment.digest,
            },
            "suite": {
                "id": str(suite.id),
                "name": suite.name,
                "digest": suite.digest,
            },
            "lock": lock_summary(lock) if lock is not None else None,
        }
        self.stdout.write(json.dumps(payload))
