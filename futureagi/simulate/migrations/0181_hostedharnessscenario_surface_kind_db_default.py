# Database default for HostedHarnessScenario.surface_kind, so rows written by
# code that does not know the column (an older release during a rolling deploy,
# or after a rollback) still get "".

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        (
            "simulate",
            "0180_merge_0173_hostedharnessattempt_uploaded_artifact_bytes_and_0179",
        ),
    ]

    operations = [
        migrations.AlterField(
            model_name="hostedharnessscenario",
            name="surface_kind",
            field=models.CharField(
                blank=True, db_default="", db_index=True, default="", max_length=16
            ),
        ),
    ]
