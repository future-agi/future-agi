"""Encrypt Model Hub provider and BYOK credentials still stored as legacy or plaintext values.

Usage:
    python manage.py encrypt_provider_credentials [--dry-run] [--batch-size N] [--database ALIAS]

Safe to run repeatedly: rows already stored with ``enc::`` Fernet ciphertext,
empty values, or null values are left untouched byte-for-byte.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS

from model_hub.utils.credential_encryption import backfill_provider_credentials


class Command(BaseCommand):
    help = (
        "Encrypt Model Hub ApiKey, SecretModel, and CustomAIModel credentials "
        "still stored as legacy salted base64 or plaintext."
    )

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=500)
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count rows needing encryption and make no writes.",
        )
        parser.add_argument(
            "--database",
            default=DEFAULT_DB_ALIAS,
            help="Django database alias to backfill (default: default).",
        )

    def handle(self, *args, **options):
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be at least 1")
        try:
            counts = backfill_provider_credentials(
                batch_size=options["batch_size"],
                dry_run=options["dry_run"],
                using=options.get("database") or DEFAULT_DB_ALIAS,
            )
        except ValueError as exc:
            raise CommandError(f"Cannot encrypt provider credentials: {exc}") from exc
        self.stdout.write(
            json.dumps({"dry_run": options["dry_run"], **counts}, sort_keys=True)
        )
