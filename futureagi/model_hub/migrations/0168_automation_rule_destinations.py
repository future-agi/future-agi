import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0167_runners_connect")]

    operations = [
        migrations.AddField(
            model_name="automationrule",
            name="routed_count",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.CreateModel(
            name="AutomationRuleReceipt",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("source_type", models.CharField(max_length=50)),
                ("source_scope", models.CharField(default="", max_length=255)),
                ("source_id", models.CharField(max_length=255)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "rule",
                    models.ForeignKey(
                        on_delete=models.CASCADE,
                        related_name="routing_receipts",
                        to="model_hub.automationrule",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("rule", "source_type", "source_scope", "source_id"),
                        name="automation_rule_source_receipt_unique",
                    )
                ],
            },
        ),
    ]
