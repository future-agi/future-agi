"""Fenced release only: stop ALL old writers before running M1 -> M2 -> M3.

Bounded transactions permit resume after a failed batch. Never decrypt data back
into the old column on reverse; recovery is the reviewed pre-upgrade backup.
"""

from django.conf import settings
from django.db import migrations, transaction
from django.db.migrations.exceptions import IrreversibleError

from integrations.services.credentials import CredentialManager
from simulate.services.agent_api_key_storage import decrypt_api_key, encrypt_api_key
from tfc.migration_database import executor_alias_scope
from tfc.migration_bridge import SkipDatabaseIfLegacyApplied

BATCH_SIZE = 250

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:simulate_agent_definition"],
    "mitigation": (
        "Reads every simulate_agent_definition row's api_key and encrypted_api_key, "
        "soft-deleted rows included; writes encrypted_api_key and sets api_key NULL. "
        "Key: when the forward step runs it refuses before any row changes, even on an "
        "empty table, if INTEGRATION_ENCRYPTION_KEY is unset, malformed or flagged "
        "ephemeral (0103_encrypt_agent_definition_api_key.py:59-68). Read-back: before "
        "clearing a non-empty api_key it decrypts the new ciphertext and requires an "
        "exact match, and an existing ciphertext is decrypted to authenticate it and "
        "must match any non-empty api_key (:94-104; agent_api_key_storage.py:39-40); a "
        "failed check stops the run and rolls back that batch. A final pass (:109-112) "
        "refuses if any api_key is not NULL or a non-empty ciphertext does not decrypt; "
        "it runs after the batches committed and undoes none. 0104 then checks the key, "
        "refuses leftover plaintext and decrypts every stored ciphertext before its "
        "drop. Lock and duration: atomic=False; primary-key batches of 250, each SELECT "
        "FOR UPDATE and committed on its own: row locks plus ordinary table locks, no "
        "explicit or ACCESS EXCLUSIVE lock; time grows with rows. Because each batch "
        "commits, a stop partway leaves earlier batches with api_key cleared; a re-run "
        "verifies them and continues. Reverse does not write plaintext back and refuses "
        "while any encrypted value exists; recovery is the pre-upgrade backup with its "
        "key. An install that recorded simulate.0101_encrypt_agent_definition_api_key "
        "skips this step (SkipDatabaseIfLegacyApplied). Operator: scale every app and "
        "worker process to 0 before the upgrade (on Helm, before helm upgrade, as its "
        "bootstrap hook migrates with old pods live) and keep them at 0 while 0102 to "
        "0104 run; keep the pre-upgrade backup with the INTEGRATION_ENCRYPTION_KEY it "
        "was taken under; set the same key in the migrate job and every app and worker "
        "pod: a key that differs between them is not detected; the operator checks it. "
        "FA migration qualification 1a8beb6e / 885675df: synthetic rows only."
    ),
    "reviewer": "fi-security (AI review session)",
    "review": "release/security/reviews/FA-H-PR14-3-MIGRATION-SAFETY-REVIEW-r1-FISEC.json#sha256=e2d30b0a8ef64bbff72730826cbf26b9991d2896bbc32482e2ebf3a971e49452",
    "large_volume_rehearsal": False,
    "rehearsal_reference": "pending OME-533 staging rehearsal",
}


def forwards(apps, schema_editor):
    # Frozen preflight, including empty/replayed tables: no committed batch may
    # clear plaintext using a process-local key that will die on restart.
    try:
        if getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", False):
            raise ValueError
        CredentialManager._get_fernet()
    except Exception:
        raise ValueError(
            "Agent credential migration requires a valid persistent "
            "INTEGRATION_ENCRYPTION_KEY shared by all processes and restarts; "
            "configure it before retrying (not an ephemeral key)"
        ) from None
    with executor_alias_scope(schema_editor):
        using = schema_editor.connection.alias
        agent = apps.get_model("simulate", "AgentDefinition")
        rows = agent._base_manager.using(using)
        last_pk = None
        cleared_count = 0
        while True:
            with transaction.atomic(using=using):
                batch = rows.order_by("pk")
                if last_pk is not None:
                    batch = batch.filter(pk__gt=last_pk)
                batch = list(batch.select_for_update()[:BATCH_SIZE])
                if not batch:
                    break
                for row in batch:
                    legacy = row.api_key
                    encrypted = row.encrypted_api_key
                    if encrypted:
                        clear = decrypt_api_key(encrypted)
                        if legacy not in (None, "") and legacy != clear:
                            raise ValueError("Agent credential migration conflict")
                    elif legacy not in (None, ""):
                        encrypted = encrypt_api_key(legacy)
                    else:
                        encrypted = None
                    # Authenticate before clearing; exact raw strings, no strip,
                    # base64 decode, prefix trust, or ProviderCredentials writes.
                    if encrypted:
                        clear = decrypt_api_key(encrypted)
                        if legacy not in (None, "") and clear != legacy:
                            raise ValueError("Agent credential migration conflict")
                    if legacy is not None or encrypted != row.encrypted_api_key:
                        rows.filter(pk=row.pk).update(
                            encrypted_api_key=encrypted, api_key=None
                        )
                        cleared_count += 1
                last_pk = batch[-1].pk
        # Full unfiltered verification, still alias-bound and memory-bounded.
        # The release fence forbids old writers inserting behind the PK cursor.
        verified_count = 0
        for row in rows.order_by("pk").iterator(chunk_size=BATCH_SIZE):
            if row.api_key is not None:
                raise ValueError("Agent credential migration incomplete")
            decrypt_api_key(row.encrypted_api_key)
            verified_count += 1
        print(
            f"Agent credential migration: verified {verified_count} rows; "
            f"cleared {cleared_count} legacy values"
        )


def backwards(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        using = schema_editor.connection.alias
        agent = apps.get_model("simulate", "AgentDefinition")
        if (
            agent._base_manager.using(using)
            .exclude(encrypted_api_key__isnull=True)
            .exclude(encrypted_api_key="")
            .exists()
        ):
            raise IrreversibleError(
                "Cannot remove encrypted agent credentials; use reviewed backup recovery"
            )


class Migration(migrations.Migration):
    atomic = False
    dependencies = [
        ('simulate', '0102_agent_definition_encrypted_api_key'),
    ]
    # c2.5 recorded this as simulate.0101_encrypt_agent_definition_api_key.
    operations = [SkipDatabaseIfLegacyApplied(legacy=('simulate', '0101_encrypt_agent_definition_api_key'), operations=[migrations.RunPython(forwards, backwards, atomic=False)])]
