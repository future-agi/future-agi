"""M3: reverify ALL originals; atomically remove plaintext LAST and constrain.

Requires PostgreSQL transactional DDL and the same maintenance fence as M2.
Logical DROP does not erase historic WAL, snapshots, replicas or backups.
"""

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

from agentcc.migrations import _integration_key_guard as key_guard
from agentcc.migrations import _webhook_credentials_v1 as storage
from tfc.migration_database import executor_alias_scope

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_organization",
        "postgres:agentcc_webhook",
    ],
    "mitigation": (
        "Reads every agentcc_webhook row (id, organization_id, url, headers, secret and "
        "the three storage columns) and accounts_organization ids; writes no row. Then "
        "drops headers and secret, makes the storage columns NOT NULL, adds the checks "
        "webhook_credentials_v1 and webhook_credentials_nonempty, confirms that headers "
        "and secret are gone and the storage columns NOT NULL, and decrypts every value "
        "again. Refusal: verify_before_remove (0077_remove_webhook_plaintext.py:54-62) "
        "runs before the drop (:81). With INTEGRATION_ENCRYPTION_KEY unset, malformed or "
        "flagged ephemeral and any row present it refuses before reading a secret; "
        "otherwise verify_all (_webhook_credentials_v1.py:243-245) decrypts both values of "
        "each row and matches them with the legacy values (active headers as their "
        "normalized map, preserved values exactly; :110-134); any failing row, or an ORM, "
        "raw-count or rows-seen disagreement (:173-182, 224-225), refuses. One transaction "
        "(atomic=True, :77): a refusal at any step rolls back whole and headers and secret "
        "stay. Lock and duration: rows are selected FOR UPDATE in batches of 250 and the "
        "locks accumulate to commit; the drops, NOT NULL and checks hold ACCESS EXCLUSIVE "
        "on agentcc_webhook through commit, so its reads and writes wait; NOT NULL and the "
        "checks scan the table. Time grows with rows: two decrypts per active value, four "
        "per preserved value. Reverse refuses (IrreversibleError). A dropped column stays "
        "in older WAL, snapshots, replicas and backups. Operator: scale every app and "
        "worker process to 0 before the upgrade (on Helm, before helm upgrade, as its "
        "bootstrap hook migrates with old pods live) and keep them at 0 while 0075 to 0077 "
        "run; keep the pre-upgrade backup with the INTEGRATION_ENCRYPTION_KEY it was taken "
        "under; set the same key in the migrate job and every app and worker pod: a key "
        "that differs between them is not detected; the operator checks it. FA migration "
        "qualification 1a8beb6e / 885675df: synthetic rows only."
    ),
    "reviewer": "fi-security (AI review session)",
    "review": "release/security/reviews/FA-H-PR14-3-MIGRATION-SAFETY-REVIEW-r1-FISEC.json#sha256=e2d30b0a8ef64bbff72730826cbf26b9991d2896bbc32482e2ebf3a971e49452",
    "large_volume_rehearsal": False,
    "rehearsal_reference": "pending OME-533 staging rehearsal",
}


def verify_before_remove(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        # Before the plaintext columns are dropped: any row would leave only
        # its encrypted copy.
        webhooks = apps.get_model("prism", "AgentccWebhook")._base_manager.using(
            schema_editor.connection.alias
        )
        key_guard.require_stable_key(webhooks.exists)
        storage.closed_call(storage.verify_all, apps, schema_editor.connection)


def check_after_remove(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        storage.closed_call(storage.final_check, apps, schema_editor.connection)


def backwards(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        # Last operation runs first on reverse, before recreating plaintext.
        raise IrreversibleError(storage.ROLLBACK)


class Migration(migrations.Migration):
    atomic = True
    dependencies = [("prism", "0076_encrypt_webhook_credentials")]
    operations = [
        migrations.RunPython(verify_before_remove, backwards),
        migrations.RemoveField("agentccwebhook", "headers"),
        migrations.RemoveField("agentccwebhook", "secret"),
        migrations.AlterField(
            "agentccwebhook", "encrypted_headers", models.BinaryField(editable=False)
        ),
        migrations.AlterField(
            "agentccwebhook", "encrypted_secret", models.BinaryField(editable=False)
        ),
        migrations.AlterField(
            "agentccwebhook",
            "credential_storage_version",
            models.PositiveSmallIntegerField(editable=False),
        ),
        migrations.AddConstraint(
            "agentccwebhook",
            models.CheckConstraint(
                condition=models.Q(credential_storage_version=1),
                name="webhook_credentials_v1",
            ),
        ),
        migrations.AddConstraint(
            "agentccwebhook",
            models.CheckConstraint(
                condition=~models.Q(encrypted_headers=b"")
                & ~models.Q(encrypted_secret=b""),
                name="webhook_credentials_nonempty",
            ),
        ),
        migrations.RunPython(check_after_remove, backwards),
    ]
