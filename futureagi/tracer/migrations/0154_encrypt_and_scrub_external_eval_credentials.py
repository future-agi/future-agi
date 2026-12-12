import json

from django.db import migrations

from tracer.models.external_eval_config import ExternalEvalConfig

TERMINAL_STATUSES = ("completed", "failed")


def encrypt_and_scrub_external_eval_credentials(apps, schema_editor):
    """Scrub secrets on completed/failed rows and encrypt plaintext secrets on active rows."""
    connection = schema_editor.connection
    with connection.cursor() as read_cursor, connection.cursor() as write_cursor:
        read_cursor.execute(
            "SELECT id, status, credentials FROM tracer_external_eval_config"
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
                else:
                    updated = ExternalEvalConfig.encrypt_credentials(creds)
                if updated != creds:
                    write_cursor.execute(
                        "UPDATE tracer_external_eval_config SET credentials = %s WHERE id = %s",
                        [json.dumps(updated), row_id],
                    )


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0153_encrypt_monitor_webhook_urls"),
    ]

    operations = [
        migrations.RunPython(
            encrypt_and_scrub_external_eval_credentials,
            migrations.RunPython.noop,
        ),
    ]
