import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "__first__"),
        ("prism", "0092_console_run_signer_key"),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentccEndUser",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("external_user_id", models.CharField(max_length=128)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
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
                "db_table": "agentcc_end_user",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "external_user_id"),
                        name="agentcc_end_user_identity",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="AgentccEndUserConnectLink",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("server_id", models.CharField(max_length=64)),
                (
                    "success_redirect_uri",
                    models.CharField(blank=True, default="", max_length=2048),
                ),
                ("expires_at", models.DateTimeField()),
                ("used_at", models.DateTimeField(blank=True, null=True)),
                (
                    "browser_hash",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "end_user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="connect_links",
                        to="prism.agentccenduser",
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
                "db_table": "agentcc_end_user_connect_link",
                "indexes": [
                    models.Index(
                        fields=["organization", "created_at"],
                        name="agentcc_eu_link_org_created",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="AgentccHostedConnectSettings",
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
                (
                    "success_redirect_uris",
                    models.JSONField(blank=True, default=list),
                ),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "organization",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "db_table": "agentcc_hosted_connect_settings",
            },
        ),
    ]
