"""M1: additive expansion inside ONE fenced release; never serve this state."""

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

from agentcc.migrations import _webhook_credentials_v1 as storage
from tfc.migration_database import executor_alias_scope

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:agentcc_webhook",
    ],
    "mitigation": (
        "Reads: agentcc_webhook counts only: an ORM count and a raw SELECT COUNT(*), "
        "refusing if they differ, and one count per new column. Writes: no row; adds the "
        "nullable columns encrypted_headers, encrypted_secret and "
        "credential_storage_version. Reads no secret and uses no key. Lock and duration: "
        "one transaction; ADD COLUMN takes ACCESS EXCLUSIVE on agentcc_webhook through "
        "commit, so its reads and writes wait. No row is rewritten, but the CHECK Django "
        "adds for the positive integer column and the five counts each read the table "
        "under that lock, so time grows with rows (one per webhook endpoint, all "
        "organizations). Removal: none here. 0077 drops headers and secret only after "
        "verify_before_remove (0077_remove_webhook_plaintext.py:54-62) has decrypted "
        "both values of every row and matched them with the legacy values (active "
        "headers as their normalized header map, preserved values exactly; "
        "_webhook_credentials_v1.py:110-134, 243-245); one failing row aborts the whole "
        "atomic migration, so no column is dropped. Reverse refuses (IrreversibleError) "
        "before any column could be dropped. Operator: scale every app and worker "
        "process to 0 before the upgrade (on Helm, before helm upgrade, as its bootstrap "
        "hook migrates with old pods live) and keep them at 0 while 0075 to 0077 run; "
        "keep the pre-upgrade backup with the INTEGRATION_ENCRYPTION_KEY it was taken "
        "under; set the same key in the migrate job and every app and worker pod: a key "
        "that differs between them is not detected; the operator checks it. FA migration "
        "qualification 1a8beb6e / 885675df: synthetic rows only."
    ),
    "reviewer": "fi-security (AI review session)",
    "review": "release/security/reviews/FA-H-PR14-3-MIGRATION-SAFETY-REVIEW-r1-FISEC.json#sha256=e2d30b0a8ef64bbff72730826cbf26b9991d2896bbc32482e2ebf3a971e49452",
    "large_volume_rehearsal": False,
    "rehearsal_reference": "pending OME-533 staging rehearsal",
}


def forwards(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        storage.closed_call(storage.expansion_check, apps, schema_editor.connection)


def backwards(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        # M2 may have committed batches without being recorded applied. Refuse
        # BEFORE AddField reversal could discard that retained ciphertext.
        raise IrreversibleError(storage.ROLLBACK)


class Migration(migrations.Migration):
    dependencies = [("prism", "0074_api_key_provisioning_state")]
    operations = [
        migrations.AddField(
            "agentccwebhook",
            "encrypted_headers",
            models.BinaryField(null=True, editable=False),
        ),
        migrations.AddField(
            "agentccwebhook",
            "encrypted_secret",
            models.BinaryField(null=True, editable=False),
        ),
        migrations.AddField(
            "agentccwebhook",
            "credential_storage_version",
            models.PositiveSmallIntegerField(null=True, editable=False),
        ),
        migrations.RunPython(forwards, backwards),
    ]
