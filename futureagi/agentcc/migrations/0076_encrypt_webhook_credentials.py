"""M2: resumable all-row encryption, then complete verification; NO clearing.

Fence/drain all old readers and writers before M1 and keep the fence through M3.
Rollback is the reviewed pre-upgrade backup, never plaintext reconstruction.

Every stored value is bound to its webhook's address, and an empty address
cannot be bound. So before the first batch, a webhook with no address that is
not converted yet gets the reserved address ``MISSING_ADDRESS`` (``.invalid``
never resolves, so nothing is ever delivered to it) and is turned off; its
values are then converted like any other row. When its owner sets the real
address, the webhook settings ask for every non-empty header and secret value
again, as for any change of address. A count line says how many there were.
"""

from django.db import migrations, transaction
from django.db.migrations.exceptions import IrreversibleError

from agentcc.migrations import _integration_key_guard as key_guard
from agentcc.migrations import _webhook_credentials_v1 as storage
from tfc.migration_database import executor_alias_scope

# RFC 2606 reserves .invalid: this address never resolves.
MISSING_ADDRESS = "https://webhook-address-missing.invalid/"

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_organization",
        "postgres:agentcc_webhook",
    ],
    "mitigation": (
        "Reads every agentcc_webhook row (id, organization_id, url, headers, secret and "
        "the three storage columns) and checks each batch's organization ids exist in "
        "accounts_organization. Writes encrypted_headers, encrypted_secret and "
        "credential_storage_version 1 on rows still to convert; first, a row with an empty "
        "url and no storage columns gets url https://webhook-address-missing.invalid/ "
        "(does not resolve) and is_active false, with only a count printed. headers and "
        "secret are not changed. Each new value is decrypted and matched with the legacy "
        "value before the row's UPDATE, a second pass verifies every row, and an ORM, "
        "raw-count or rows-seen disagreement refuses. Key: with INTEGRATION_ENCRYPTION_KEY "
        "unset, malformed or flagged ephemeral and a row left to convert, it refuses "
        "before any row changes (0076_encrypt_webhook_credentials.py:111, before the "
        "address pass at :118). Lock and duration: atomic=False; primary-key batches of "
        "250, each SELECT ... FOR UPDATE and committed on its own: row locks plus ordinary "
        "table locks, no ACCESS EXCLUSIVE. Time grows with rows and value size: an encrypt "
        "and two verification passes. A stop partway leaves earlier address and conversion "
        "batches committed and all plaintext in place; a re-run with the same key verifies "
        "converted rows without rewriting and converts the rest. Reverse refuses "
        "(IrreversibleError). Removal: none here; 0077 drops headers and secret only after "
        "every row reads back, or rolls back whole "
        "(0077_remove_webhook_plaintext.py:54-62). Operator: scale every app and worker "
        "process to 0 before the upgrade (on Helm, before helm upgrade, as its bootstrap "
        "hook migrates with old pods live) and keep them at 0 while 0075 to 0077 run; keep "
        "the pre-upgrade backup with the INTEGRATION_ENCRYPTION_KEY it was taken under; "
        "set the same key in the migrate job and every app and worker pod: a key that "
        "differs between them is not detected; the operator checks it. FA migration "
        "qualification 1a8beb6e / 885675df: synthetic rows only."
    ),
    "reviewer": "fi-security (AI review session)",
    "review": "release/security/reviews/FA-H-PR14-3-MIGRATION-SAFETY-REVIEW-r1-FISEC.json#sha256=e2d30b0a8ef64bbff72730826cbf26b9991d2896bbc32482e2ebf3a971e49452",
    "large_volume_rehearsal": False,
    "rehearsal_reference": "pending OME-533 staging rehearsal",
}


def _not_converted(row):
    return all(getattr(row, name) is None for name in storage.STORAGE_FIELDS)


def give_missing_addresses(apps, connection):
    """The reserved address and is_active false for each row with an empty
    url and no storage columns, in locked primary-key batches. Returns how
    many rows changed."""
    using = connection.alias
    rows = apps.get_model("prism", "AgentccWebhook")._base_manager.using(using)
    candidates = rows.filter(
        url="",
        encrypted_headers__isnull=True,
        encrypted_secret__isnull=True,
        credential_storage_version__isnull=True,
    )
    last_pk = None
    given = 0
    while True:
        with transaction.atomic(using=using):
            batch = candidates.order_by("pk")
            if last_pk is not None:
                batch = batch.filter(pk__gt=last_pk)
            batch = list(batch.select_for_update()[: storage.BATCH_SIZE])
            if not batch:
                break
            for row in batch:
                if type(row.url) is not str or row.url or not _not_converted(row):
                    continue
                changed = rows.filter(pk=row.pk).update(
                    url=MISSING_ADDRESS, is_active=False
                )
                if changed != 1:
                    raise ValueError(storage.REFUSAL)
                given += 1
            last_pk = batch[-1].pk
    return given


def forwards(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        # Before the first batch: a row not converted yet would be encrypted.
        webhooks = apps.get_model("prism", "AgentccWebhook")._base_manager.using(
            schema_editor.connection.alias
        )
        key_guard.require_stable_key(
            lambda: webhooks.filter(
                encrypted_headers__isnull=True,
                encrypted_secret__isnull=True,
                credential_storage_version__isnull=True,
            ).exists()
        )
        given = storage.closed_call(
            give_missing_addresses, apps, schema_editor.connection
        )
        if given:
            # A count only: no ids, addresses or values.
            webhooks_had = f"{given} webhook{'' if given == 1 else 's'} had"
            print(
                f"Webhook credential migration: {webhooks_had} no address: each "
                f"now has the address {MISSING_ADDRESS} and is turned off; set its "
                "address, and enter its secret and header values again, in the "
                "webhook settings"
            )
        storage.closed_call(storage.convert, apps, schema_editor.connection)


def backwards(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        raise IrreversibleError(storage.ROLLBACK)


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("prism", "0075_webhook_credential_columns")]
    operations = [migrations.RunPython(forwards, backwards, atomic=False)]
