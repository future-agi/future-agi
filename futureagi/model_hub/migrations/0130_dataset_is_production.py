from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0129_skill_usage_sdk_language"),
    ]

    operations = [
        migrations.AddField(
            model_name="dataset",
            name="is_production",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
