"""Store the gateway's log entry v2 fields and its outcome events.

Every new agentcc_request_log column is nullable without a default, or (for
attempt_count) NOT NULL with a constant database default, so each AddField is
a catalog-only change on PostgreSQL 11+: no table rewrite and no backfill.
Pods still running the previous model keep inserting during the rollout.
Rows stored before this migration keep NULL (not reported) in every new
column. No index is built on agentcc_request_log here.

agentcc_request_outcome is a new, empty table.

Reversible: the reverse drops the new table and the new columns (and the
values stored in them since the forward ran).
"""

import django.db.models.deletion
from django.db import migrations, models

UPDATE_SCOPE = ("postgres:agentcc_request_log",)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0052_service_grants_and_orgapikey_scope"),
        ("prism", "0058_agentccwebhook_budget_event_keys"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccrequestlog",
            name="error_code",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="error_source",
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="error_category",
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="billing_mode",
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="credential_type",
            field=models.CharField(blank=True, max_length=8, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="cost_source",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="usage_estimated",
            field=models.BooleanField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="served_upstream_provider",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="cached_tokens",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="cache_write_tokens",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="reasoning_tokens",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="attempt_count",
            field=models.SmallIntegerField(db_default=1, default=1),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="generation_id",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_framework",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_id",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_version",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_run_id",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_parent_run_id",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_root_run_id",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_task_id",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_workflow",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_step",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_step_source",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_turn",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_env",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="agent_identity_source",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="budget_scope",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="policy_version",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="policy_variant",
            field=models.CharField(blank=True, max_length=16, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="catalog_snapshot_id",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="auto_routed",
            field=models.BooleanField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="app_title",
            field=models.CharField(blank=True, max_length=128, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="app_referer",
            field=models.CharField(blank=True, max_length=256, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="end_user",
            field=models.CharField(blank=True, max_length=256, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="tags",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccrequestlog",
            name="content_mode",
            field=models.CharField(blank=True, max_length=8, null=True),
        ),
        migrations.CreateModel(
            name="AgentccRequestOutcome",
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
                ("request_id", models.CharField(max_length=64)),
                (
                    "agent_run_id",
                    models.CharField(blank=True, max_length=128, null=True),
                ),
                ("agent_id", models.CharField(blank=True, max_length=128, null=True)),
                ("agent_step", models.CharField(blank=True, max_length=32, null=True)),
                ("model", models.CharField(blank=True, default="", max_length=128)),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("ok", "Ok"),
                            ("bad", "Bad"),
                            ("empty", "Empty"),
                            ("content_filter", "Content Filter"),
                            ("verify_failed", "Verify Failed"),
                            ("retried", "Retried"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("classified", "Classified"),
                            ("feedback", "Feedback"),
                            ("prev_outcome", "Prev Outcome"),
                        ],
                        max_length=16,
                    ),
                ),
                ("score", models.FloatField(blank=True, null=True)),
                (
                    "event_id",
                    models.CharField(blank=True, max_length=64, null=True, unique=True),
                ),
                ("occurred_at", models.DateTimeField()),
                (
                    "organization",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="agentcc_request_outcomes",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "db_table": "agentcc_request_outcome",
                "indexes": [
                    models.Index(
                        fields=["organization", "request_id"],
                        name="agentcc_out_org_request_idx",
                    ),
                    models.Index(
                        fields=["organization", "agent_run_id"],
                        name="agentcc_out_org_run_idx",
                    ),
                    models.Index(
                        fields=["organization", "occurred_at"],
                        name="agentcc_out_org_occurred_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("source", "classified")),
                        fields=("organization", "request_id", "source"),
                        name="agentcc_outcome_one_classified",
                    )
                ],
            },
        ),
    ]
