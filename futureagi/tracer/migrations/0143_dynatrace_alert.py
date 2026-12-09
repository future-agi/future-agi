from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tracer", "0142_dataset_import_receipt")]

    operations = [
        migrations.AddField(
            model_name="useralertmonitor",
            name="dynatrace_environment_url",
            field=models.URLField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name="useralertmonitor",
            name="dynatrace_api_token",
            field=models.CharField(max_length=255, null=True, blank=True),
        ),
    ]
