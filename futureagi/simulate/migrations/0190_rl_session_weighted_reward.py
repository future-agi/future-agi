from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0189_merge_0188_rl_metering_and_0188_sdk_prompt_lineage"),
    ]

    operations = [
        migrations.AddField(
            model_name="rlsession",
            name="weighted_reward",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
    ]
