from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from agentcc.models import AgentccRequestLog

T0 = datetime(2026, 12, 1, 12, tzinfo=UTC)

pytestmark = [pytest.mark.integration, pytest.mark.api]


def test_logs_without_an_ordering_are_listed_by_start_time_then_id(
    auth_client, organization, workspace
):
    # Stored newest first, and the same start time for three of them.
    minutes_before = {"newest": 0, "tie-c": 1, "tie-b": 1, "tie-a": 1, "oldest": 2}
    for number, (request_id, minutes) in enumerate(minutes_before.items()):
        AgentccRequestLog.objects.create(
            id=UUID(int=100 - number),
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

    assert listed == list(minutes_before)
