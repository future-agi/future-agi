import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        ("simulate", "0141_backfill_hosted_production_projects"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="HarnessPrivateBenchmarkListing",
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
                ("benchmark_id", models.CharField(db_index=True, max_length=128)),
                ("name", models.CharField(max_length=255)),
                ("upstream", models.CharField(max_length=255)),
                (
                    "upstream_url",
                    models.CharField(blank=True, default="", max_length=512),
                ),
                ("license", models.CharField(default="Proprietary", max_length=64)),
                (
                    "default_revision",
                    models.CharField(default="v1.0.0", max_length=128),
                ),
                ("upstream_total_tasks", models.PositiveIntegerField(default=60)),
                ("domain", models.CharField(default="support", max_length=64)),
                (
                    "access_status",
                    models.CharField(
                        choices=[
                            ("available", "Available"),
                            ("needs_access", "Needs access"),
                        ],
                        default="needs_access",
                        max_length=32,
                    ),
                ),
                (
                    "access_note",
                    models.CharField(
                        blank=True,
                        default="Private repository benchmark. Connect repository access before importing.",
                        max_length=512,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="harness_private_benchmark_listings",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_harness_private_benchmark_listing",
                "ordering": ("created_at", "id"),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "benchmark_id"),
                        name="uniq_hprivbench_org_bench_id",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="HarnessBenchmarkImport",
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
                ("benchmark_id", models.CharField(db_index=True, max_length=128)),
                ("upstream_revision", models.CharField(max_length=128)),
                ("release_id", models.CharField(max_length=160)),
                ("name", models.CharField(max_length=255)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("configured", "Configured"),
                            ("parity_failed", "Parity failed"),
                            ("parity_passed", "Parity passed"),
                            ("locked", "Locked"),
                        ],
                        db_index=True,
                        default="configured",
                        max_length=32,
                    ),
                ),
                (
                    "task_selection_mode",
                    models.CharField(
                        choices=[("all", "All"), ("subset", "Subset")],
                        default="all",
                        max_length=16,
                    ),
                ),
                ("is_subset", models.BooleanField(default=False)),
                (
                    "subset_label",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("selected_task_ids", models.JSONField(default=list)),
                ("upstream_total_tasks", models.PositiveIntegerField(default=0)),
                ("repeats", models.PositiveSmallIntegerField(default=1)),
                ("splits", models.JSONField(default=dict)),
                ("test_only", models.BooleanField(default=False)),
                ("runtime_config", models.JSONField(default=dict)),
                ("parity_report", models.JSONField(blank=True, null=True)),
                ("parity_matched", models.BooleanField(default=False)),
                ("locked_at", models.DateTimeField(blank=True, null=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "environment_job",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="benchmark_imports",
                        to="simulate.hostedharnessjob",
                    ),
                ),
                (
                    "locked_environment_release",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="benchmark_imports",
                        to="simulate.harnessenvironmentrelease",
                    ),
                ),
                (
                    "locked_suite_release",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="benchmark_imports",
                        to="simulate.harnesssuiterelease",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="harness_benchmark_imports",
                        to="accounts.organization",
                    ),
                ),
                (
                    "supersedes_environment",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="superseded_by_benchmark_imports",
                        to="simulate.hostedharnessjob",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="harness_benchmark_imports",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_harness_benchmark_import",
                "ordering": ("-created_at",),
                "indexes": [
                    models.Index(
                        fields=["organization", "workspace", "status"],
                        name="idx_hbenchimp_org_ws_status",
                    ),
                    models.Index(
                        fields=["organization", "benchmark_id"],
                        name="idx_hbenchimp_org_bench",
                    ),
                ],
            },
        ),
    ]
