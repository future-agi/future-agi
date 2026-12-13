from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0039_workspace_allow_production_scenarios"),
    ]

    operations = [
        migrations.AddField(
            model_name="authtoken",
            name="refresh_family",
            field=models.UUIDField(blank=True, null=True),
        ),
    ]
