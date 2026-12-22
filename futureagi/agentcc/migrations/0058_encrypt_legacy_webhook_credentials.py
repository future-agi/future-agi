"""Encrypt webhook credentials saved before encrypted storage.

A webhook saved before 0050 keeps its headers and signing secret only in the
clear ``headers`` and ``secret`` columns. This gives each such row its
encrypted copy and storage version 1 (see
``agentcc.services.webhook_credential_backfill``). The clear columns are left
as they are here; a later migration blanks and drops them once every row reads
from the encrypted columns.

Reverse is a no-op: the clear values are untouched, and the previous release
already reads version 1 rows from the encrypted columns.
"""

from django.db import migrations

# PENDING REVIEW: reviewer and review are filled in from the PR's review
# discussion; the update-safety gate refuses this file until they are.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:agentcc_webhook",
    ],
    "mitigation": (
        "Non-atomic RunPython over agentcc_webhook in primary-key pages of 250, each "
        "page SELECT ... FOR UPDATE and committed on its own: row locks only, no table "
        "lock, no long transaction. Only rows still in the pre-encryption state "
        "(credential_storage_version 0 and both encrypted columns empty) are read; "
        "each gets encrypted_headers, encrypted_secret and credential_storage_version 1 "
        "by a single-row UPDATE that re-checks that state, so a row a live request "
        "converted meanwhile is left alone. Each value is decrypted and compared before "
        "the write. headers and secret are not changed. With no stable "
        "INTEGRATION_ENCRYPTION_KEY (unset, made up for the process, malformed) nothing "
        "is written and the rows keep reading from the clear columns. Rows with an empty "
        "url are skipped. Output is counts only. A rerun changes nothing. Reverse is a "
        "no-op; the previous release reads version 1 rows. Rehearsed on 20,000 "
        "synthetic rows: 49 s, rerun 0.02 s."
    ),
    "reviewer": "PENDING",
    "review": "PENDING",
    "large_volume_rehearsal": True,
}


def encrypt_legacy_webhook_credentials(apps, schema_editor):
    from agentcc.services.webhook_credential_backfill import (
        encrypt_legacy_webhook_credentials as backfill,
    )

    backfill(
        apps.get_model("prism", "AgentccWebhook"),
        using=schema_editor.connection.alias,
    )


class Migration(migrations.Migration):
    # Each page commits on its own, so a large table is not held in one long
    # transaction.
    atomic = False

    dependencies = [
        ("prism", "0057_agentccapikey_version_guard"),
    ]

    operations = [
        migrations.RunPython(
            encrypt_legacy_webhook_credentials,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
