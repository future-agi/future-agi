import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        ("simulate", "0172_harnessagentversionruntime_required_variable_choices"),
        ("simulate", "0174_harness_locked_version_agent_version"),
    ]

    operations = [
        migrations.AlterField(
            model_name="hostedharnessjob",
            name="state",
            field=models.CharField(
                choices=[
                    ("received", "Received"),
                    ("queued", "Queued"),
                    ("waiting_for_capacity", "Waiting for capacity"),
                    ("admitted", "Admitted"),
                    ("provisioning", "Provisioning"),
                    ("running", "Running"),
                    ("finalizing", "Finalizing"),
                    ("cleaning_up", "Cleaning up"),
                    ("retry_wait", "Retry wait"),
                    ("parked", "Parked"),
                    ("completed", "Completed"),
                    ("failed", "Failed"),
                    ("canceled", "Canceled"),
                ],
                default="received",
                max_length=32,
            ),
        ),
        migrations.CreateModel(
            name="SandboxSlot",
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
                        choices=[
                            ("hosted_job", "Hosted job"),
                            ("agent_fix", "Agent fix"),
                            ("agent_reading", "Agent reading"),
                            ("chat", "Chat"),
                            ("rl_session", "RL session"),
                            ("source_helper", "Source helper"),
                        ],
                        max_length=24,
                    ),
                ),
                ("owner_id", models.CharField(max_length=96)),
                (
                    "is_fix_check_run",
                    models.BooleanField(db_default=False, default=False),
                ),
                (
                    "provider_ref",
                    models.CharField(
                        blank=True, db_default="", default="", max_length=255
                    ),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("waiting", "Waiting"),
                            ("acquiring", "Acquiring"),
                            ("active", "Active"),
                            ("released", "Released"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "wait_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("", "None"),
                            ("platform_capacity", "Platform capacity"),
                            ("org_capacity", "Organization capacity"),
                            ("provider_rate_limited", "Provider rate limited"),
                        ],
                        db_default="",
                        default="",
                        max_length=32,
                    ),
                ),
                (
                    "enqueued_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                ("wait_heartbeat_at", models.DateTimeField(blank=True, null=True)),
                ("retry_after_at", models.DateTimeField(blank=True, null=True)),
                ("acquired_at", models.DateTimeField(blank=True, null=True)),
                ("lease_expires_at", models.DateTimeField(blank=True, null=True)),
                ("released_at", models.DateTimeField(blank=True, null=True)),
                (
                    "release_reason",
                    models.CharField(
                        blank=True, db_default="", default="", max_length=64
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        blank=True,
                        db_index=False,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="sandbox_slots",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_sandbox_slot",
                "indexes": [
                    models.Index(
                        condition=models.Q(
                            ("deleted", False),
                            ("state__in", ("waiting", "acquiring", "active")),
                        ),
                        fields=["state", "kind", "organization", "enqueued_at"],
                        name="idx_sandbox_slot_live",
                    ),
                    models.Index(
                        condition=models.Q(
                            ("deleted", False),
                            ("state__in", ("acquiring", "active")),
                            models.Q(("provider_ref", ""), _negated=True),
                        ),
                        fields=["provider_ref"],
                        name="idx_sandbox_slot_provider_ref",
                    ),
                    models.Index(
                        condition=models.Q(
                            ("deleted", False),
                            ("state__in", ("acquiring", "active")),
                        ),
                        fields=["lease_expires_at"],
                        name="idx_sandbox_slot_lease_exp",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(
                            ("deleted", False), ("state__in", ("waiting", "acquiring"))
                        ),
                        fields=("kind", "owner_id"),
                        name="uniq_sandbox_slot_pending_owner",
                    ),
                ],
            },
        ),
    ]
