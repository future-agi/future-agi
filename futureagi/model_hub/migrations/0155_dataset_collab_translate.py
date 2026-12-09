import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0154_dataset_collab_assignments")]

    operations = [
        migrations.CreateModel(
            name="DatasetTranslation",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("fingerprint", models.CharField(max_length=64)),
                ("model", models.CharField(max_length=255)),
                ("target", models.CharField(max_length=16)),
                ("source_language", models.CharField(max_length=16, null=True)),
                ("text", models.TextField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "dataset",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to="model_hub.dataset",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("dataset", "fingerprint", "model", "target"),
                        name="dataset_translation_unique",
                    )
                ],
            },
        ),
    ]
