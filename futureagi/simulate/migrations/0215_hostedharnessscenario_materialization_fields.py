"""Add unified synthetic-modality materialization fields to HostedHarnessScenario.

Update safety:
- Additive columns only; all NOT NULL CharFields declare matching constant db_default=""
  so PostgreSQL 11+ stores defaults in catalog with zero table rewrite and older builds
  can continue inserting rows during rolling deploy or rollback.
- Strictly linear child of 0214_harnesscorpussource_platform_provider.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0214_harnesscorpussource_platform_provider"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedharnessscenario",
            name="media_artifact_id",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=255
            ),
        ),
        migrations.AddField(
            model_name="hostedharnessscenario",
            name="media_kind",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=32
            ),
        ),
        migrations.AddField(
            model_name="hostedharnessscenario",
            name="materialization_spec",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="hostedharnessscenario",
            name="ground_truth_digest",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=128
            ),
        ),
        migrations.AddField(
            model_name="hostedharnessscenario",
            name="split",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=16
            ),
        ),
    ]
