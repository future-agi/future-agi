import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.db import connection
from django.test import override_settings

from accounts.models.organization import Organization
from tracer.models.monitor import (
    ENCRYPTED_DELIVERY_PREFIX,
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    UserAlertMonitor,
)


@pytest.mark.django_db
def test_monitor_webhooks_encrypted_at_rest_and_migrated():
    fernet_key = Fernet.generate_key().decode("utf-8")
    org = Organization.objects.create(name="Webhook Enc Org")

    with override_settings(INTEGRATION_ENCRYPTION_KEY=fernet_key):
        slack_url = "https://hooks.slack.com/services/T000/B000/chan-alpha"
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

        # Simulate a legacy pre-fix plaintext row and run the backfill command
        legacy_slack = "https://hooks.slack.com/services/T000/B000/legacy-plain"
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE tracer_useralertmonitor SET slack_webhook_url = %s WHERE id = %s",
                [legacy_slack, str(monitor.id)],
            )

        call_command("encrypt_monitor_webhooks")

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


@pytest.mark.django_db
def test_post_migrate_automatically_encrypts_plaintext_and_preserves_ciphertext():
    from django.apps import apps
    from django.db.models.signals import post_migrate

    fernet_key = Fernet.generate_key().decode("utf-8")
    org = Organization.objects.create(name="Auto Migrate Webhook Org")

    with override_settings(INTEGRATION_ENCRYPTION_KEY=fernet_key):
        already_encrypted_monitor = UserAlertMonitor.objects.create(
            name="Already Encrypted Monitor",
            organization=org,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            slack_webhook_url="https://hooks.slack.com/services/T000/B000/already-enc",
            webhook_url="https://alerts.example.test/hook/already-enc",
        )
        legacy_monitor = UserAlertMonitor.objects.create(
            name="Legacy Plaintext Monitor",
            organization=org,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
        )

        # Capture the original enc:v1: ciphertext and inject raw plaintext on legacy row
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT slack_webhook_url, webhook_url FROM tracer_useralertmonitor WHERE id = %s",
                [str(already_encrypted_monitor.id)],
            )
            orig_slack_ct, orig_hook_ct = cursor.fetchone()
            cursor.execute(
                "UPDATE tracer_useralertmonitor SET slack_webhook_url = %s, webhook_url = %s WHERE id = %s",
                [
                    "https://slack.example.test/webhook/plain-auto",
                    "https://alerts.example.test/hook/plain-auto",
                    str(legacy_monitor.id),
                ],
            )

        tracer_app = apps.get_app_config("tracer")
        post_migrate.send(sender=tracer_app, app_config=tracer_app, using="default")

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT slack_webhook_url, webhook_url FROM tracer_useralertmonitor WHERE id = %s",
                [str(legacy_monitor.id)],
            )
            migrated_slack, migrated_hook = cursor.fetchone()
            cursor.execute(
                "SELECT slack_webhook_url, webhook_url FROM tracer_useralertmonitor WHERE id = %s",
                [str(already_encrypted_monitor.id)],
            )
            preserved_slack, preserved_hook = cursor.fetchone()

        assert migrated_slack.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert migrated_hook.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert "plain-auto" not in migrated_slack
        assert "plain-auto" not in migrated_hook

        # Already-encrypted rows are preserved byte-for-byte
        assert preserved_slack == orig_slack_ct
        assert preserved_hook == orig_hook_ct

        # ORM decrypts transparently
        reloaded_legacy = UserAlertMonitor.objects.get(pk=legacy_monitor.pk)
        assert (
            reloaded_legacy.slack_webhook_url
            == "https://slack.example.test/webhook/plain-auto"
        )
        assert (
            reloaded_legacy.webhook_url == "https://alerts.example.test/hook/plain-auto"
        )

        # Second post_migrate run is a complete idempotent no-op
        post_migrate.send(sender=tracer_app, app_config=tracer_app, using="default")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT slack_webhook_url, webhook_url FROM tracer_useralertmonitor WHERE id = %s",
                [str(legacy_monitor.id)],
            )
            second_slack, second_hook = cursor.fetchone()
        assert second_slack == migrated_slack
        assert second_hook == migrated_hook
