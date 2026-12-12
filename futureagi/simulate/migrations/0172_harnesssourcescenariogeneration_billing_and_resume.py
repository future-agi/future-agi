from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0171_callexecution_surface_measurement_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnesssourcescenariogeneration",
            name="manual_retries",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="harnesssourcescenariogeneration",
            name="usage_reports",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="harnesssourcescenariogeneration",
            name="writer_attempts",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="harnesssourcescenariogeneration",
            name="writer_output",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
