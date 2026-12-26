from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0142_merge_0135_backfill_api_column_failed_cells_and_0141"),
    ]

    operations = [
        migrations.AlterField(
            model_name="evaltemplate",
            name="multi_choice",
            field=models.BooleanField(blank=True, default=False, null=True),
        ),
    ]
