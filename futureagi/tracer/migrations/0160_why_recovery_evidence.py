from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tracer", "0159_topics_window_indexes")]
    operations = [
        migrations.AddField(
            model_name="whyexplanation",
            name="recovery_evidence",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
