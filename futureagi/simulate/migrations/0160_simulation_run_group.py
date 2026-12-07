import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    # HostedHarnessJob columns are nullable with db_constraint=False and db_index=False
    # so ALTER TABLE simulate_hosted_harness_job is catalog-only with no table scan.
    # Its partial index builds concurrently in 0146.
    dependencies = [
        ("accounts", "0036_merge_platform_emit_and_invite_accepted_by"),
        ("simulate", "0159_call_execution_snapshot_customer_call_id"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="SimulationRunGroup",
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
                ("idempotency_key", models.CharField(max_length=255)),
                ("request_digest", models.CharField(max_length=71)),
                ("member_count", models.PositiveSmallIntegerField()),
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
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="simulation_run_groups",
                        to="accounts.organization",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="simulation_run_groups",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_run_group",
            },
        ),
        migrations.CreateModel(
            name="SimulationRunGroupMember",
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
                ("position", models.PositiveSmallIntegerField()),
                ("requested_environment_id", models.UUIDField()),
                (
                    "environment_name",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                (
                    "launch_status",
                    models.CharField(
                        choices=[
                            ("dispatching", "Dispatching"),
                            ("queued", "Queued"),
                            ("failed", "Failed"),
                        ],
                        default="dispatching",
                        max_length=16,
                    ),
                ),
                ("claim_token", models.UUIDField(blank=True, null=True)),
                ("claim_expires_at", models.DateTimeField(blank=True, null=True)),
                (
                    "error_code",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                (
                    "error_message",
                    models.CharField(blank=True, default="", max_length=500),
                ),
                (
                    "environment",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="run_group_memberships",
                        to="simulate.hostedharnessjob",
                    ),
                ),
                (
                    "group",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="members",
                        to="simulate.simulationrungroup",
                    ),
                ),
                (
                    "job",
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="run_group_member",
                        to="simulate.hostedharnessjob",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_run_group_member",
                "ordering": ("position",),
            },
        ),
        migrations.AddField(
            model_name="hostedharnessjob",
            name="run_group",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="jobs",
                to="simulate.simulationrungroup",
            ),
        ),
        migrations.AddField(
            model_name="hostedharnessjob",
            name="run_group_position",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddIndex(
            model_name="simulationrungroup",
            index=models.Index(
                fields=["organization", "workspace", "-created_at"],
                name="idx_rungroup_org_ws_created",
            ),
        ),
        migrations.AddConstraint(
            model_name="simulationrungroup",
            constraint=models.UniqueConstraint(
                fields=("organization", "idempotency_key"),
                name="uniq_run_group_org_idempotency",
            ),
        ),
        migrations.AddConstraint(
            model_name="simulationrungroup",
            constraint=models.CheckConstraint(
                condition=models.Q(("member_count__gte", 1), ("member_count__lte", 20)),
                name="run_group_member_count_1_20",
            ),
        ),
        migrations.AddConstraint(
            model_name="simulationrungroupmember",
            constraint=models.UniqueConstraint(
                fields=("group", "position"),
                name="uniq_run_group_member_position",
            ),
        ),
        migrations.AddConstraint(
            model_name="simulationrungroupmember",
            constraint=models.CheckConstraint(
                condition=models.Q(("position__gte", 1), ("position__lte", 20)),
                name="run_group_member_position_1_20",
            ),
        ),
    ]
