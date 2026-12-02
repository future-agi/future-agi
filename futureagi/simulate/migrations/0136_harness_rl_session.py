import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """A new, empty table for outside trainers' sessions, and two nullable columns naming the
    releases a lock is served as. No existing row is read or written."""

    dependencies = [
        ("accounts", "0033_merge_workspace_admins_and_api_key_expiry"),
        ("simulate", "0135_merge_parked_jobs_and_source_review_accepting"),
    ]

    operations = [
        migrations.AddField(
            model_name="harnesslockedversion",
            name="environment_release",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="simulate.harnessenvironmentrelease",
            ),
        ),
        migrations.AddField(
            model_name="harnesslockedversion",
            name="suite_release",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="simulate.harnesssuiterelease",
            ),
        ),
        migrations.CreateModel(
            name="RlSession",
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
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("open", "Open"),
                            ("starting", "Starting"),
                            ("ready", "Ready"),
                            ("closed", "Closed"),
                            ("expired", "Expired"),
                            ("failed", "Failed"),
                        ],
                        default="open",
                        max_length=16,
                    ),
                ),
                (
                    "provider_ref",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("sandbox_token", models.TextField()),
                (
                    "sandbox_session_id",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("failure", models.JSONField(blank=True, null=True)),
                ("last_seen_at", models.DateTimeField()),
                ("boot_started_at", models.DateTimeField(blank=True, null=True)),
                ("expires_at", models.DateTimeField()),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
                ("sandbox_deleted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "api_key",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="accounts.orgapikey",
                    ),
                ),
                (
                    "locked_version",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="simulate.harnesslockedversion",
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
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_harness_rl_session",
                "indexes": [
                    models.Index(
                        fields=["state", "expires_at"], name="idx_hrlsession_expiry"
                    )
                ],
            },
        ),
    ]
