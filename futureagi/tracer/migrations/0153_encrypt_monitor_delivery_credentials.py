# Generated for OME-1927: encrypt Observe monitor delivery credentials at rest.

from django.db import migrations

import tracer.models.monitor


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
    ]
