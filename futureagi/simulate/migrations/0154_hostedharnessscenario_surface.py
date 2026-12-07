# Generated manually for additive CUA surface columns on HostedHarnessScenario.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0153_rl_session_delete_tried_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedharnessscenario",
            name="surface_kind",
            field=models.CharField(
                blank=True, db_index=True, default="", max_length=16
            ),
        ),
        migrations.AddField(
            model_name="hostedharnessscenario",
            name="surface_task",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
