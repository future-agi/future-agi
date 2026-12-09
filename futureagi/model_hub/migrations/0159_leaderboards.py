import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0158_dataset_classification")]

    operations = [
        migrations.CreateModel(
            name="Leaderboard",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        primary_key=True,
                        default=uuid.uuid4,
                        editable=False,
                        serialize=False,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        to="accounts.organization",
                        on_delete=models.CASCADE,
                        related_name="+",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        to="accounts.workspace",
                        on_delete=models.CASCADE,
                        related_name="+",
                    ),
                ),
                ("definition", models.JSONField(default=dict)),
                (
                    "created_by",
                    models.CharField(
                        max_length=255,
                        blank=True,
                        default="",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"ordering": ["-created_at", "-id"]},
        ),
    ]
