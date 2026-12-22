"""Report, and with --apply encrypt, org-config secrets stored in clear.

The config writer stores the cache, a2a, audit and alerting secrets of every
version it saves encrypted, but a version saved before it did (and every
inactive or soft-deleted version, which is never saved again) keeps them in
clear. This command finds them in every version of every org and, with
--apply, encrypts them as the writer would
(``org_config_secrets.encrypt_stored_org_config_secrets``). The upgrade's
post-rollout step (``reconcile_oss_upgrade_data --phase post-rollout``) runs
the same backfill; this command is for checking it, or running it by hand.

    python manage.py agentcc_encrypt_org_config_secrets [--apply]
        [--batch-size N] [--database ALIAS]

Dry run by default. Prints one JSON line of counts, never a value. Running
--apply again changes nothing. Run --apply only once every pod runs a release
that decrypts these secrets before the gateway push: an older pod would push
the ciphertext as it is.
"""

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS

from agentcc.services.org_config_secrets import (
    BACKFILL_BATCH_SIZE,
    encrypt_stored_org_config_secrets,
)


class Command(BaseCommand):
    help = (
        "Count org-config secrets stored in clear in any config version "
        "(active, inactive or soft-deleted). Dry run by default; --apply "
        "encrypts them as the config writer does."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Encrypt the secrets found.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=BACKFILL_BATCH_SIZE,
            help="Rows read, and with --apply locked and rewritten, per transaction.",
        )
        parser.add_argument(
            "--database",
            default=DEFAULT_DB_ALIAS,
            help="Django database alias (default: default).",
        )

    def handle(self, *args, **options):
        batch_size = options["batch_size"]
        if batch_size < 1:
            raise CommandError("--batch-size must be at least 1")
        using = options["database"] or DEFAULT_DB_ALIAS
        pending = encrypt_stored_org_config_secrets(
            using=using, batch_size=batch_size, dry_run=True
        )
        if not options["apply"]:
            self.stdout.write(
                json.dumps({"mode": "dry_run", **pending}, sort_keys=True)
            )
            return
        if pending["values_encrypted"] == 0:
            # Nothing in clear: no key is needed and nothing is written.
            self.stdout.write(json.dumps({"mode": "apply", **pending}, sort_keys=True))
            return

        from model_hub.utils.credential_encryption import (
            has_persistent_encryption_key,
        )

        if not has_persistent_encryption_key():
            raise CommandError(
                "INTEGRATION_ENCRYPTION_KEY is missing, invalid or ephemeral, so "
                "nothing was encrypted. Set a persistent, valid key and re-run."
            )
        counts = encrypt_stored_org_config_secrets(using=using, batch_size=batch_size)
        self.stdout.write(json.dumps({"mode": "apply", **counts}, sort_keys=True))
