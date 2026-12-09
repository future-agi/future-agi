# Generated for Omega v20.9 finding severity, title, and structured RCA persistence.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0151_error_feed_alert_email"),
    ]

    operations = [
        migrations.AddField(
            model_name="traceinvestigationfinding",
            name="rca",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="traceinvestigationfinding",
            name="severity",
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name="traceinvestigationfinding",
            name="title",
            field=models.CharField(blank=True, max_length=512, null=True),
        ),
    ]
