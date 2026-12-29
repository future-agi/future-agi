"""One-off renormalization and support re-key command for non-ASCII email accounts.

Runbook:
1. Counts-only dry run (default, zero writes, zero addresses printed):
   ``python manage.py renormalize_non_ascii_emails``
2. Gated apply with mandatory backup and automatic readback verification:
   ``python manage.py renormalize_non_ascii_emails --apply --backup-file /path/backup.json``
   Collisions are reported by count and never auto-merged; resolve manually.
3. Support path for an individual affected account:
   ``python manage.py renormalize_non_ascii_emails --rekey-user <uuid> --target-email <addr>``
   Pass ``--apply --backup-file /path/backup.json`` after confirming dry-run counts.
"""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from accounts.models import User
from accounts.services.email_canonicalization import (
    apply_non_ascii_email_renormalization,
    plan_non_ascii_email_renormalization,
    plan_support_user_rekey,
)


class Command(BaseCommand):
    help = (
        "Dry-run or apply ASCII-only email canonicalization for non-ASCII accounts "
        "(collisions are counted and skipped, never auto-merged)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Apply non-colliding updates (requires --backup-file). Default is counts-only dry run.",
        )
        parser.add_argument(
            "--backup-file",
            type=str,
            default="",
            help="Required with --apply: path to write pre-change JSON backup before updating.",
        )
        parser.add_argument(
            "--mapping-file",
            type=str,
            default="",
            help="Optional JSON file mapping user_id -> canonical_email for bulk mode.",
        )
        parser.add_argument(
            "--rekey-user",
            type=str,
            default="",
            help="Support mode: single user UUID to re-key.",
        )
        parser.add_argument(
            "--target-email",
            type=str,
            default="",
            help="Support mode: target canonical email (required with --rekey-user).",
        )

    def handle(self, *args, **options):
        apply_changes = bool(options["apply"])
        backup_file = (options["backup_file"] or "").strip()
        mapping_file = (options["mapping_file"] or "").strip()
        rekey_user = (options["rekey_user"] or "").strip()
        target_email = (options["target_email"] or "").strip()

        if apply_changes and not backup_file:
            raise CommandError(
                "--apply requires --backup-file for backup and rollback safety."
            )

        if rekey_user:
            if not target_email:
                raise CommandError("--rekey-user requires --target-email.")
            try:
                plan = plan_support_user_rekey(
                    user_id=rekey_user, target_email=target_email
                )
            except User.DoesNotExist as exc:
                raise CommandError(f"User not found: {rekey_user}") from exc
            if plan.collisions:
                raise CommandError(
                    "Target email causes a collision with another account; refusing to auto-merge."
                )
            if plan.invalid:
                raise CommandError("Target email is invalid.")
        else:
            explicit_mappings: dict[str, str] | None = None
            if mapping_file:
                raw_map = json.loads(Path(mapping_file).read_text())
                if not isinstance(raw_map, dict):
                    raise CommandError(
                        "--mapping-file must contain a JSON object of user_id -> email."
                    )
                explicit_mappings = {str(k): str(v) for k, v in raw_map.items()}
            plan = plan_non_ascii_email_renormalization(
                explicit_mappings=explicit_mappings
            )

        if not apply_changes:
            self.stdout.write(json.dumps(plan.counts_summary(mode="dry_run")))
            return

        updated, readback_verified = apply_non_ascii_email_renormalization(
            plan, backup_path=Path(backup_file)
        )
        summary = plan.counts_summary(mode="apply")
        summary["updated"] = updated
        summary["readback_verified"] = readback_verified
        self.stdout.write(json.dumps(summary))
        if not readback_verified:
            raise CommandError(
                "Readback verification failed after applying email updates."
            )
