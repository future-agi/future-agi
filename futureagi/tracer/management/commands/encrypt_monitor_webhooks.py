"""Backfill legacy plaintext monitor webhook URLs with Fernet encryption."""

from django.core.management.base import BaseCommand

from tracer.models.monitor import backfill_encrypted_monitor_webhooks


class Command(BaseCommand):
    help = "Encrypt any legacy plaintext slack_webhook_url and webhook_url values on UserAlertMonitor."

    def handle(self, *args, **options):
        updated = backfill_encrypted_monitor_webhooks()
        self.stdout.write(f"Encrypted webhook URLs on {updated} monitor(s).")
