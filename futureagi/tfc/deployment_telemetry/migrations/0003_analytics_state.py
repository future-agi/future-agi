from django.db import migrations, models
from django.db.models import CharField

from tfc.deployment_telemetry.fields import FixedCharField

RETIRED_REASONS = ("reset", "lost_registration", "unknown_credential", "erased", "license_entered")


class Migration(migrations.Migration):
    dependencies = [("deployment_telemetry", "0002_boot_event")]

    operations = [
        migrations.CreateModel(
            name="DeploymentAnalyticsState",
            fields=[
                (
                    "singleton_key",
                    models.IntegerField(default=1, primary_key=True, serialize=False),
                ),
                ("analytics_instance_id", models.UUIDField(blank=True, null=True)),
                ("minted_at", models.DateTimeField(blank=True, null=True)),
                ("registered_at", models.DateTimeField(blank=True, null=True)),
                ("notice_id", FixedCharField(blank=True, max_length=64, null=True)),
                ("notice_effective_at", models.DateTimeField(blank=True, null=True)),
                ("on_since", models.DateTimeField(blank=True, null=True)),
                ("last_cycle_state", CharField(blank=True, max_length=8, null=True)),
                ("last_cycle_at", models.DateTimeField(blank=True, null=True)),
                ("opt_out_at", models.DateTimeField(blank=True, null=True)),
                ("opt_out_reason", CharField(blank=True, max_length=24, null=True)),
                ("license_counts_at", models.DateTimeField(blank=True, null=True)),
                ("credential", FixedCharField(blank=True, max_length=64, null=True)),
                ("key_version", models.IntegerField(blank=True, null=True)),
                ("suppressed_at", models.DateTimeField(blank=True, null=True)),
                ("suppression_id", CharField(blank=True, max_length=64, null=True)),
                ("suppression_kind", CharField(blank=True, max_length=16, null=True)),
                (
                    "unknown_credential_since",
                    models.DateTimeField(blank=True, null=True),
                ),
                (
                    "unknown_credential_count",
                    models.IntegerField(blank=True, null=True),
                ),
                ("last_window_end", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "deployment_analytics_state",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(singleton_key=1), name="analytics_singleton"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(last_cycle_state__in=("on", "off", "withheld")),
                        name="analytics_cycle_state",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="DeploymentAnalyticsRetiredId",
            fields=[
                ("instance_id", models.UUIDField(primary_key=True, serialize=False)),
                ("credential", FixedCharField(blank=True, max_length=64, null=True)),
                ("key_version", models.IntegerField(blank=True, null=True)),
                ("retired_at", models.DateTimeField()),
                ("reason", CharField(max_length=32)),
            ],
            options={
                "db_table": "deployment_analytics_retired_id",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(reason__in=RETIRED_REASONS),
                        name="analytics_retired_reason",
                    )
                ],
            },
        ),
    ]
