from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0178_sandbox_slot_and_waiting_state"),
    ]

    operations = [
        migrations.AddField(
            model_name="sandboxslot",
            name="max_wait_alerted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="sandboxslot",
            name="worker_heartbeat_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
