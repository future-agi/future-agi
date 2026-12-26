"""``manage.py integrations_reencrypt [--chunk N] [--dry-run]``: re-encrypt every
``CredentialManager``-encrypted column (integration credentials, AI Gateway
provider keys, org-config secrets in every config version, guardrail secret
configs, email alert configs, simulate/harness/RL ``enc::`` credentials,
simulate agent API keys, Falcon AI MCP connector auth/OAuth credentials, alert
monitor delivery webhooks, and external eval credentials) under the newest configured encryption key and report exact
migrated, remaining, and undecryptable counts.

A retired key may be removed ONLY after every covered column reports 0
remaining and 0 undecryptable. Exit status is non-zero (CommandError) while
any credential remains on an older key or cannot be decrypted.
"""

from django.core.management.base import BaseCommand, CommandError

from integrations.services import reencrypt
from integrations.services.credentials import EncryptionKeyNotConfigured


class Command(BaseCommand):
    help = (
        "Re-encrypt all CredentialManager-encrypted columns (integrations, "
        "gateway provider credentials, gateway org-config secrets, guardrail secrets, email alert configs, "
        "simulate/harness/RL enc:: credentials, simulate agent API keys, Falcon AI "
        "connector auth/OAuth credentials, alert monitor delivery webhooks, and external eval secrets) "
        "under the newest INTEGRATION_ENCRYPTION_KEYS / INTEGRATION_ENCRYPTION_KEY entry."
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
        covered_columns = sorted(
            col for col in out["remaining_by_column"] if col != "total"
        )
        self.stdout.write(
            f"migrated {migrated}; remaining {remaining}; undecryptable {undecryptable} "
            f"(columns checked: {', '.join(covered_columns)})"
        )
        for col, n in out["remaining_by_column"].items():
            if col != "total" and n:
                self.stdout.write(f"  {col}: {n}")
        if remaining or undecryptable:
            raise CommandError(
                "encrypted credentials remain on an older key or cannot be decrypted; "
                "do NOT remove the previous encryption key yet"
            )
        self.stdout.write(
            "All covered CredentialManager columns are on the newest key; "
            "remove the retired key only once every column encrypted with this key set is covered."
        )
