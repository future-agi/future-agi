# Generated for Wave 4 URL-to-Gym build persistence.

import django.contrib.postgres.fields
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0163_merge_0156_hostedharnessscenario_surface_0162"),
    ]

    operations = [
        migrations.CreateModel(
            name="HarnessUrlGymBuild",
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
                ("target_url", models.URLField(max_length=2048)),
                ("target_host", models.CharField(db_index=True, max_length=255)),
                (
                    "requested_mode",
                    models.CharField(
                        choices=[
                            ("auto", "Auto"),
                            ("replay", "Replay"),
                            ("hybrid", "Hybrid"),
                            ("clone", "Clone"),
                        ],
                        default="auto",
                        max_length=16,
                    ),
                ),
                (
                    "resolved_track",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("replay", "Replay"),
                            ("hybrid", "Hybrid"),
                            ("clone", "Clone"),
                        ],
                        db_index=True,
                        max_length=16,
                        null=True,
                    ),
                ),
                (
                    "track_reasons",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.CharField(max_length=128),
                        blank=True,
                        default=list,
                        size=None,
                    ),
                ),
                ("capture_epoch_ms", models.BigIntegerField(blank=True, null=True)),
                ("miss_rate", models.FloatField(blank=True, null=True)),
                ("structural_score", models.FloatField(blank=True, null=True)),
                ("provenance", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "job",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="url_gym",
                        to="simulate.hostedharnessjob",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_harness_url_gym_build",
                "ordering": ("-created_at",),
                "indexes": [
                    models.Index(
                        fields=["target_host", "resolved_track"],
                        name="idx_url_gym_host_track",
                    ),
                ],
            },
        ),
    ]
