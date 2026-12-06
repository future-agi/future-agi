from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0132_apikey_auth_failure_state"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProviderKeyAuthEmailClaim",
            fields=[
                (
                    "organization",
                    models.OneToOneField(
                        on_delete=models.CASCADE,
                        primary_key=True,
                        related_name="+",
                        serialize=False,
                        to="accounts.organization",
                    ),
                ),
                ("claimed_at", models.DateTimeField()),
            ],
        ),
    ]
