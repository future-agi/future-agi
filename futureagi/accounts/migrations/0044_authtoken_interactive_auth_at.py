from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0043_merge_0041_authtoken_refresh_family_and_0042"),
    ]

    operations = [
        migrations.AddField(
            model_name="authtoken",
            name="interactive_auth_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
