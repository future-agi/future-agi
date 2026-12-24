"""Stage content-addressed archive fixtures for production certification.

Usage:
    python manage.py certification_archive_fixture \\
        --organization <org_id> \\
        --suite production_agents_v2 \\
        --from-dir /path/to/certification-agents \\
        [--fixture python-chat-unpackaged]

    python manage.py certification_archive_fixture \\
        --print-fingerprints \\
        --from-dir /path/to/certification-agents
"""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from accounts.models import Organization
from simulate.certification.manifest import (
    CertificationManifestError,
    load_suite,
    validate_manifest,
)
from simulate.services.certification_fixtures import (
    compute_directory_fingerprint,
    fixture_exists,
    stage_fixture_from_dir,
)

_FIXTURE_LANES = ("archive_agents", "voice_providers", "oss_mixed", "product_flows")


class Command(BaseCommand):
    help = "Stage pinned certification archive fixtures into private storage or print lock fingerprints."

    def add_arguments(self, parser):
        parser.add_argument(
            "--from-dir", required=True, help="Local checkout of certification-agents."
        )
        parser.add_argument("--organization", help="Certification organization UUID.")
        parser.add_argument(
            "--suite", default="production_agents_v2", help="Suite key."
        )
        parser.add_argument(
            "--fixture",
            action="append",
            default=[],
            help="Optional fixture slug filter.",
        )
        parser.add_argument(
            "--print-fingerprints",
            action="store_true",
            help="Print JSON lock map of SourceFingerprints for all fixture folders under --from-dir.",
        )

    def handle(self, *args, **options):
        from_dir = Path(options["from_dir"]).expanduser().resolve()
        if not from_dir.is_dir():
            raise CommandError(f"--from-dir does not exist: {from_dir}")

        if options["print_fingerprints"]:
            lock: dict[str, dict] = {}
            for lane in _FIXTURE_LANES:
                lane_dir = from_dir / lane
                if not lane_dir.is_dir():
                    continue
                for folder in sorted(lane_dir.iterdir()):
                    if not folder.is_dir() or folder.name.startswith("."):
                        continue
                    fp, count, nbytes = compute_directory_fingerprint(folder)
                    lock[folder.name] = {
                        "path": f"{lane}/{folder.name}",
                        "files": count,
                        "bytes": nbytes,
                        "source_fingerprint": fp,
                    }
            self.stdout.write(json.dumps(lock, indent=2, sort_keys=True))
            return

        org_id = options.get("organization")
        if not org_id:
            raise CommandError(
                "--organization is required unless --print-fingerprints is set"
            )
        try:
            organization = Organization.objects.get(id=org_id)
        except (Organization.DoesNotExist, ValueError) as exc:
            raise CommandError("organization not found") from exc

        from simulate.services.certification import manifest_settings

        settings_map = {
            "PRODUCTION_CERTIFICATION_ECHO_BASE_URL": "https://echo.invalid",
            **{k: v for k, v in manifest_settings().items() if v},
        }
        try:
            normalized = validate_manifest(
                load_suite(options["suite"]), manifest_settings=settings_map
            )
        except CertificationManifestError as exc:
            raise CommandError(exc.message) from exc

        requested = set(options["fixture"] or [])
        staged = 0
        skipped = 0
        seen: set[str] = set()
        for case in normalized["cases"]:
            source = case.get("source") or {}
            if source.get("kind") != "archive":
                continue
            slug = source["fixture"]
            if requested and slug not in requested:
                continue
            if slug in seen:
                continue
            seen.add(slug)
            fp = source["source_fingerprint"]
            origin_path = source["origin"]["path"]
            fixture_dir = (from_dir / origin_path).resolve()
            try:
                fixture_dir.relative_to(from_dir)
            except ValueError as exc:
                raise CommandError(
                    f"origin path escapes --from-dir: {origin_path}"
                ) from exc
            if fixture_exists(organization, fp):
                skipped += 1
                self.stdout.write(f"present {slug} ({fp[:12]}...)")
                continue
            try:
                info = stage_fixture_from_dir(organization, fixture_dir, fp)
            except (FileNotFoundError, ValueError) as exc:
                raise CommandError(str(exc)) from exc
            staged += 1
            self.stdout.write(
                f"staged {slug} ({info['files']} files, {info['bytes']} bytes, {fp[:12]}...)"
            )

        if requested - seen:
            raise CommandError(
                "unknown archive fixture(s): " + ", ".join(sorted(requested - seen))
            )
        self.stdout.write(f"Done: staged={staged} already_present={skipped}")
