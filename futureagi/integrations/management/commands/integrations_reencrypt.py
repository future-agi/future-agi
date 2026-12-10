"""``manage.py integrations_reencrypt [--chunk N] [--dry-run]``: re-encrypt stored
integration credentials under the newest configured encryption key and report
exact migrated, remaining, and undecryptable counts (OME-194).

Exit status is non-zero (CommandError) while any credential remains on an older
key or cannot be decrypted.
"""

from django.core.management.base import BaseCommand, CommandError

from integrations.services import reencrypt
from integrations.services.credentials import EncryptionKeyNotConfigured


class Command(BaseCommand):
    help = (
        "Re-encrypt stored integration credentials under the newest "
        "INTEGRATION_ENCRYPTION_KEYS / INTEGRATION_ENCRYPTION_KEY entry."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--chunk",
            type=int,
            default=reencrypt.CHUNK,
            help="Number of rows to process per transaction batch (default: %(default)s).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only count credentials remaining on older keys or undecryptable without writing.",
        )

    def handle(self, *args, chunk, dry_run, **options):
        if chunk < 1:
            raise CommandError("--chunk must be at least 1.")
        try:
            out = reencrypt.run(chunk=chunk, dry_run=dry_run)
        except EncryptionKeyNotConfigured as exc:
            raise CommandError(str(exc)) from exc
        migrated = out["migrated"]
        remaining = out["remaining"]
        undecryptable = out["undecryptable"]
        self.stdout.write(
            f"migrated {migrated}; remaining {remaining}; undecryptable {undecryptable}"
        )
        for col, n in out["remaining_by_column"].items():
            if col != "total" and n:
                self.stdout.write(f"  {col}: {n}")
        if remaining or undecryptable:
            raise CommandError(
                "integration credentials remain on an older key or cannot be decrypted"
            )
