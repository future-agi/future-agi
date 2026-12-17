from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0138_merge_r3_pr10439"),
    ]

    operations = [
        migrations.AlterField(
            model_name="evaltemplate",
            name="multi_choice",
            field=models.BooleanField(blank=True, default=False, null=True),
        ),
    ]
