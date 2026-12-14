from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0173_hostedharnessattempt_uploaded_artifact_bytes"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnesssourcescenariogeneration",
            name="manual_retries",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="harnesssourcescenariogeneration",
            name="usage_reports",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
        migrations.AddField(
            model_name="harnesssourcescenariogeneration",
            name="writer_attempts",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="harnesssourcescenariogeneration",
            name="writer_output",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
