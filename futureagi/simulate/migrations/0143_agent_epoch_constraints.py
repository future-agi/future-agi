from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0142_agent_fix_lifecycle_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentdefinition",
            name="epoch_constraints",
            field=models.JSONField(
                blank=True,
                help_text="Per-agent rules every Epoch reads and may only narrow.",
                null=True,
            ),
        ),
    ]
