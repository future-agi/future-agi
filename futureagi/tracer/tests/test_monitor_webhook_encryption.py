import pytest
from cryptography.fernet import Fernet
from django.core.exceptions import ValidationError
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


@pytest.mark.django_db
def test_encrypted_delivery_field_lookups_stay_plaintext_while_writes_encrypt():
    """ORM writes encrypt, while query lookups remain plaintext so filters work."""
    fernet_key = Fernet.generate_key().decode("utf-8")
    org = Organization.objects.create(name="Lookup Enc Org")

    with override_settings(INTEGRATION_ENCRYPTION_KEY=fernet_key):
        slack_a = "https://hooks.slack.com/services/T000/B000/lookup-a"
        slack_b = "https://hooks.slack.com/services/T000/B000/lookup-b"
        m_enc = UserAlertMonitor.objects.create(
            name="Encrypted Lookup Monitor",
            organization=org,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            slack_webhook_url=slack_a,
            webhook_url="",
        )
        m_plain = UserAlertMonitor.objects.create(
            name="Plain Lookup Monitor",
            organization=org,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            slack_webhook_url=None,
            webhook_url=None,
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE tracer_useralertmonitor SET slack_webhook_url = %s WHERE id = %s",
                [slack_b, str(m_plain.id)],
            )

        assert list(
            UserAlertMonitor.objects.filter(
                organization=org,
                slack_webhook_url__startswith=ENCRYPTED_DELIVERY_PREFIX,
            ).values_list("pk", flat=True)
        ) == [m_enc.pk]
        assert list(
            UserAlertMonitor.objects.filter(
                organization=org,
                slack_webhook_url=slack_b,
            ).values_list("pk", flat=True)
        ) == [m_plain.pk]

        # QuerySet.update, bulk_create, and bulk_update must encrypt at rest.
        UserAlertMonitor.objects.filter(pk=m_plain.pk).update(
            webhook_url="https://example.com/bulk-upd"
        )
        bulk_item = UserAlertMonitor(
            name="Bulk Enc Monitor",
            organization=org,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            slack_webhook_url="https://hooks.slack.com/services/T000/B000/bulk-c",
        )
        UserAlertMonitor.objects.bulk_create([bulk_item])
        bulk_item.webhook_url = "https://example.com/bulk-two"
        UserAlertMonitor.objects.bulk_update([bulk_item], ["webhook_url"])

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT webhook_url FROM tracer_useralertmonitor WHERE id = %s",
                [str(m_plain.id)],
            )
            assert cursor.fetchone()[0].startswith(ENCRYPTED_DELIVERY_PREFIX)
            cursor.execute(
                "SELECT slack_webhook_url, webhook_url FROM tracer_useralertmonitor WHERE id = %s",
                [str(bulk_item.id)],
            )
            b_slack, b_hook = cursor.fetchone()
            assert b_slack.startswith(ENCRYPTED_DELIVERY_PREFIX)
            assert b_hook.startswith(ENCRYPTED_DELIVERY_PREFIX)


