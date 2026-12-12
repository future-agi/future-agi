import importlib

import pytest
from cryptography.fernet import Fernet
from django.db import connection
from django.test import override_settings

from accounts.models.organization import Organization
from tracer.models.monitor import (
    ENCRYPTED_DELIVERY_PREFIX,
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    UserAlertMonitor,
)

migration_0153 = importlib.import_module(
    "tracer.migrations.0153_encrypt_monitor_webhook_urls"
)


@pytest.mark.django_db
def test_monitor_webhooks_encrypted_at_rest_and_migrated():
    fernet_key = Fernet.generate_key().decode("utf-8")
    org = Organization.objects.create(name="Webhook Enc Org")

    with override_settings(INTEGRATION_ENCRYPTION_KEY=fernet_key):
        slack_url = "https://slack.example.test/webhook/chan-alpha"
        hook_url = "https://alerts.example.test/hook?token=demo-val"
        monitor = UserAlertMonitor.objects.create(
            name="Encrypted Webhook Monitor",
            organization=org,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            slack_webhook_url=slack_url,
            webhook_url=hook_url,
        )

        # Raw DB column holds enc:v1: ciphertext, not plaintext
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT slack_webhook_url, webhook_url FROM tracer_useralertmonitor WHERE id = %s",
                [str(monitor.id)],
            )
            raw_slack, raw_hook = cursor.fetchone()

        assert raw_slack.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert raw_hook.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert "chan-alpha" not in raw_slack
        assert "demo-val" not in raw_hook

        # ORM read decrypts transparently
        reloaded = UserAlertMonitor.objects.get(pk=monitor.pk)
        assert reloaded.slack_webhook_url == slack_url
        assert reloaded.webhook_url == hook_url

        # Simulate a legacy pre-fix plaintext row and run the data migration
        legacy_slack = "https://slack.example.test/webhook/legacy-plain"
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE tracer_useralertmonitor SET slack_webhook_url = %s WHERE id = %s",
                [legacy_slack, str(monitor.id)],
            )

        from django.apps import apps

        migration_0153.encrypt_existing_monitor_webhooks(apps, None)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT slack_webhook_url FROM tracer_useralertmonitor WHERE id = %s",
                [str(monitor.id)],
            )
            (migrated_raw,) = cursor.fetchone()

        assert migrated_raw.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert "legacy-plain" not in migrated_raw
        reloaded = UserAlertMonitor.objects.get(pk=monitor.pk)
        assert reloaded.slack_webhook_url == legacy_slack
