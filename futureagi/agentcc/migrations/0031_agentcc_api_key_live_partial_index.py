from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction and avoids
    # blocking writes while indexing active API keys for bulk sync.
    atomic = False

    dependencies = [
        ("prism", "0030_guardrail_policy_runs_on_gateway"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="agentccapikey",
            index=models.Index(
                condition=models.Q(("deleted", False), ("status", "active")),
                fields=["id"],
                include=["expires_at", "key_hash"],
                name="agentcc_apikey_live_id_idx",
            ),
        ),
    ]
