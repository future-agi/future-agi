from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0038_orgapikey_rl_trainer"),
    ]

    operations = [
        migrations.AddField(
            model_name="workspace",
            name="allow_production_scenarios",
            field=models.BooleanField(db_default=True, default=True),
        ),
    ]
