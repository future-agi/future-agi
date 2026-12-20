from django.db import migrations

from tfc.utils.email_fields import AccountEmailField


class Migration(migrations.Migration):
    dependencies = [("accounts", "0040_alter_user_invited_organizations")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.AlterField(
                    model_name="user",
                    name="email",
                    field=AccountEmailField(max_length=254, unique=True),
                ),
            ],
        ),
    ]
