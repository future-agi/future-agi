"""Encrypt webhook credentials still saved only in clear text.

Migration 0058 does this on upgrade. It writes nothing without a stable
integration encryption key; run this command once the key is set. Idempotent:
rows already encrypted are not touched. Prints counts only.
"""

from django.core.management.base import BaseCommand, CommandError

from agentcc.models.webhook import AgentccWebhook
from agentcc.services.webhook_credential_backfill import (
    BackfillRefused,
    encrypt_legacy_webhook_credentials,
    key_problem,
)


class Command(BaseCommand):
    help = "Encrypt webhook headers and signing secrets saved before encryption."

    def add_arguments(self, parser):
        parser.add_argument("--database", default="default")

    def handle(self, *args, **options):
        if key_problem() is not None:
            raise CommandError(
                "The integration encryption key is not usable by every process: "
                "set INTEGRATION_ENCRYPTION_KEY and run this again."
            )
        try:
            counts = encrypt_legacy_webhook_credentials(
                AgentccWebhook,
                using=options["database"],
                write=lambda line: self.stdout.write(line),
            )
        except BackfillRefused:
            raise CommandError(
                "A webhook credential did not read back as written; nothing more "
                "was changed. Check that every process uses the same key."
            ) from None
        if not counts:
            self.stdout.write("Webhook credentials: nothing left to encrypt.")
