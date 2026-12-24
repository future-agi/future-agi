"""
One gateway log batch carries several orgs. A failure while ingesting one org
must not stop the others, and must still fail the batch so the gateway resends.
"""

from unittest.mock import patch

import pytest
from django.db import OperationalError

from accounts.models import Organization
from agentcc.models import AgentccRequestLog
from agentcc.services import log_ingestion


def _entry(request_id, org):
    return {
        "request_id": request_id,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        "metadata": {"org_id": str(org.id)},
    }


def _stored_request_ids():
    return sorted(
        AgentccRequestLog.no_workspace_objects.values_list("request_id", flat=True)
    )


@pytest.mark.integration
def test_one_orgs_failure_does_not_abandon_the_orgs_after_it(organization):
    other_org = Organization.objects.create(name="Other Organization")
    # Orgs are ingested in first-seen order, so the failing one goes first.
    batch = [_entry("failing-1", organization), _entry("other-1", other_org)]
    save = log_ingestion._save_request_logs

    def fail_first_org(org, objects):
        if org.id == organization.id:
            raise OperationalError("connection lost")
        save(org, objects)

    with patch.object(log_ingestion, "_save_request_logs", fail_first_org):
        with pytest.raises(OperationalError):
            log_ingestion.ingest_request_logs(batch)

    assert _stored_request_ids() == ["other-1"]

    # The gateway resends the whole batch: only the missing row is added.
    assert log_ingestion.ingest_request_logs(batch) == 1
    assert _stored_request_ids() == ["failing-1", "other-1"]
