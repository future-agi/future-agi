from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0186_alk_simulate_idempotency"),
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
