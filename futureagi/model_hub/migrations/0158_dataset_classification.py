from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0157_derived_metrics")]

    operations = [
        migrations.CreateModel(
            name="DatasetClassification",
            fields=[
                (
                    "dataset",
                    models.OneToOneField(
                        on_delete=models.CASCADE,
                        primary_key=True,
                        serialize=False,
                        related_name="classification_configuration",
                        to="model_hub.dataset",
                    ),
                ),
                ("setup", models.JSONField(default=dict)),
            ],
        ),
    ]
