# Generated for PLAT-1: HostedHarnessAttempt failure attribution columns (D4)

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0177_merge_0176_simulate_leaves"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedharnessattempt",
            name="failure_attribution",
            field=models.CharField(
                blank=True,
                choices=[
                    ("outside_scope", "Outside scope"),
                    ("user_actionable", "User actionable"),
                    ("platform_internal", "Platform internal"),
                ],
                max_length=24,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="hostedharnessattempt",
            name="failure_signature",
            field=models.CharField(
                blank=True,
                db_index=True,
                max_length=16,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="hostedharnessattempt",
            name="incident_ref",
            field=models.CharField(
                blank=True,
                max_length=12,
                null=True,
                unique=True,
            ),
        ),
    ]
