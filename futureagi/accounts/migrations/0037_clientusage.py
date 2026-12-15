import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0036_merge_platform_emit_and_invite_accepted_by"),
    ]

    operations = [
        migrations.CreateModel(
            name="ClientUsage",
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
                ("client_id", models.CharField(max_length=40)),
                ("version", models.CharField(blank=True, default="", max_length=32)),
                ("first_seen_at", models.DateTimeField()),
                ("last_seen_at", models.DateTimeField()),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="client_usages",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["workspace", "-last_seen_at"],
                        name="idx_client_usage_ws_last_seen",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("workspace", "client_id", "version"),
                        name="uniq_client_usage",
                    )
                ],
            },
        ),
    ]
