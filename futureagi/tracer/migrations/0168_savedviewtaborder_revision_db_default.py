"""Add SavedViewTabOrder with revision carrying a database-level default=1.

Mirrors 0162 (SavedView.revision db_default=1) for the per-user saved-view
tab order. The table is new and starts empty: this migration rewrites no
existing table and moves no data. ``revision`` has ``db_default=1``, so
rows inserted by a build that does not know the column still get revision 1.
Reversing it drops only this new table.
"""

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0048_merge_0047_auth_scope_revision_and_0047_ssostepupstate"),
        ("tracer", "0167_merge_0162_savedview_revision_and_0166"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="SavedViewTabOrder",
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
                    "tab_type",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("traces", "Traces"),
                            ("spans", "Spans"),
                            ("voice", "Voice"),
                            ("imagine", "Imagine"),
                            ("users", "Users"),
                            ("user_detail", "User Detail"),
                            ("sessions", "Sessions"),
                            ("trace_drawer", "Trace drawer"),
                        ],
                        max_length=20,
                        null=True,
                    ),
                ),
                ("order", models.JSONField(blank=True, default=list)),
                ("revision", models.PositiveIntegerField(db_default=1, default=1)),
                (
                    "project",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="saved_view_tab_orders",
                        to="tracer.project",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="saved_view_tab_orders",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="saved_view_tab_orders",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_saved_view_tab_order",
                "indexes": [
                    models.Index(
                        fields=["user", "workspace", "project"],
                        name="tracer_save_user_id_d05e60_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(
                            ("deleted", False), ("project__isnull", False)
                        ),
                        fields=("user", "workspace", "project"),
                        name="unique_saved_view_tab_order_per_user_project",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(
                            ("deleted", False), ("project__isnull", True)
                        ),
                        fields=("user", "workspace", "tab_type"),
                        name="unique_saved_view_tab_order_per_user_workspace_tab",
                    ),
                ],
            },
        ),
    ]
