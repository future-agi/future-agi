# Generated for Connected Accounts durable Postgres persistence.

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0019_merge_20260407_1927"),
        ("prism", "0031_agentcc_api_key_live_partial_index"),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentccAccountPoolOAuthConfig",
            fields=[
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("provider", models.CharField(max_length=100)),
                ("client_id", models.CharField(max_length=255)),
                (
                    "encrypted_client_secret",
                    models.BinaryField(blank=True, default=b""),
                ),
                (
                    "redirect_uri",
                    models.CharField(blank=True, default="", max_length=500),
                ),
                ("auth_url", models.CharField(blank=True, default="", max_length=500)),
                ("token_url", models.CharField(blank=True, default="", max_length=500)),
                ("scopes", models.JSONField(blank=True, default=list)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="agentcc_account_pool_oauth_configs",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "db_table": "agentcc_account_pool_oauth_config",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "provider"],
                        name="agentcc_acc_organiz_9a4d51_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("deleted", False)),
                        fields=("organization", "provider"),
                        name="unique_account_pool_oauth_config_per_org",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="AgentccAccountPoolPolicy",
            fields=[
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("policy_config", models.JSONField(blank=True, default=dict)),
                (
                    "organization",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="agentcc_account_pool_policy",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={"db_table": "agentcc_account_pool_policy"},
        ),
        migrations.CreateModel(
            name="AgentccAccountPoolRecord",
            fields=[
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("gateway_account_id", models.CharField(db_index=True, max_length=128)),
                (
                    "owner_user_id",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                ("provider", models.CharField(max_length=100)),
                ("label", models.CharField(blank=True, default="", max_length=255)),
                ("auth_type", models.CharField(default="oauth", max_length=32)),
                ("scope", models.CharField(default="personal", max_length=32)),
                ("encrypted_credentials", models.BinaryField(blank=True, default=b"")),
                ("base_url", models.CharField(blank=True, default="", max_length=500)),
                ("models_list", models.JSONField(blank=True, default=list)),
                ("priority", models.IntegerField(default=0)),
                ("weight", models.IntegerField(default=1)),
                ("daily_token_cap", models.BigIntegerField(default=0)),
                ("monthly_usd_cap", models.FloatField(default=0.0)),
                ("strategy", models.CharField(blank=True, default="", max_length=64)),
                ("paused", models.BooleanField(default=False)),
                (
                    "oauth_provider",
                    models.CharField(blank=True, default="", max_length=100),
                ),
                ("oauth_scopes", models.JSONField(blank=True, default=list)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="agentcc_account_pool_records",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "db_table": "agentcc_account_pool_record",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "gateway_account_id"],
                        name="agentcc_acc_organiz_31d2fa_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("deleted", False)),
                        fields=("organization", "gateway_account_id"),
                        name="unique_account_pool_record_per_org",
                    )
                ],
            },
        ),
    ]
