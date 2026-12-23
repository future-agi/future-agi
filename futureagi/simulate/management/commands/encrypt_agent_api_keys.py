"""Encrypt agent provider keys still stored as plaintext.

Usage:
    python manage.py encrypt_agent_api_keys [--dry-run] [--batch-size N]

Run it after every process runs the build that added encrypted storage for
``AgentDefinition.api_key`` (migration 0175): that build reads both ciphertext
and plaintext, an older one reads only plaintext. Safe to run again: rows that
already hold ciphertext, are empty or are null are left alone, and on an empty
table it does nothing.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from simulate.models import AgentDefinition
from simulate.models.fields import (
    ENCRYPTED_PREFIX,
    decrypt_stored_token,
    encrypt_stored_token,
)
from simulate.services.agent_api_key_storage import require_persistent_key


def _plaintext_rows():
    # The startswith/exact lookups compare the stored text: lookups on the
    # encrypted field are never encrypted, so legacy plaintext is matched as is.
    return (
        AgentDefinition._base_manager.using("default")
        .filter(api_key__isnull=False)
        .exclude(Q(api_key="") | Q(api_key__startswith=ENCRYPTED_PREFIX))
    )


def encrypt_agent_api_keys(
    *, batch_size: int = 500, dry_run: bool = False
) -> dict[str, int]:
    """Encrypt every plaintext ``api_key``; return the counts.

    Each row is encrypted, decrypted back and compared before it is written,
    and written only while it still holds the plaintext that was read, so a
    key changed by a request in between is never overwritten.
    """
    counts = {"found": 0, "encrypted": 0, "changed_since_read": 0}
    rows = _plaintext_rows().order_by("pk").values_list("pk", "api_key")
    for pk, plaintext in rows.iterator(chunk_size=batch_size):
        counts["found"] += 1
        if dry_run:
            continue
        ciphertext = encrypt_stored_token(plaintext)
        if (
            not isinstance(ciphertext, str)
            or not ciphertext.startswith(ENCRYPTED_PREFIX)
            or decrypt_stored_token(ciphertext) != plaintext
        ):
            raise CommandError(
                f"Agent {pk}: the key did not decrypt back to the stored value; "
                "nothing more was written. Check INTEGRATION_ENCRYPTION_KEY."
            )
        written = (
            AgentDefinition._base_manager.using("default")
            .filter(pk=pk, api_key=plaintext)
            .update(api_key=ciphertext)
        )
        if written:
            counts["encrypted"] += 1
        else:
            counts["changed_since_read"] += 1
    return counts


class Command(BaseCommand):
    help = (
        "Encrypt agent provider API keys still stored as plaintext. "
        "Idempotent; run after every process is on the encrypting build."
    )

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=500)
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count the plaintext keys and change nothing.",
        )

    def handle(self, *args, **options):
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be at least 1")
        try:
            if not options["dry_run"]:
                # A key made up for this process decrypts back here and in no
                # other process: every agent key would be lost when it exits.
                require_persistent_key()
            counts = encrypt_agent_api_keys(
                batch_size=options["batch_size"], dry_run=options["dry_run"]
            )
        except ValueError as exc:
            # Raised when the key is missing, unusable or made up for this
            # process; never print the value being encrypted.
            raise CommandError(f"Cannot encrypt agent API keys: {exc}") from exc
        self.stdout.write(json.dumps({"dry_run": options["dry_run"], **counts}))
