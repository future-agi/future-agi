import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0176_experiment_schedule")]

    operations = [
        migrations.AlterField(
            model_name="datasetimportjob",
            name="dataset",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                to="model_hub.dataset",
            ),
        ),
    ]
