"""Encrypt, repair, or reverse Model Hub provider and BYOK credentials.

Usage:
    python manage.py encrypt_provider_credentials [--dry-run] [--batch-size N] [--database ALIAS]
    python manage.py encrypt_provider_credentials --repair [--dry-run] [--batch-size N] [--database ALIAS]
    python manage.py encrypt_provider_credentials --reverse [--dry-run] [--batch-size N] [--database ALIAS]

Safe to run repeatedly: rows already in the target format, empty values, or
null values are left untouched byte-for-byte.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS

from model_hub.utils.credential_encryption import (
    backfill_provider_credentials,
    repair_provider_credentials,
    reverse_provider_credentials,
)


class Command(BaseCommand):
    help = (
        "Encrypt Model Hub ApiKey, SecretModel, and CustomAIModel credentials "
        "from legacy salted base64 or plaintext, repair double-wrapped rows, or "
        "reverse enc:: rows back to legacy salted base64 for rollback."
    )

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=500)
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count matching rows and make no writes.",
        )
        parser.add_argument(
            "--database",
            default=DEFAULT_DB_ALIAS,
            help="Django database alias to operate on (default: default).",
        )
        parser.add_argument(
            "--repair",
            action="store_true",
            help="Normalize legacy-salted rows wrapping enc:: ciphertext to single enc:: ciphertext.",
        )
        parser.add_argument(
            "--reverse",
            action="store_true",
            help="Convert enc:: Fernet credentials back to legacy salted base64 for rollback.",
        )

    def handle(self, *args, **options):
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be at least 1")
        if options["repair"] and options["reverse"]:
            raise CommandError("Cannot combine --repair and --reverse.")
        using = options.get("database") or DEFAULT_DB_ALIAS
        batch_size = options["batch_size"]
        dry_run = options["dry_run"]
        mode = "encrypt"
        try:
            if options["reverse"]:
                mode = "reverse"
                counts = reverse_provider_credentials(
                    batch_size=batch_size, dry_run=dry_run, using=using
                )
            elif options["repair"]:
                mode = "repair"
                counts = repair_provider_credentials(
                    batch_size=batch_size, dry_run=dry_run, using=using
                )
            else:
                mode = "encrypt"
                counts = backfill_provider_credentials(
                    batch_size=batch_size, dry_run=dry_run, using=using
                )
        except ValueError as exc:
            raise CommandError(
                f"Cannot process provider credentials ({mode}): {exc}"
            ) from exc
        self.stdout.write(
            json.dumps({"dry_run": dry_run, "mode": mode, **counts}, sort_keys=True)
        )
