from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0040_invited_by_and_user_organization_set_null"),
    ]

    operations = [
        migrations.AddField(
            model_name="authtoken",
            name="refresh_family",
            field=models.UUIDField(blank=True, null=True),
        ),
    ]
