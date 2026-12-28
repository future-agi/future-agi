import uuid

import django.db.models.deletion
from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0221_env_hub_review"),
    ]

    operations = [
        migrations.CreateModel(
            name="EnvHubUpstreamPin",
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
                    "ecosystem",
                    models.CharField(
                        choices=[
                            ("harbor", "Harbor (HF Hub)"),
                            ("mimo", "MiMo"),
                            ("nemo_gym", "NeMo Gym"),
                            ("verifiers", "Verifiers"),
                            ("skyrl_verl", "SkyRL / verl"),
                        ],
                        max_length=24,
                    ),
                ),
                (
                    "source_kind",
                    models.CharField(
                        choices=[
                            ("hf_dataset", "Hugging Face Dataset"),
                            ("hf_space", "Hugging Face Space"),
                            ("github", "GitHub Repository"),
                        ],
                        max_length=24,
                    ),
                ),
                ("repo", models.CharField(max_length=200)),
                ("subpath", models.CharField(blank=True, default="", max_length=256)),
                ("revision", models.CharField(max_length=40)),
                ("oci_digests", models.JSONField(blank=True, default=dict)),
                (
                    "tier",
                    models.SmallIntegerField(
                        choices=[
                            (1, "Tier 1 (Featured / Warm)"),
                            (2, "Tier 2 (Long-tail / Pull-through)"),
                            (3, "Tier 3 (Restricted / BYO Pointer)"),
                        ]
                    ),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("discovered", "Discovered"),
                            ("pointer", "Pointer"),
                            ("materializing", "Materializing"),
                            ("certifying", "Certifying"),
                            ("sealed", "Sealed"),
                            ("refused", "Refused"),
                            ("tombstoned", "Tombstoned"),
                        ],
                        default="discovered",
                        max_length=24,
                    ),
                ),
                (
                    "health",
                    models.CharField(
                        choices=[
                            ("unknown", "Unknown"),
                            ("healthy", "Healthy"),
                            ("moved", "Moved"),
                            ("gone", "Gone"),
                            ("relicensed", "Relicensed"),
                        ],
                        default="unknown",
                        max_length=24,
                    ),
                ),
                (
                    "upstream_license_spdx",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("featured", models.BooleanField(default=False)),
                ("last_checked_at", models.DateTimeField(blank=True, null=True)),
                ("last_used_at", models.DateTimeField(blank=True, null=True)),
                ("tombstoned_at", models.DateTimeField(blank=True, null=True)),
                (
                    "tombstone_reason",
                    models.CharField(blank=True, default="", max_length=280),
                ),
                ("materialize_attempts", models.PositiveIntegerField(default=0)),
                (
                    "pointer_version",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.envhubversion",
                    ),
                ),
                (
                    "certifying_version",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.envhubversion",
                    ),
                ),
                (
                    "sealed_version",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.envhubversion",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_env_hub_upstream_pin",
            },
        ),
        migrations.AddConstraint(
            model_name="envhubupstreampin",
            constraint=models.UniqueConstraint(
                condition=Q(deleted=False),
                fields=("ecosystem", "repo", "subpath", "revision"),
                name="uniq_envhub_upstream_pin",
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubupstreampin",
            constraint=models.CheckConstraint(
                condition=Q(revision__regex="^[0-9a-f]{40}$"),
                name="envhub_upstream_pin_sha40",
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubupstreampin",
            constraint=models.CheckConstraint(
                condition=~Q(sealed_version__isnull=False, tier=3),
                name="envhub_upstream_pin_tier3_no_sealed",
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubupstreampin",
            constraint=models.CheckConstraint(
                condition=~Q(certifying_version__isnull=False, tier=3),
                name="envhub_upstream_pin_tier3_no_certifying",
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubupstreampin",
            constraint=models.CheckConstraint(
                condition=Q(tier__in=[1, 2, 3]),
                name="envhub_upstream_pin_tier_range",
            ),
        ),
        migrations.AddIndex(
            model_name="envhubupstreampin",
            index=models.Index(
                fields=["health", "last_checked_at"],
                name="idx_envhub_upin_health_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="envhubupstreampin",
            index=models.Index(
                fields=["tier", "last_used_at"],
                name="idx_envhub_upin_tier_used",
            ),
        ),
    ]
