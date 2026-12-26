"""Find one agent run, or the requests of one budget scope, without reading the log.

Two partial indexes on agentcc_request_log, built while the table stays in use. An
interrupted build is dropped and made again when ``migrate`` runs again
(``tfc.db.concurrent_indexes``).
"""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["index"],
    "tables": ["postgres:agentcc_request_log"],
    "mitigation": (
        "Uses AddIndexConcurrently with atomic=False in an isolated migration to build "
        "two partial indexes on agentcc_request_log, (organization_id, agent_run_id) "
        "WHERE agent_run_id IS NOT NULL and (organization_id, budget_scope) WHERE "
        "budget_scope IS NOT NULL, without blocking reads or writes. An interrupted "
        "build is dropped and made again when migrate runs again "
        "(tfc.db.concurrent_indexes). Rehearsed on 10 million rows (4.7 GB) with 200 "
        "inserts a second beside it: built in 16 and 8 seconds, no insert during the "
        "build took over 50 ms."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/16938#discussion_r5059906981",
    "large_volume_rehearsal": True,
}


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
