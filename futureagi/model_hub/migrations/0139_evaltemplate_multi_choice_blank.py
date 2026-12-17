from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0137_merge_20261217_0524"),
    ]

    operations = [
        migrations.AlterField(
            model_name="evaltemplate",
            name="multi_choice",
            field=models.BooleanField(blank=True, default=False, null=True),
        ),
    ]
