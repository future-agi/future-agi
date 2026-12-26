"""Find one agent run, or the requests of one budget scope, without reading the log.

Two partial indexes on agentcc_request_log, built while the table stays in use. An
interrupted build is dropped and made again when ``migrate`` runs again
(``tfc.db.concurrent_indexes``).
"""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction. A plain CREATE INDEX
    # would keep the gateway's request logs from being stored while it runs.
    atomic = False

    dependencies = [
        ("prism", "0066_agentcc_saved_log_retention"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="agentccrequestlog",
            index=models.Index(
                condition=models.Q(("agent_run_id__isnull", False)),
                fields=["organization", "agent_run_id"],
                name="agentcc_req_org_run_idx",
            ),
        ),
        AddIndexConcurrently(
            model_name="agentccrequestlog",
            index=models.Index(
                condition=models.Q(("budget_scope__isnull", False)),
                fields=["organization", "budget_scope"],
                name="agentcc_req_org_scope_idx",
            ),
        ),
    ]
