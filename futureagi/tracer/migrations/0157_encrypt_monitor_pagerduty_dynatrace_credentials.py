from django.db import migrations

import tracer.models.monitor


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0156_eval_logger_pending_due_index"),
    ]

    operations = [
        migrations.AlterField(
            model_name="useralertmonitor",
            name="pagerduty_routing_key",
            field=tracer.models.monitor.EncryptedDeliverySecretField(
                blank=True, null=True
            ),
        ),
        migrations.AlterField(
            model_name="useralertmonitor",
            name="dynatrace_api_token",
            field=tracer.models.monitor.EncryptedDeliverySecretField(
                blank=True, null=True
            ),
        ),
    ]