@pytest.mark.django_db
def test_delivery_fernet_key_precedence_sequence_and_ephemeral_write_guard(monkeypatch):
    """Verify CredentialManager key precedence, invalid-key rejection, and ephemeral-key safety."""
    from integrations.services.credentials import EncryptionKeyNotConfigured
    from tracer.models.monitor import (
        backfill_encrypted_monitor_webhooks,
        decrypt_delivery_value,
        encrypt_delivery_value,
    )

    key_old = Fernet.generate_key().decode("utf-8")
    key_new = Fernet.generate_key().decode("utf-8")
    plain = "https://hooks.slack.com/services/T000/B000/rot-seq"

    # When INTEGRATION_ENCRYPTION_KEYS is a list/tuple, it retires INTEGRATION_ENCRYPTION_KEY
    # (only INTEGRATION_ENCRYPTION_PREVIOUS_KEYS stays as decryption fallback).
    with override_settings(
        INTEGRATION_ENCRYPTION_KEYS=[key_new],
        INTEGRATION_ENCRYPTION_KEY=key_old,
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS=[key_old],
    ):
        cipher_new = encrypt_delivery_value(plain)
        assert cipher_new.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert decrypt_delivery_value(cipher_new) == plain

    # Retiring key_old from PREVIOUS_KEYS proves cipher_new used key_new, not key_old.
    with override_settings(
        INTEGRATION_ENCRYPTION_KEYS=[key_new],
        INTEGRATION_ENCRYPTION_KEY=key_old,
        INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
    ):
        assert decrypt_delivery_value(cipher_new) == plain
        with override_settings(
            INTEGRATION_ENCRYPTION_KEYS=[key_old],
            INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
        ):
            # Retired key cannot decrypt cipher_new and falls back to ciphertext without crashing.
            assert decrypt_delivery_value(cipher_new) == cipher_new

    with override_settings(INTEGRATION_ENCRYPTION_KEYS=["not-a-valid-fernet-key"]):
        with pytest.raises(EncryptionKeyNotConfigured):
            encrypt_delivery_value(plain)

    # Local ephemeral install (TESTING=False, INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True)
    # keeps delivery URLs plaintext so restarts never brick monitor notifications.
    with override_settings(
        TESTING=False,
        INTEGRATION_ENCRYPTION_KEY=key_new,
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
    ):
        assert encrypt_delivery_value(plain) == plain
        assert backfill_encrypted_monitor_webhooks() == 0

    # Mute/unmute reactivation preserves an existing undecryptable enc:v1: ciphertext.
    org = Organization.objects.create(name="Undecryptable Reactivate Org")
    with override_settings(INTEGRATION_ENCRYPTION_KEY=key_old):
        mon = UserAlertMonitor.objects.create(
            name="Reactivate Enc Monitor",
            organization=org,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            slack_webhook_url=plain,
            is_mute=True,
        )
    with override_settings(INTEGRATION_ENCRYPTION_KEY=key_new):
        mon.refresh_from_db()
        assert mon.slack_webhook_url.startswith(ENCRYPTED_DELIVERY_PREFIX)
        mon.is_mute = False
        mon.clean()
        mon.save(update_fields=["is_mute"])
        assert not UserAlertMonitor.objects.get(pk=mon.pk).is_mute
        # Changing slack_webhook_url to an unrelated enc:v1: string must still be rejected.
        mon.slack_webhook_url = f"{ENCRYPTED_DELIVERY_PREFIX}tampered"
        with pytest.raises(ValidationError):
            mon.save(update_fields=["slack_webhook_url"])


@pytest.mark.django_db
def test_monitor_backfill_and_reconcile_keyset_pagination_across_batches(monkeypatch):
    """Verify SQL prefix filtering and keyset pagination process multiple batches cleanly."""
    from tfc.management.commands.reconcile_oss_upgrade_data import (
        _is_ephemeral_integration_key,
        reconcile_monitor_delivery_credentials,
    )
    from tracer.models.monitor import backfill_encrypted_monitor_webhooks

    fernet_key = Fernet.generate_key().decode("utf-8")
    org = Organization.objects.create(name="Batch Keyset Org")
    with override_settings(INTEGRATION_ENCRYPTION_KEY=fernet_key):
        monitors = [
            UserAlertMonitor.objects.create(
                name=f"Batch Monitor {idx}",
                organization=org,
                metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
                threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            )
            for idx in range(5)
        ]
        with connection.cursor() as cursor:
            for idx, mon in enumerate(monitors):
                cursor.execute(
                    "UPDATE tracer_useralertmonitor SET slack_webhook_url = %s WHERE id = %s",
                    [f"https://hooks.slack.com/services/T0/B0/m{idx}", str(mon.pk)],
                )

        # Process 5 rows in batches of 2 -> 3 iterations (2 + 2 + 1).
        assert backfill_encrypted_monitor_webhooks(batch_size=2) == 5
        assert backfill_encrypted_monitor_webhooks(batch_size=2) == 0

        # Seed plaintext webhook_url on 3 rows and test reconcile_monitor_delivery_credentials batching.
        with connection.cursor() as cursor:
            for idx, mon in enumerate(monitors[:3]):
                cursor.execute(
                    "UPDATE tracer_useralertmonitor SET webhook_url = %s WHERE id = %s",
                    [f"https://alerts.example.invalid/hook/{idx}", str(mon.pk)],
                )

        # INTEGRATION_ENCRYPTION_KEYS counts as a persistent key for reconcile helper.
        monkeypatch.setenv("ENV_TYPE", "local")
        monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
        monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEYS", fernet_key)
        with override_settings(
            TESTING=False, INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=None
        ):
            assert _is_ephemeral_integration_key() is False

        res = reconcile_monitor_delivery_credentials(batch_size=2)
        assert res == {"monitor_rows_encrypted": 3, "status": "encrypted"}
        assert reconcile_monitor_delivery_credentials(batch_size=2) == {
            "monitor_rows_encrypted": 0,
            "status": "clean",
        }


