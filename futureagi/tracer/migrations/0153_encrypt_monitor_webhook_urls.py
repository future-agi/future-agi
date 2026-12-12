from django.db import migrations

import tracer.models.monitor


def encrypt_existing_monitor_webhooks(apps, schema_editor):
    UserAlertMonitor = apps.get_model("tracer", "UserAlertMonitor")
    encrypt = tracer.models.monitor.encrypt_delivery_value
    prefix = tracer.models.monitor.ENCRYPTED_DELIVERY_PREFIX

    qs = UserAlertMonitor.objects.all().only("pk", "slack_webhook_url", "webhook_url")
    for monitor in qs.iterator(chunk_size=200):
        updates = {}
        for field_name in ("slack_webhook_url", "webhook_url"):
            val = getattr(monitor, field_name)
            if val and not str(val).startswith(prefix):
                encrypted = encrypt(str(val))
                if encrypted != val:
                    updates[field_name] = encrypted
        if updates:
            UserAlertMonitor.objects.filter(pk=monitor.pk).update(**updates)


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0152_traceinvestigationfinding_omega_rca"),
    ]

    operations = [
        migrations.AlterField(
            model_name="useralertmonitor",
            name="slack_webhook_url",
            field=tracer.models.monitor.EncryptedDeliveryField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="useralertmonitor",
            name="webhook_url",
            field=tracer.models.monitor.EncryptedDeliveryField(blank=True, null=True),
        ),
        migrations.RunPython(
            encrypt_existing_monitor_webhooks,
            migrations.RunPython.noop,
        ),
    ]
