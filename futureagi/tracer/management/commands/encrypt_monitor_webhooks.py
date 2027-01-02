"""Backfill legacy plaintext monitor delivery credentials with Fernet encryption."""

from django.core.management.base import BaseCommand

from tracer.models.monitor import backfill_encrypted_monitor_webhooks


class Command(BaseCommand):
    help = (
        "Encrypt any legacy plaintext slack_webhook_url, webhook_url, "
        "pagerduty_routing_key, and dynatrace_api_token values on UserAlertMonitor."
    )

    def handle(self, *args, **options):
        updated = backfill_encrypted_monitor_webhooks()
        self.stdout.write(f"Encrypted delivery credentials on {updated} monitor(s).")
