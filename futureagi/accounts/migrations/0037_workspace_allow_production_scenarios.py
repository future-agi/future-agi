from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0036_merge_platform_emit_and_invite_accepted_by"),
    ]

    operations = [
        migrations.AddField(
            model_name="workspace",
            name="allow_production_scenarios",
            field=models.BooleanField(db_default=True, default=True),
        ),
    ]
