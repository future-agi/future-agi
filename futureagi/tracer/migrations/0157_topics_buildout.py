import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


# The Topics buildout: new settings, topic and review-item columns, the Topic
# facts tables (facts, assignments, centroids, map layouts and points), and
# choice-only changes to topic edits, alert monitors and change markers.
# Written by hand; the choice changes emit no SQL.
#
# 0156_topics_models runs these right after it creates the tables they change,
# so no later migration alters a table this branch created
# (deploy/update/UPDATE_SAFETY.md). This migration keeps its place in the
# graph and does nothing.
BUILDOUT_OPERATIONS = [
        migrations.AddField(
            model_name="topicconfig", name="basic_only",
            field=models.BooleanField(default=False),
        ),
        # ── TopicConfig ────────────────────────────────────────────────────
        migrations.AddField(
            model_name="topicconfig",
            name="unit",
            field=models.CharField(
                choices=[("sessions", "Sessions"), ("traces", "Traces")],
                default="sessions",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="environment",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="reading_model",
            field=models.CharField(
                choices=[
                    ("fast", "Fast"),
                    ("balanced", "Balanced"),
                    ("thorough", "Thorough"),
                ],
                default="fast",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="reading_mode",
            field=models.CharField(
                choices=[("model", "Model"), ("basic", "Basic")],
                default="model",
                max_length=8,
            ),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="credit_cap",
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="paused_reason",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="embed_model",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="enabled_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="last_refit_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="last_layout_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="topicconfig",
            name="max_rereads",
            field=models.PositiveSmallIntegerField(default=2),
        ),
        # ── Topic ──────────────────────────────────────────────────────────
        migrations.AddField(
            model_name="topic",
            name="position",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="topic",
            name="root_cause",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="topic",
            name="expected_handoff",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="topic",
            name="named_by",
            field=models.CharField(
                choices=[
                    ("model", "Model"),
                    ("keywords", "Keywords"),
                    ("human", "Human"),
                ],
                default="model",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="topic",
            name="sort_progress",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="topic",
            name="examples",
            field=models.JSONField(blank=True, default=list),
        ),
        # ── TopicReviewItem ────────────────────────────────────────────────
        migrations.AddField(
            model_name="topicreviewitem",
            name="description",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="topicreviewitem",
            name="centroid",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="topicreviewitem",
            name="embed_model",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="topicreviewitem",
            name="merge_suggestion",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="review_suggestions",
                to="tracer.topic",
            ),
        ),
        # ── TopicEdit.op (choices only) ────────────────────────────────────
        migrations.AlterField(
            model_name="topicedit",
            name="op",
            field=models.CharField(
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
                    ("unmerge", "Unmerge"),
                    ("reorder", "Reorder"),
                    ("mark_handoff", "Mark hand-off"),
                    ("undo", "Undo"),
                ],
                max_length=16,
            ),
        ),
        # ── New tables ─────────────────────────────────────────────────────
        migrations.CreateModel(
            name="TopicSessionFact",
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
                    "unit",
                    models.CharField(
                        choices=[("sessions", "Sessions"), ("traces", "Traces")],
                        default="sessions",
                        max_length=16,
                    ),
                ),
                ("unit_id", models.CharField(max_length=128)),
                ("user_id", models.CharField(blank=True, default="", max_length=255)),
                (
                    "started_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                (
                    "last_seen_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                ("summary", models.TextField(blank=True, default="")),
                ("lens_readings", models.JSONField(blank=True, default=dict)),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("resolved", "Resolved"),
                            ("partially_resolved", "Partially resolved"),
                            ("escalated", "Escalated"),
                            ("unresolved", "Unresolved"),
                            ("abandoned", "Abandoned"),
                            ("unclear", "Unclear"),
                        ],
                        default="unclear",
                        max_length=24,
                    ),
                ),
                ("sentiment", models.SmallIntegerField(blank=True, null=True)),
                (
                    "feeling",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("satisfied", "Satisfied"),
                            ("neutral", "Neutral"),
                            ("confused", "Confused"),
                            ("frustrated", "Frustrated"),
                        ],
                        default="",
                        max_length=12,
                    ),
                ),
                ("failure_present", models.BooleanField(default=False)),
                (
                    "failure_mode",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("signals", models.JSONField(blank=True, default=dict)),
                ("no_tool", models.BooleanField(default=False)),
                ("silent_failure", models.BooleanField(default=False)),
                ("language", models.CharField(blank=True, default="", max_length=16)),
                ("quotes", models.JSONField(blank=True, default=list)),
                ("broke_turn", models.IntegerField(blank=True, null=True)),
                ("metrics", models.JSONField(blank=True, default=dict)),
                ("attrs", models.JSONField(blank=True, default=dict)),
                ("evals", models.JSONField(blank=True, default=dict)),
                ("embeddings", models.JSONField(blank=True, default=dict)),
                (
                    "embed_model",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                (
                    "reading_mode",
                    models.CharField(
                        choices=[("model", "Model"), ("basic", "Basic")],
                        default="model",
                        max_length=8,
                    ),
                ),
                ("reads", models.PositiveSmallIntegerField(default=1)),
                (
                    "read_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_facts",
                        to="tracer.project",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_session_fact",
                "ordering": ["-started_at"],
                "indexes": [
                    models.Index(
                        fields=["project", "started_at"],
                        name="topic_fact_proj_start_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(deleted=False),
                        fields=("project", "unit", "unit_id"),
                        name="topic_fact_unit_unique",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="TopicAssignment",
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
                ("unit_id", models.CharField(max_length=128)),
                (
                    "started_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                ("distance", models.FloatField(blank=True, null=True)),
                (
                    "assigned_by",
                    models.CharField(
                        choices=[
                            ("centroid", "Centroid"),
                            ("refit", "Refit"),
                            ("human", "Human"),
                            ("label", "Label"),
                        ],
                        default="centroid",
                        max_length=8,
                    ),
                ),
                ("taxonomy_version", models.PositiveIntegerField(default=0)),
                (
                    "fact",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="assignments",
                        to="tracer.topicsessionfact",
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_assignments",
                        to="tracer.project",
                    ),
                ),
                (
                    "sub_topic",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="sub_assignments",
                        to="tracer.topic",
                    ),
                ),
                (
                    "topic",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="assignments",
                        to="tracer.topic",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_assignment",
                "ordering": ["-started_at"],
                "indexes": [
                    models.Index(
                        fields=["project", "lens", "topic", "started_at"],
                        name="topic_asg_lens_topic_idx",
                    ),
                    models.Index(
                        fields=["project", "unit_id"],
                        name="topic_asg_proj_unit_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(deleted=False),
                        fields=("project", "lens", "fact"),
                        name="topic_assignment_unique",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="TopicCentroid",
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
                ("taxonomy_version", models.PositiveIntegerField()),
                ("vector", models.JSONField(blank=True, default=list)),
                ("member_count", models.PositiveIntegerField(default=0)),
                (
                    "embed_model",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("frozen_at", models.DateTimeField(blank=True, null=True)),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_centroids",
                        to="tracer.project",
                    ),
                ),
                (
                    "topic",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="centroids",
                        to="tracer.topic",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_centroid",
                "ordering": ["-created_at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("project", "lens", "taxonomy_version", "topic"),
                        name="topic_centroid_unique",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="TopicMapLayout",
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
                ("layout_version", models.CharField(max_length=64)),
                ("scheme", models.CharField(blank=True, default="", max_length=64)),
                (
                    "computed_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                ("point_count", models.PositiveIntegerField(default=0)),
                ("sessions_per_point", models.PositiveIntegerField(default=1)),
                ("bounds", models.JSONField(blank=True, default=dict)),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_map_layouts",
                        to="tracer.project",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_map_layout",
                "ordering": ["-computed_at"],
                "indexes": [
                    models.Index(
                        fields=["project", "lens", "computed_at"],
                        name="topic_layout_lens_at_idx",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="TopicMapPoint",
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
                ("unit_id", models.CharField(max_length=128)),
                ("x", models.FloatField(default=0.0)),
                ("y", models.FloatField(default=0.0)),
                ("z", models.FloatField(default=0.0)),
                ("placed", models.BooleanField(default=False)),
                (
                    "layout_version",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                (
                    "fact",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="map_points",
                        to="tracer.topicsessionfact",
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_map_points",
                        to="tracer.project",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_map_point",
                "ordering": ["-created_at"],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(deleted=False),
                        fields=("project", "lens", "fact"),
                        name="topic_map_point_unique",
                    ),
                ],
            },
        ),
        # ── Choice-only changes on other models (no SQL) ───────────────────
        migrations.AlterField(
            model_name="useralertmonitor",
            name="metric_type",
            field=models.CharField(
                choices=[
                    ("count_of_errors", "Count of errors"),
                    (
                        "error_rates_for_function_calling",
                        "Error rates for function calling",
                    ),
                    ("error_free_session_rates", "Error free session rates"),
                    ("service_provider_error_rates", "Service provider error rates"),
                    ("llm_api_failure_rates", "LLM API failure rates"),
                    ("span_response_time", "Span response time"),
                    ("llm_response_time", "LLM response time"),
                    ("token_usage", "Token usage"),
                    ("daily_tokens_spent", "Daily tokens spent"),
                    ("monthly_tokens_spent", "Monthly tokens spent"),
                    ("evaluation_metrics", "Evaluation metrics"),
                    ("derived_metric", "Derived metric"),
                    ("topic_measure", "Topic measure"),
                    ("topic_volume", "Topic volume"),
                    ("topic_new", "New topic"),
                ],
                max_length=100,
            ),
        ),
        migrations.AlterField(
            model_name="changemarker",
            name="kind",
            field=models.CharField(
                choices=[
                    ("release", "Release"),
                    ("expected", "Expected"),
                    ("prompt", "Prompt"),
                    ("model", "Model"),
                    ("tool", "Tool"),
                    ("kb", "Knowledge base"),
                    ("gateway", "Gateway"),
                    ("eval", "Eval"),
                    ("traffic", "Kinds of requests"),
                    ("other", "Other"),
                ],
                default="release",
                max_length=16,
            ),
        ),
]


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0156_topics_models"),
    ]

    operations: list = []
