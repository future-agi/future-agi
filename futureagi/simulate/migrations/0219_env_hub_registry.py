import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0053_blockedemaildomain"),
        ("omega_hub", "0002_repair_pre_squash_schema"),
        ("simulate", "0218_agentversion_activated_at"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="EnvHubEntry",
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
                ("name", models.CharField(max_length=40)),
                (
                    "visibility",
                    models.CharField(
                        choices=[("public", "Public"), ("private", "Private")],
                        max_length=8,
                    ),
                ),
                ("title", models.CharField(max_length=120)),
                ("summary", models.CharField(blank=True, default="", max_length=280)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("listed", "Listed"),
                            ("unlisted", "Unlisted"),
                            ("quarantined", "Quarantined"),
                            ("removed", "Removed"),
                        ],
                        default="listed",
                        max_length=16,
                    ),
                ),
                (
                    "owner_org",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="accounts.organization",
                    ),
                ),
                (
                    "owner_workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="accounts.workspace",
                    ),
                ),
                (
                    "publisher",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="omega_hub.publisher",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_env_hub_entry",
            },
        ),
        migrations.CreateModel(
            name="EnvHubVersion",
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
                ("version", models.CharField(max_length=32)),
                ("semver_key", models.CharField(max_length=32)),
                (
                    "package_digest",
                    models.CharField(blank=True, default="", max_length=71),
                ),
                (
                    "archive_sha256",
                    models.CharField(blank=True, default="", max_length=71),
                ),
                (
                    "packaging_kind",
                    models.CharField(
                        choices=[
                            ("python_wheel", "Python wheel"),
                            ("bundle_v2", "Bundle V2"),
                            ("harbor", "Harbor"),
                            ("corpus", "Corpus"),
                            ("release_pair", "Sealed release pair"),
                        ],
                        max_length=16,
                    ),
                ),
                ("runtime_kind", models.CharField(max_length=48)),
                ("license_spdx", models.CharField(max_length=64)),
                ("license_notice", models.TextField(blank=True, default="")),
                ("data_licenses", models.JSONField(blank=True, default=list)),
                ("commercial_safe", models.BooleanField()),
                ("byo_only", models.BooleanField(default=False)),
                ("domain", models.CharField(max_length=32)),
                ("modalities", models.JSONField(default=list)),
                ("task_count", models.PositiveBigIntegerField(blank=True, null=True)),
                ("split_counts", models.JSONField(blank=True, default=dict)),
                (
                    "certification_status",
                    models.CharField(
                        choices=[
                            ("none", "None"),
                            ("pending", "Pending"),
                            ("certifying", "Certifying"),
                            ("certified", "Certified"),
                            ("rejected", "Rejected"),
                        ],
                        default="none",
                        max_length=16,
                    ),
                ),
                ("certification_report", models.JSONField(blank=True, null=True)),
                (
                    "answer_exposure",
                    models.CharField(
                        choices=[
                            ("withheld", "Held-out answers are only on the platform"),
                            ("public_upstream", "Answers are public upstream"),
                        ],
                        max_length=16,
                    ),
                ),
                ("withheld_globs", models.JSONField(blank=True, default=list)),
                ("preview", models.JSONField(blank=True, default=dict)),
                (
                    "environment_digest",
                    models.CharField(blank=True, default="", max_length=71),
                ),
                (
                    "suite_digest",
                    models.CharField(blank=True, default="", max_length=71),
                ),
                (
                    "object_key",
                    models.CharField(blank=True, default="", max_length=1024),
                ),
                ("certified_at", models.DateTimeField(blank=True, null=True)),
                ("published_at", models.DateTimeField(blank=True, null=True)),
                ("yanked_at", models.DateTimeField(blank=True, null=True)),
                (
                    "yanked_reason",
                    models.CharField(blank=True, default="", max_length=280),
                ),
                (
                    "certification_job",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.hostedharnessjob",
                    ),
                ),
                (
                    "entry",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="versions",
                        to="simulate.envhubentry",
                    ),
                ),
                (
                    "environment_release",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.harnessenvironmentrelease",
                    ),
                ),
                (
                    "parent_version",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="forks",
                        to="simulate.envhubversion",
                    ),
                ),
                (
                    "public_suite_release",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.harnesssuiterelease",
                    ),
                ),
                (
                    "submitted_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "suite_release",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.harnesssuiterelease",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_env_hub_version",
            },
        ),
        migrations.AddField(
            model_name="envhubentry",
            name="latest_version",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="simulate.envhubversion",
            ),
        ),
        migrations.AddIndex(
            model_name="envhubentry",
            index=models.Index(
                fields=["visibility", "status"], name="idx_envhub_entry_vis_status"
            ),
        ),
        migrations.AddIndex(
            model_name="envhubentry",
            index=models.Index(
                fields=["owner_org", "status"], name="idx_envhub_entry_org_status"
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubentry",
            constraint=models.UniqueConstraint(
                fields=("publisher", "name"), name="uniq_envhub_entry_ref"
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubentry",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("owner_org__isnull", False), ("visibility", "private")),
                    models.Q(
                        ("owner_org__isnull", True),
                        ("owner_workspace__isnull", True),
                        ("visibility", "public"),
                    ),
                    _connector="OR",
                ),
                name="envhub_entry_owner_iff_private",
            ),
        ),
        migrations.AddIndex(
            model_name="envhubversion",
            index=models.Index(
                fields=["entry", "-semver_key"], name="idx_envhub_version_entry"
            ),
        ),
        migrations.AddIndex(
            model_name="envhubversion",
            index=models.Index(
                fields=["suite_digest"], name="idx_envhub_version_suite"
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubversion",
            constraint=models.UniqueConstraint(
                fields=("entry", "version"), name="uniq_envhub_version"
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "version__regex",
                        "^(0|[1-9][0-9]{0,5})\\.(0|[1-9][0-9]{0,5})\\.(0|[1-9][0-9]{0,5})$",
                    )
                ),
                name="envhub_version_strict_semver",
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("license_spdx__in", ["", "UNVERIFIED", "NOASSERTION"]),
                    _negated=True,
                ),
                name="envhub_version_license_known",
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("byo_only", False),
                    models.Q(("commercial_safe", False), ("object_key", "")),
                    _connector="OR",
                ),
                name="envhub_version_byo_has_no_bytes",
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("certification_status", "certified"), _negated=True),
                    models.Q(
                        ("certified_at__isnull", False),
                        models.Q(("environment_digest", ""), _negated=True),
                        models.Q(("suite_digest", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="envhub_version_certified_digests",
            ),
        ),
        migrations.AddConstraint(
            model_name="envhubversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("object_key", ""),
                    models.Q(("package_digest", ""), _negated=True),
                    _connector="OR",
                ),
                name="envhub_version_object_key_requires_package_digest",
            ),
        ),
    ]
