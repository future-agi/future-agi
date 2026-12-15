import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0028_merge_authtoken_scope_and_simulation_agent_key"),
        ("simulate", "0157_merge_ready_locks_and_image_world_inspection"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="HarnessCatalogueExternalEntry",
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
                ("entry_key", models.CharField(max_length=255)),
                ("name", models.CharField(max_length=255)),
                (
                    "source_host",
                    models.CharField(
                        choices=[("openreward", "OpenReward"), ("github", "GitHub")],
                        max_length=32,
                    ),
                ),
                ("source_url", models.URLField(max_length=1024)),
                ("canonical_url", models.CharField(max_length=1024)),
                (
                    "support_status",
                    models.CharField(
                        choices=[
                            ("ready_to_run", "Ready to run"),
                            ("checks_pending", "Checks pending"),
                            ("discovered_unsupported", "Discovered · Unsupported"),
                        ],
                        default="discovered_unsupported",
                        max_length=32,
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="harness_catalogue_external_entries",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="harness_catalogue_external_entries",
                        to="accounts.organization",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="harness_catalogue_external_entries",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_harness_catalogue_external_entry",
                "ordering": ("-created_at",),
                "indexes": [
                    models.Index(
                        fields=["organization", "workspace", "deleted"],
                        name="harness_cat_ext_org_ws_idx",
                    ),
                    models.Index(
                        fields=["organization", "entry_key"],
                        name="harness_cat_ext_org_key_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(
                            ("deleted", False), ("workspace__isnull", False)
                        ),
                        fields=("organization", "workspace", "canonical_url"),
                        name="harness_cat_ext_org_ws_url",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(
                            ("deleted", False), ("workspace__isnull", True)
                        ),
                        fields=("organization", "canonical_url"),
                        name="harness_cat_ext_org_default_url",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="HarnessCatalogueInterest",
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
                ("entry_key", models.CharField(max_length=255)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="harness_catalogue_interests",
                        to="accounts.organization",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="harness_catalogue_interests",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "simulate_harness_catalogue_interest",
                "indexes": [
                    models.Index(
                        fields=["organization", "entry_key", "deleted"],
                        name="harness_cat_int_org_key_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("deleted", False)),
                        fields=("organization", "user", "entry_key"),
                        name="harness_cat_interest_org_user_entry",
                    ),
                ],
            },
        ),
    ]
