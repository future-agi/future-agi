from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0194_merge_r14_simulate"),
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
