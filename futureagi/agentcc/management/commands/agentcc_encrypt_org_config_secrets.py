"""Report, and with --apply encrypt, org-config secrets stored in clear.

The config writer stores the cache, a2a, audit and alerting secrets of every
version it saves encrypted, but a version saved before it did (and every
inactive or soft-deleted version, which is never saved again) keeps them in
clear. This command finds them in every version of every org and, with
--apply, encrypts them as the writer would
(``org_config_secrets.encrypt_stored_org_config_secrets``).

    python manage.py agentcc_encrypt_org_config_secrets [--apply]
        [--batch-size N] [--database ALIAS]

Dry run by default. Prints one JSON line of counts, never a value. Running
--apply again changes nothing.

Nothing runs this for you, and it cannot be undone by a rollback: a release
that does not decrypt these secrets in the gateway push and bulk sync sends
the ciphertext to the gateway, and the caches, A2A agents, audit sinks and
alert channels that use them stop working. Run --apply only once every pod
runs a release that has this command, and you will not go back to an earlier
one.

--apply replaces the clear values, so from then on they can be read only with
the integration encryption keys. To rotate those keys, keep the old one
configured until ``integrations_reencrypt`` from this release or a later one
reports 0 remaining and 0 undecryptable (it checks the ``agentcc_org_config``
columns; an earlier release's does not, and says nothing about them). A secret
still under a removed key is lost and must be entered again.

A save from the gateway console still stores a new secret in clear; run it
again to encrypt those.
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
            help=(
                "Encrypt the secrets found. They can then be read only with the "
                "integration encryption keys: before removing an old key, run "
                "integrations_reencrypt until it reports 0 remaining and 0 "
                "undecryptable."
            ),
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
