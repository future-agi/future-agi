"""Create HarnessCorpusSource table for BYO corpus bucket sources and license gates.

Update safety:
- CreateModel only; no existing row is read or rewritten.
- Strictly linear child of 0204_rlevaluation_harnesses (no merge migration).
- Old code ignores the new table; reversible while empty.
"""

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("simulate", "0204_rlevaluation_harnesses"),
    ]

    operations = [
        migrations.CreateModel(
            name="HarnessCorpusSource",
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
                    "provider",
                    models.CharField(
                        choices=[
                            ("s3", "Amazon S3"),
                            ("gcs", "Google Cloud Storage"),
                            ("minio", "MinIO / S3-compatible"),
                            ("hf", "Hugging Face"),
                        ],
                        max_length=16,
                    ),
                ),
                ("endpoint", models.CharField(blank=True, default="", max_length=2048)),
                ("region", models.CharField(blank=True, default="", max_length=64)),
                ("bucket", models.CharField(max_length=255)),
                ("prefix", models.CharField(blank=True, default="", max_length=1024)),
                (
                    "secret_name",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("license_spdx", models.CharField(max_length=64)),
                (
                    "commercial_use",
                    models.BooleanField(db_default=False, default=False),
                ),
                ("license_sha256", models.CharField(max_length=64)),
                ("acknowledged_at", models.DateTimeField(blank=True, null=True)),
                (
                    "acknowledged_by",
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
                        related_name="harness_corpus_sources",
                        to="accounts.organization",
                    ),
                ),
                (
                    "suite",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="corpus_sources",
                        to="simulate.harnesssuiterelease",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_harness_corpus_source",
                "indexes": [
                    models.Index(
                        fields=["organization", "deleted"],
                        name="idx_corpus_source_org_del",
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("commercial_use", True),
                            ("acknowledged_at__isnull", False),
                            _connector="OR",
                        ),
                        name="chk_corpus_source_license_ack",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("deleted", False)),
                        fields=("suite",),
                        name="uq_corpus_source_active_suite",
                    ),
                ],
            },
        ),
    ]
