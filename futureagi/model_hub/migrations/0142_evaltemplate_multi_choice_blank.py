from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0141_merge_r10_model_hub"),
    ]

    operations = [
        migrations.AlterField(
            model_name="evaltemplate",
            name="multi_choice",
            field=models.BooleanField(blank=True, default=False, null=True),
        ),
    ]
