from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0171_callexecution_surface_measurement_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="hostedharnessattempt",
            name="uploaded_artifact_bytes",
            field=models.BigIntegerField(db_default=0, default=0),
        ),
    ]
