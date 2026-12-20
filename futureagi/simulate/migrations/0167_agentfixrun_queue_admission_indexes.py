# Generated manually; verified with manage.py makemigrations --check

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("simulate", "0166_harnessimageworldinspection_artifact_sources"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="agentfixrun",
            index=models.Index(
                condition=models.Q(("deleted", False), ("state", "queued")),
                fields=["created_at", "id"],
                name="idx_agent_fix_queued_fifo",
            ),
        ),
        AddIndexConcurrently(
            model_name="agentfixrun",
            index=models.Index(
                condition=models.Q(
                    ("deleted", False),
                    ("state__in", ["queued", "running", "stopping"]),
                ),
                fields=["organization", "state"],
                name="idx_agent_fix_org_active",
            ),
        ),
    ]