@pytest.mark.django_db
def test_monitor_pagerduty_and_dynatrace_encrypted_at_rest_and_backfilled():
    """OME-1927 AC1/AC2: pagerduty_routing_key and dynatrace_api_token hold enc:v1: ciphertext,
    pass model full_clean() as non-URL secrets, and backfill idempotently in batches."""
    from django.apps import apps
    from django.db.models.signals import post_migrate

    fernet_key = Fernet.generate_key().decode("utf-8")
    org = Organization.objects.create(name="PD DT Enc Org")

    with override_settings(INTEGRATION_ENCRYPTION_KEY=fernet_key):
        pd_key = "pd-routing-key-secret-0123456789abcdef"
        dt_token = "dt0c01.PUBLICPART.SECRETPART9876543210"
        monitor = UserAlertMonitor.objects.create(
            name="PD DT Encrypted Monitor",
            organization=org,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            pagerduty_routing_key=pd_key,
            dynatrace_environment_url="https://abc12345.live.dynatrace.com",
            dynatrace_api_token=dt_token,
        )
        # Non-URL secrets must pass Django model field validation (no URLValidator)
        monitor.clean_fields(
            exclude=[
                "organization",
                "workspace",
                "project",
                "created_by",
                "notification_emails",
            ]
        )

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pagerduty_routing_key, dynatrace_api_token "
                "FROM tracer_useralertmonitor WHERE id = %s",
                [str(monitor.id)],
            )
            raw_pd, raw_dt = cursor.fetchone()

        assert raw_pd.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert raw_dt.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert "0123456789" not in raw_pd
        assert "SECRETPART" not in raw_dt

        reloaded = UserAlertMonitor.objects.get(pk=monitor.pk)
        assert reloaded.pagerduty_routing_key == pd_key
        assert reloaded.dynatrace_api_token == dt_token

        # Simulate legacy plaintext rows for both PagerDuty and Dynatrace
        legacy = UserAlertMonitor.objects.create(
            name="Legacy PD DT Monitor",
            organization=org,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
        )
        legacy_pd = "legacy-pd-routing-key-abcdef999999"
        legacy_dt = "dt0c01.LEGACY.TOKENVALUE888888"
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE tracer_useralertmonitor "
                "SET pagerduty_routing_key = %s, dynatrace_api_token = %s "
                "WHERE id = %s",
                [legacy_pd, legacy_dt, str(legacy.id)],
            )

        tracer_app = apps.get_app_config("tracer")
        post_migrate.send(sender=tracer_app, app_config=tracer_app, using="default")

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pagerduty_routing_key, dynatrace_api_token "
                "FROM tracer_useralertmonitor WHERE id = %s",
                [str(legacy.id)],
            )
            enc_pd, enc_dt = cursor.fetchone()
            cursor.execute(
                "SELECT pagerduty_routing_key, dynatrace_api_token "
                "FROM tracer_useralertmonitor WHERE id = %s",
                [str(monitor.id)],
            )
            preserved_pd, preserved_dt = cursor.fetchone()

        assert enc_pd.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert enc_dt.startswith(ENCRYPTED_DELIVERY_PREFIX)
        assert "legacy-pd" not in enc_pd
        assert "TOKENVALUE" not in enc_dt
        assert preserved_pd == raw_pd
        assert preserved_dt == raw_dt

        reloaded_legacy = UserAlertMonitor.objects.get(pk=legacy.pk)
        assert reloaded_legacy.pagerduty_routing_key == legacy_pd
        assert reloaded_legacy.dynatrace_api_token == legacy_dt

        # Repeat via management command -> idempotent no-op
        call_command("encrypt_monitor_webhooks")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pagerduty_routing_key, dynatrace_api_token "
                "FROM tracer_useralertmonitor WHERE id = %s",
                [str(legacy.id)],
            )
            second_pd, second_dt = cursor.fetchone()
        assert second_pd == enc_pd
        assert second_dt == enc_dt


@pytest.mark.django_db
def test_monitor_delivery_from_encrypted_db_row(observe_project):
    """OME-1927 AC2: Loading an encrypted monitor row from DB still delivers plaintext URL."""
    from unittest.mock import MagicMock, patch

    from tracer.utils.monitor import _send_webhook_notification

    fernet_key = Fernet.generate_key().decode("utf-8")
    hook_url = "https://alerts.example.test/deliver-secret-4242"

    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=fernet_key, APP_URL="app.futureagi.com"
    ):
        monitor = UserAlertMonitor.objects.create(
            name="Encrypted Delivery Monitor",
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            project=observe_project,
            metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            threshold_operator=ComparisonOperatorChoices.GREATER_THAN,
            webhook_url=hook_url,
        )
        fresh = UserAlertMonitor.objects.select_related("project").get(pk=monitor.pk)
        with patch("tracer.utils.monitor.post_webhook") as mock_post:
            mock_post.return_value = MagicMock(status_code=200)
            mock_post.return_value.raise_for_status = MagicMock()
            _send_webhook_notification(fresh, "breach", "critical")
            mock_post.assert_called_once()
            assert mock_post.call_args.args[0] == hook_url
