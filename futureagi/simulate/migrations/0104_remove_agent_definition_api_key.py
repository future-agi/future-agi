from django.db import migrations
from tfc.migration_bridge import SkipDatabaseIfLegacyApplied
from tfc.migration_database import executor_alias_scope

from simulate.migrations._agent_key_guard import key_problem
from simulate.services.agent_api_key_storage import decrypt_api_key

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:simulate_agent_definition"],
    "mitigation": (
        "Reads INTEGRATION_ENCRYPTION_KEY first, then whether any simulate_agent_definition "
        "row, soft-deleted included, has a non-empty api_key (one exists() query, no value "
        "returned), then decrypts every non-empty encrypted_api_key in primary-key chunks "
        "of 250; then drops api_key. Writes no row. Refusal: require_empty_api_key_column "
        "(0104_remove_agent_definition_api_key.py:71-102) checks the key before the lock "
        "and any row (_agent_key_guard.py:19-31): unset, made up for this process or not a "
        "Fernet key, it stops. A leftover api_key stops it with: 'An agent definition still "
        "has an API key that is not stored encrypted. Stop every process of the old "
        "version, restore the database from the backup taken before this upgrade, and run "
        "the upgrade again.' A row that does not decrypt stops it, naming no value: restore "
        "the backup with its key, or fix the key or data. Each refusal comes before the "
        "drop and changes nothing. Lock and duration: on PostgreSQL, after the key check, "
        "one transaction runs LOCK TABLE simulate_agent_definition IN SHARE ROW EXCLUSIVE "
        "MODE, so writes wait through the check, the decrypt pass and the drop or refusal; "
        "the drop then waits for open readers to take ACCESS EXCLUSIVE and rewrites no row. "
        "A lock_timeout on the connection fails a longer wait with nothing changed. Other "
        "databases skip the lock. Reverse re-creates api_key empty. An install that "
        "recorded simulate.0102_remove_agent_definition_api_key skips both steps "
        "(SkipDatabaseIfLegacyApplied). Operator: scale every app and worker process to 0 "
        "before the upgrade (on Helm, before helm upgrade, as its bootstrap hook migrates "
        "with old pods live) and keep them at 0 while 0102 to 0104 run; keep the "
        "pre-upgrade backup with the INTEGRATION_ENCRYPTION_KEY it was taken under; set the "
        "same key in the migrate job and every app and worker pod: only the job's key is "
        "verified, and a key that differs between them is not detected; the operator checks "
        "it. FA migration qualification 1a8beb6e / 885675df: synthetic rows only."
    ),
    "reviewer": "fi-security (AI review session)",
    "review": "release/security/reviews/FA-H-PR14-3-MIGRATION-SAFETY-REVIEW-r1-FISEC.json#sha256=e2d30b0a8ef64bbff72730826cbf26b9991d2896bbc32482e2ebf3a971e49452",
    "large_volume_rehearsal": False,
    "rehearsal_reference": "pending OME-533 staging rehearsal",
}

# Rows read per chunk by the decrypt pass.
CHUNK_SIZE = 250

KEY_REFUSAL = (
    "INTEGRATION_ENCRYPTION_KEY {problem}. "
    "simulate.0104_remove_agent_definition_api_key decrypts every stored agent API "
    "key with it before it drops the api_key column, so it changed nothing. Set the "
    "stable key that encrypted them and run the upgrade again; if that key is lost, "
    "restore the database from the backup taken before this upgrade, with the key "
    "it was encrypted with, fix the key or the data, and run the upgrade again."
)

LEFTOVER_KEY_REFUSAL = (
    "An agent definition still has an API key that is not stored encrypted. Stop "
    "every process of the old version, restore the database from the backup taken "
    "before this upgrade, and run the upgrade again."
)

UNREADABLE_REFUSAL = (
    "An agent definition's stored API key does not decrypt with this deployment's "
    "INTEGRATION_ENCRYPTION_KEY, so simulate.0104_remove_agent_definition_api_key "
    "did not drop the api_key column and changed nothing. Restore the database from "
    "the backup taken before this upgrade, with the key it was encrypted with, fix "
    "the key or the data, and run the upgrade again."
)


def require_empty_api_key_column(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        # The key first, before the lock and before any row is read (as 0103);
        # entering the alias scope reads nothing.
        problem = key_problem()
        if problem is not None:
            raise ValueError(KEY_REFUSAL.format(problem=problem))
        using = schema_editor.connection.alias
        agent = apps.get_model("simulate", "AgentDefinition")
        if schema_editor.connection.vendor == "postgresql":
            # Writes wait from here until the migration's transaction ends.
            schema_editor.execute(
                "LOCK TABLE %s IN SHARE ROW EXCLUSIVE MODE"
                % schema_editor.quote_name(agent._meta.db_table)
            )
        rows = agent._base_manager.using(using)
        if rows.exclude(api_key__isnull=True).exclude(api_key="").exists():
            raise ValueError(LEFTOVER_KEY_REFUSAL)
        # Every stored key must decrypt with this key before the drop: one that
        # does not would be the only copy left once 0103's plaintext is gone.
        stored = (
            rows.exclude(encrypted_api_key__isnull=True)
            .exclude(encrypted_api_key="")
            .order_by("pk")
            .values_list("encrypted_api_key", flat=True)
        )
        for encrypted in stored.iterator(chunk_size=CHUNK_SIZE):
            try:
                decrypt_api_key(encrypted)
            except Exception:
                # Value-free: neither the row, its ciphertext nor the error.
                raise ValueError(UNREADABLE_REFUSAL) from None


class Migration(migrations.Migration):
    dependencies = [
        ('simulate', '0103_encrypt_agent_definition_api_key'),
    ]
    # c2.5 recorded this as simulate.0102_remove_agent_definition_api_key.
    operations = [SkipDatabaseIfLegacyApplied(legacy=('simulate', '0102_remove_agent_definition_api_key'), operations=[
        migrations.RunPython(require_empty_api_key_column, migrations.RunPython.noop),
        migrations.RemoveField(model_name="agentdefinition", name="api_key"),
    ])]
