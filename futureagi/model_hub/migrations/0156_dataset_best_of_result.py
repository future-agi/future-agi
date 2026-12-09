import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0155_dataset_collab_translate")]

    operations = [
        migrations.CreateModel(
            name="DatasetBestOfResult",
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
                ("payload", models.JSONField(default=dict)),
                ("summary", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "dataset",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="best_of_results",
                        to="model_hub.dataset",
                    ),
                ),
            ],
            options={
                "db_table": "model_hub_dataset_best_of_result",
                "indexes": [
                    models.Index(
                        fields=["dataset", "-created_at"],
                        name="best_of_dataset_time",
                    )
                ],
            },
        ),
    ]
