import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0160_task_review")]

    operations = [
        migrations.CreateModel(
            name="DatasetResultColumns",
            fields=[
                (
                    "dataset",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        serialize=False,
                        related_name="result_column_configuration",
                        to="model_hub.dataset",
                    ),
                ),
                ("columns", models.JSONField(default=list)),
            ],
        ),
    ]
