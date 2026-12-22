from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from agentcc.models import AgentccRequestLog
from agentcc.services.retention import _delete_expired_request_logs_for_org

T0 = datetime(2026, 12, 1, 12, tzinfo=UTC)

pytestmark = [pytest.mark.integration, pytest.mark.api]


def test_logs_without_an_ordering_are_listed_by_start_time_then_id(
    auth_client, organization, workspace
):
    # Stored newest first, with rising ids and one start time for three of them.
    minutes_before = {"newest": 0, "tie-1": 1, "tie-2": 1, "tie-3": 1, "oldest": 2}
    for number, (request_id, minutes) in enumerate(minutes_before.items()):
        AgentccRequestLog.objects.create(
            id=UUID(int=100 + number),
            organization=organization,
            workspace=workspace,
            request_id=request_id,
            started_at=T0 - timedelta(minutes=minutes),
        )

    listed = []
    for page in (1, 2, 3):
        response = auth_client.get("/agentcc/request-logs/", {"limit": 2, "page": page})
        assert response.status_code == 200, response.content
        listed += [row["request_id"] for row in response.json()["results"]]

    assert listed == ["newest", "tie-3", "tie-2", "tie-1", "oldest"]


def test_the_retention_purge_does_not_sort_the_logs_it_deletes(organization, workspace):
    for request_id, days in (("expired", 40), ("kept", 1)):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id=request_id,
            started_at=T0 - timedelta(days=days),
        )

    with CaptureQueriesContext(connection) as queries:
        deleted = _delete_expired_request_logs_for_org(
            str(organization.id), T0 - timedelta(days=30)
        )

    assert deleted == 1
    assert list(AgentccRequestLog.objects.values_list("request_id", flat=True)) == [
        "kept"
    ]
    assert not [q["sql"] for q in queries if "ORDER BY" in q["sql"]]
