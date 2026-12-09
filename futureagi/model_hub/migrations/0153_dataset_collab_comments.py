"""Add persisted row comment threads without rewriting dataset rows."""

import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0152_pairwise_judges")]

    operations = [
        migrations.CreateModel(
            name="DatasetRowComment",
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
                ("run_id", models.UUIDField(null=True)),
                ("payload", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "row",
                    models.ForeignKey(
                        to="model_hub.row",
                        on_delete=models.SET_NULL,
                        null=True,
                        related_name="collab_comments",
                    ),
                ),
                (
                    "example",
                    models.ForeignKey(
                        to="model_hub.datasetversionitem",
                        on_delete=models.CASCADE,
                        null=True,
                        related_name="collab_comments",
                    ),
                ),
                (
                    "parent",
                    models.ForeignKey(
                        to="model_hub.datasetrowcomment",
                        on_delete=models.CASCADE,
                        null=True,
                        related_name="replies",
                    ),
                ),
            ],
            options={
                "ordering": ["created_at", "id"],
                "indexes": [
                    models.Index(
                        fields=["row", "run_id"],
                        name="row_comment_run_idx",
                    )
                ],
            },
        ),
    ]
