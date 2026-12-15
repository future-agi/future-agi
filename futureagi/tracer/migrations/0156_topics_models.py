import uuid
from importlib import import_module

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """New tables for Topics settings, taxonomy versions, topics, edits and
    review items."""

    dependencies = [
        ("tracer", "0155_merge_why_explainer_and_error_feed_rca"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="TopicConfig",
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
                ("enabled", models.BooleanField(default=False)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("off", "Off"),
                            ("previewing", "Previewing"),
                            ("backfilling", "Backfilling"),
                            ("live", "Live"),
                            ("paused_credits", "Paused for credits"),
                        ],
                        default="off",
                        max_length=16,
                    ),
                ),
                ("lenses", models.JSONField(blank=True, default=list)),
                ("scope_filters", models.JSONField(blank=True, default=list)),
                ("coverage_rate", models.FloatField(default=1.0)),
                ("readiness_s", models.PositiveIntegerField(default=600)),
                ("redact_pii", models.BooleanField(default=False)),
                (
                    "naming_language",
                    models.CharField(blank=True, default="", max_length=32),
                ),
                ("last_swept_at", models.DateTimeField(blank=True, null=True)),
                ("backfill_progress", models.JSONField(blank=True, default=dict)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="topic_configs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "project",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_config",
                        to="tracer.project",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_config",
                "ordering": ["-created_at"],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(coverage_rate__gte=0, coverage_rate__lte=1),
                        name="topic_config_coverage_range",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="TopicTaxonomyVersion",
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
                ("lens", models.CharField(max_length=64)),
                ("version", models.PositiveIntegerField()),
                ("frozen_at", models.DateTimeField(blank=True, null=True)),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("setup", "Setup"),
                            ("refit", "Refit"),
                            ("human", "Human"),
                        ],
                        default="setup",
                        max_length=16,
                    ),
                ),
                ("centroid_count", models.PositiveIntegerField(default=0)),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_taxonomy_versions",
                        to="tracer.project",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_taxonomy_version",
                "ordering": ["-created_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=["project", "lens", "version"],
                        name="topic_taxonomy_version_unique",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="Topic",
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
                ("lens", models.CharField(max_length=64)),
                ("name", models.CharField(max_length=255)),
                ("description", models.TextField(blank=True, default="")),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("active", "Active"),
                            ("candidate", "Candidate"),
                            ("hidden", "Hidden"),
                            ("merged", "Merged"),
                        ],
                        default="active",
                        max_length=16,
                    ),
                ),
                ("human_locked", models.BooleanField(default=False)),
                (
                    "origin",
                    models.CharField(
                        choices=[
                            ("discovered", "Discovered"),
                            ("user", "User"),
                            ("insights", "Insights"),
                            ("ask", "Ask"),
                            ("review", "Review"),
                        ],
                        default="discovered",
                        max_length=16,
                    ),
                ),
                ("origin_ref", models.JSONField(blank=True, default=dict)),
                (
                    "created_version",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                ("first_seen_at", models.DateTimeField(blank=True, null=True)),
                (
                    "merged_into",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="merged_topics",
                        to="tracer.topic",
                    ),
                ),
                (
                    "parent",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="children",
                        to="tracer.topic",
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topics",
                        to="tracer.project",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["project", "lens", "status"],
                        name="topic_project_lens_status_idx",
                    ),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=(
                            ~models.Q(status="merged")
                            | models.Q(merged_into__isnull=False)
                        ),
                        name="topic_merged_needs_target",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="TopicEdit",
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
                ("lens", models.CharField(max_length=64)),
                (
                    "op",
                    models.CharField(
                        choices=[
                            ("rename", "Rename"),
                            ("merge", "Merge"),
                            ("hide", "Hide"),
                            ("unhide", "Unhide"),
                            ("split", "Split"),
                            ("add", "Add"),
                            ("move_session", "Move session"),
                            ("accept", "Accept"),
                            ("ignore", "Ignore"),
                        ],
                        max_length=16,
                    ),
                ),
                ("payload", models.JSONField(blank=True, default=dict)),
                ("at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "taxonomy_version",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                (
                    "actor",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="topic_edits",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_edits",
                        to="tracer.project",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_edit",
                "ordering": ["-at"],
                "indexes": [
                    models.Index(
                        fields=["project", "lens", "at"],
                        name="topic_edit_project_lens_at_idx",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="TopicReviewItem",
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
                ("lens", models.CharField(max_length=64)),
                (
                    "centroid_ref",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("proposed_name", models.CharField(max_length=255)),
                ("sessions", models.PositiveIntegerField(default=0)),
                ("first_seen", models.DateTimeField(blank=True, null=True)),
                ("daily", models.JSONField(blank=True, default=list)),
                ("quotes", models.JSONField(blank=True, default=list)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("open", "Open"),
                            ("accepted", "Accepted"),
                            ("merged", "Merged"),
                            ("ignored", "Ignored"),
                        ],
                        default="open",
                        max_length=16,
                    ),
                ),
                ("decided_at", models.DateTimeField(blank=True, null=True)),
                (
                    "decided_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="topic_review_decisions",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_review_items",
                        to="tracer.project",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_review_item",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["project", "lens", "state"],
                        name="topic_review_proj_lens_st_idx",
                    ),
                ],
            },
        ),
        # The Topics buildout, run here where its tables are created
        # (0157_topics_buildout keeps its place in the graph and does nothing).
        *import_module("tracer.migrations.0157_topics_buildout").BUILDOUT_OPERATIONS,
    ]
