# Generated for live-web surface measurement status persistence.

from django.db import migrations, models

UPDATE_SCOPE = ("postgres:simulate_call_execution",)


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0170_harnessurlgymbuild"),
    ]

    operations = [
        migrations.AddField(
            model_name="callexecution",
            name="surface_measurement_status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("measured", "Measured"),
                    ("bot_challenge", "Bot challenge"),
                    ("provider_error", "Provider error"),
                    ("agent_induced_block", "Agent-induced block"),
                ],
                help_text="Live-web surface measurement status written at hosted artifact ingest.",
                max_length=32,
                null=True,
            ),
        ),
    ]
