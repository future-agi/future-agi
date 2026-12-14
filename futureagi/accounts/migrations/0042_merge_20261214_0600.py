from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0040_invited_by_and_user_organization_set_null"),
        ("accounts", "0041_alter_user_email"),
    ]

    operations = []
