"""Create RlCatalogEntry table for seeded RL catalog metadata and license gates.

Update safety:
- CreateModel only; no existing row is read or rewritten.
- Strictly linear child of 0205_harnesscorpussource (no merge migration).
- Old code ignores the new table; reversible while empty; not CDC-mirrored.
"""

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0205_harnesscorpussource"),
    ]

    operations = [
        migrations.CreateModel(
            name="RlCatalogEntry",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("name", models.CharField(max_length=128, unique=True)),
                ("spdx", models.CharField(db_index=True, max_length=64)),
                (
                    "commercial_use",
                    models.BooleanField(db_default=False, db_index=True, default=False),
                ),
                (
                    "license_text_sha256",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("attribution", models.TextField(blank=True, default="")),
                (
                    "evaluation_only",
                    models.BooleanField(db_default=False, default=False),
                ),
                (
                    "domain",
                    models.CharField(
                        blank=True, db_index=True, default="", max_length=64
                    ),
                ),
                ("module", models.CharField(blank=True, default="", max_length=64)),
                (
                    "backed_task_count",
                    models.PositiveIntegerField(db_default=0, default=0),
                ),
                (
                    "upstream_total_tasks",
                    models.PositiveIntegerField(db_default=0, default=0),
                ),
                ("split_counts", models.JSONField(default=dict)),
                (
                    "environment_digest",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                (
                    "suite_digest",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                ("alk_commit", models.CharField(blank=True, default="", max_length=64)),
                ("sealed_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "suite",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rl_catalog_entries",
                        to="simulate.harnesssuiterelease",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_rl_catalog_entry",
                "ordering": ("name",),
            },
        ),
    ]
