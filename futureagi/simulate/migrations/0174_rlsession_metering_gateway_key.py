from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0173_hostedharnessattempt_uploaded_artifact_bytes"),
    ]

    operations = [
        migrations.AddField(
            model_name="rlsession",
            name="metering_gateway_key_id",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=255
            ),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="metering_settled_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
