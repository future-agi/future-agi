from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0100_ee_service_credential_lifetime"),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentccUsedAssertion",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("jti", models.CharField(max_length=128, unique=True)),
                ("expires_at", models.DateTimeField(db_index=True)),
            ],
            options={"db_table": "agentcc_used_assertion"},
        ),
    ]
