import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0168_savedviewtaborder_revision_db_default"),
    ]

    operations = [
        migrations.CreateModel(
            name="WorkspaceEvalBlockNotification",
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
                (
                    "cause",
                    models.CharField(
                        choices=[
                            ("rate_limit", "Rate limit"),
                            ("insufficient_credits", "Insufficient credits"),
                        ],
                        max_length=32,
                    ),
                ),
                ("last_notified_at", models.DateTimeField(blank=True, null=True)),
                ("pending_since", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="eval_block_notifications",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("workspace", "cause"),
                        name="uniq_workspace_eval_block_notification_cause",
                    )
                ],
            },
        ),
    ]
