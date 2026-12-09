from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0156_dataset_best_of_result")]

    operations = [
        migrations.CreateModel(
            name="DatasetDerivedMetrics",
            fields=[
                (
                    "dataset",
                    models.OneToOneField(
                        on_delete=models.CASCADE,
                        primary_key=True,
                        serialize=False,
                        related_name="derived_metric_definitions",
                        to="model_hub.dataset",
                    ),
                ),
                ("metrics", models.JSONField(default=list)),
            ],
        ),
    ]
