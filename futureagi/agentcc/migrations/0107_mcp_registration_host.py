import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0025_gcpmarketplaceprocessedevent_gcpmarketplaceaccount_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("prism", "0106_hosted_connect_db_defaults"),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentccMCPRegistrationHost",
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
                ("server_id", models.CharField(max_length=64)),
                ("host", models.CharField(max_length=262)),
                ("confirmed_at", models.DateTimeField(auto_now=True)),
                (
                    "confirmed_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "db_table": "agentcc_mcp_registration_host",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "server_id"),
                        name="agentcc_mcp_registration_host_one_per_server",
                    )
                ],
            },
        ),
    ]
