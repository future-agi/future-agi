"""Idempotently seed ``RlCatalogEntry`` rows from ALK's pinned catalog manifest.

Safe to run on every install and upgrade: unchanged entries are skipped with zero DB
writes, and non-hostable licenses are refused if marked ``commercial_use=True``.

Usage:
    python manage.py seed_rl_catalog
    python manage.py seed_rl_catalog --download-bundles
    python manage.py seed_rl_catalog --dry-run
    python manage.py seed_rl_catalog --only fleurs_asr --only nayana_ocr
    python manage.py seed_rl_catalog --prune-stale
    python manage.py seed_rl_catalog --manifest /path/to/catalog_manifest.json
"""

from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from simulate.services import rl_catalog_seed
from simulate.services.rl_catalog_seed import (
    PINNED_MANIFEST_PATH,
    CatalogSeedError,
)


class Command(BaseCommand):
    help = "Idempotently seed RlCatalogEntry rows from ALK's pinned catalog manifest."

    def add_arguments(self, parser):
        parser.add_argument(
            "--manifest",
            type=Path,
            default=PINNED_MANIFEST_PATH,
            help="Path to a futureagi.catalog-manifest.v1 JSON file.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Validate and report changes without writing any DB rows.",
        )
        parser.add_argument(
            "--only",
            action="append",
            default=None,
            help="Seed only the named catalog entry (may be repeated).",
        )
        parser.add_argument(
            "--prune-stale",
            action="store_true",
            default=False,
            help="Remove RlCatalogEntry rows absent from the manifest (ignored with --dry-run or --only).",
        )
        parser.add_argument(
            "--download-bundles",
            action="store_true",
            default=False,
            help=(
                "Download, verify, and stage hosted catalog archives to object storage "
                "and register corpus releases when download_url and archive metadata are present."
            ),
        )

    def handle(self, *args, **options):
        try:
            seeded = rl_catalog_seed.seed_rl_catalog(
                manifest_path=options["manifest"],
                dry_run=bool(options["dry_run"]),
                only=options["only"],
                prune_stale=bool(options["prune_stale"]),
                download_bundles=bool(options["download_bundles"]),
            )
        except CatalogSeedError as exc:
            raise CommandError(str(exc)) from exc

        prefix = "[dry-run] " if options["dry_run"] else ""
        self.stdout.write(
            f"{prefix}rl catalog: {len(seeded.registered)} registered, "
            f"{len(seeded.present)} already present, "
            f"{len(seeded.locked)} linked to suite, "
            f"{len(seeded.failed)} failed"
        )
        for name, reason in seeded.failed.items():
            self.stderr.write(f"  {name}: {reason}")
        if seeded.failed:
            raise CommandError(
                f"{len(seeded.failed)} RL catalog entry(ies) failed validation or seeding"
            )
