from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0132_evaltemplateversion_created_source"),
    ]

    operations = [
        migrations.AddField(
            model_name="apikey",
            name="auth_failed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="apikey",
            name="auth_error_class",
            field=models.CharField(blank=True, max_length=100, null=True),
        ),
        migrations.AddField(
            model_name="apikey",
            name="auth_failure_count",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="apikey",
            name="auth_failure_notified_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
