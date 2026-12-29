import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("accounts", "0036_merge_platform_emit_and_invite_accepted_by"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ConfigPlan",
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
                    "origin",
                    models.CharField(
                        choices=[
                            ("file", "File"),
                            ("promote", "Promote"),
                            ("rollback", "Rollback"),
                        ],
                        default="file",
                        max_length=16,
                    ),
                ),
                (
                    "source_label",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("document", models.JSONField(default=dict)),
                ("changes", models.JSONField(default=list)),
                ("results", models.JSONField(default=list)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("applying", "Applying"),
                            ("applied", "Applied"),
                            ("partially_applied", "Partially applied"),
                            ("failed", "Failed"),
                        ],
                        default="pending",
                        max_length=24,
                    ),
                ),
                ("apply_started_at", models.DateTimeField(blank=True, null=True)),
                ("applied_at", models.DateTimeField(blank=True, null=True)),
                (
                    "applied_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="applied_config_plans",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="created_config_plans",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="workspace_config_plans",
                        to="accounts.organization",
                    ),
                ),
                (
                    "source_plan",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="derived_plans",
                        to="workspace_config.configplan",
                    ),
                ),
                (
                    "source_workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="promoted_config_plans",
                        to="accounts.workspace",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="config_plans",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "ordering": ("-created_at",),
            },
        ),
        migrations.CreateModel(
            name="ManagedSetting",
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
                    "kind",
                    models.CharField(
                        choices=[("prompts", "Prompts")],
                        max_length=32,
                    ),
                ),
                ("key", models.CharField(max_length=200)),
                ("object_id", models.UUIDField()),
                ("applied_spec", models.JSONField(default=dict)),
                ("applied_hash", models.CharField(max_length=64)),
                (
                    "last_plan",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="managed_settings",
                        to="workspace_config.configplan",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="managed_settings",
                        to="accounts.organization",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="managed_settings",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "ordering": ("kind", "key"),
            },
        ),
        migrations.AddIndex(
            model_name="configplan",
            index=models.Index(
                fields=["workspace", "-created_at"],
                name="wc_plan_ws_created_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="configplan",
            constraint=models.UniqueConstraint(
                condition=models.Q(("deleted", False), ("status", "applying")),
                fields=("workspace",),
                name="one_applying_plan_per_workspace",
            ),
        ),
        migrations.AddConstraint(
            model_name="managedsetting",
            constraint=models.UniqueConstraint(
                condition=models.Q(("deleted", False)),
                fields=("workspace", "kind", "key"),
                name="one_managed_setting_per_key",
            ),
        ),
    ]
