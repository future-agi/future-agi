"""Backfill legacy plaintext monitor webhook URLs with Fernet encryption."""

from django.core.management.base import BaseCommand
from django.db import connection

from tracer.models.monitor import (
    ENCRYPTED_DELIVERY_PREFIX,
    UserAlertMonitor,
    encrypt_delivery_value,
)


class Command(BaseCommand):
    help = "Encrypt any legacy plaintext slack_webhook_url and webhook_url values on UserAlertMonitor."

    def handle(self, *args, **options):
        updated = 0
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, slack_webhook_url, webhook_url FROM tracer_useralertmonitor "
                "WHERE slack_webhook_url IS NOT NULL OR webhook_url IS NOT NULL"
            )
            rows = cursor.fetchall()

        for pk, raw_slack, raw_hook in rows:
            updates = {}
            for field_name, val in (
                ("slack_webhook_url", raw_slack),
                ("webhook_url", raw_hook),
            ):
                if val and not str(val).startswith(ENCRYPTED_DELIVERY_PREFIX):
                    encrypted = encrypt_delivery_value(str(val))
                    if encrypted != val:
                        updates[field_name] = encrypted
            if updates:
                UserAlertMonitor.no_workspace_objects.filter(pk=pk).update(**updates)
                updated += 1

        self.stdout.write(f"Encrypted webhook URLs on {updated} monitor(s).")
