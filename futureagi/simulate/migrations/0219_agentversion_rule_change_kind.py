from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0218_agentversion_activated_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentversion",
            name="rule_change_kind",
            field=models.CharField(
                blank=True,
                choices=[("fix", "Fix"), ("policy", "Policy change")],
                max_length=8,
                null=True,
            ),
        ),
    ]
