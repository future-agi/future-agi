from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0046_orgapikey_scope")]

    operations = [
        migrations.AddField(
            model_name="authtoken",
            name="interactive_auth_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
