from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0173_custom_model_price_history")]

    operations = [
        migrations.AddField(
            model_name="automationrule",
            name="webhook_url",
            field=models.URLField(blank=True, default="", max_length=2048),
        ),
        migrations.AddField(
            model_name="automationrule",
            name="webhook_secret",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="automationrule",
            name="action_config",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AlterField(
            model_name="automationrule",
            name="destination",
            field=models.CharField(
                choices=[
                    ("queue", "Annotation queue"),
                    ("dataset", "Dataset"),
                    ("webhook", "Webhook"),
                    ("add_tags", "Add tags"),
                ],
                default="queue",
                max_length=20,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="automationrule",
            name="automation_destination_present",
        ),
        migrations.AddConstraint(
            model_name="automationrule",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(destination="queue", queue__isnull=False)
                    | models.Q(destination="dataset", dataset__isnull=False)
                    | (
                        models.Q(destination="webhook", project__isnull=False)
                        & ~models.Q(webhook_url="")
                        & ~models.Q(webhook_secret="")
                    )
                    | models.Q(destination="add_tags", project__isnull=False)
                ),
                name="automation_destination_present",
            ),
        ),
    ]
