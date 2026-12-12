import json
import os

from django.conf import settings
from django.db import migrations

from tracer.models.external_eval_config import ExternalEvalConfig

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:tracer_external_eval_config"],
    "mitigation": (
        "Scans tracer_external_eval_config in id-ordered batches of 500 with "
        "atomic=False so each row update takes only a brief row lock. Scrubs "
        "secret credential keys on completed/failed rows and encrypts legacy "
        "plaintext secrets on active rows via ExternalEvalConfig.encrypt_credentials, "
        "skipping rows that are already scrubbed or encrypted so re-runs are "
        "idempotent no-ops. Reverse is a no-op so rollback never re-exposes secrets."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/9649#discussion_r4897462813",
    "large_volume_rehearsal": True,
}

TERMINAL_STATUSES = ("completed", "failed")


def _is_ephemeral_encryption_key() -> bool:
    explicit = getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", None)
    if explicit is not None:
        return bool(explicit)
    if getattr(settings, "TESTING", False):
        return False
    env_type = (
        str(getattr(settings, "ENV_TYPE", os.environ.get("ENV_TYPE", "local")))
        .strip()
        .lower()
    )
    has_persistent_key = bool(
        os.environ.get("INTEGRATION_ENCRYPTION_KEY", "").strip()
        or os.environ.get("INTEGRATION_ENCRYPTION_KEYS", "").strip()
    )
    return env_type == "local" and not has_persistent_key


def encrypt_and_scrub_external_eval_credentials(apps, schema_editor):
    """Scrub secrets on completed/failed rows and encrypt plaintext secrets on active rows.

    When running locally with an ephemeral per-process encryption key, active rows are
    kept as legacy plaintext so they remain readable across restarts; terminal rows are
    still scrubbed.
    """
    connection = schema_editor.connection
    ephemeral_key = _is_ephemeral_encryption_key()
    with connection.cursor() as read_cursor, connection.cursor() as write_cursor:
        read_cursor.execute(
            "SELECT id, status, credentials FROM tracer_external_eval_config ORDER BY id"
        )
        while True:
            batch = read_cursor.fetchmany(500)
            if not batch:
                break
            for row_id, status, raw_creds in batch:
                if isinstance(raw_creds, str):
                    try:
                        creds = json.loads(raw_creds)
                    except ValueError:
                        continue
                else:
                    creds = raw_creds
                if not isinstance(creds, dict) or not creds:
                    continue
                if status in TERMINAL_STATUSES:
                    updated = ExternalEvalConfig.scrub_credentials(creds)
                elif ephemeral_key:
                    continue
                else:
                    updated = ExternalEvalConfig.encrypt_credentials(creds)
                if updated != creds:
                    write_cursor.execute(
                        "UPDATE tracer_external_eval_config SET credentials = %s WHERE id = %s",
                        [json.dumps(updated), row_id],
                    )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("tracer", "0153_encrypt_monitor_webhook_urls"),
    ]

    operations = [
        migrations.RunPython(
            encrypt_and_scrub_external_eval_credentials,
            migrations.RunPython.noop,
        ),
    ]
