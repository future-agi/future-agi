from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tracer", "0140_evaltask_webhook")]

    operations = [
        migrations.AddField(
            model_name=model_name, name="fields",
            field=models.JSONField(default=list, blank=True),
        )
        for model_name in ("bulkexportjob", "exportschedule")
    ] + [
        migrations.AddField(
            model_name=model_name, name="compression",
            field=models.CharField(max_length=4, choices=[("none", "None"), ("gzip", "Gzip")], default="none"),
        )
        for model_name in ("bulkexportjob", "exportschedule")
    ]
