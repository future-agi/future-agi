from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction and keeps
    # simulate_agent_definition readable and writable while building.
    atomic = False

    dependencies = [
        ("simulate", "0189_merge_0188_rl_metering_and_0188_sdk_prompt_lineage"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="agentdefinition",
            index=models.Index(
                condition=models.Q(("deleted", False)),
                fields=["organization", "-updated_at", "-created_at", "-id"],
                name="idx_agent_def_org_updated",
            ),
        ),
    ]
