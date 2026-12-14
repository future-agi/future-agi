# Generated manually for additive CUA surface columns on HostedHarnessScenario.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0162_alter_harnessagentversionruntime_source_kind"),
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
