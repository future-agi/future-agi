"""The guardrail logs include requests with a check the gateway skipped.

The gateway counts, in a request's metadata (guardrail_misconfigured), the
checks it left out because they cannot run as configured. Such a request is
not marked guardrail_triggered, yet it belongs in the guardrail logs.
"""

from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework import status

from agentcc.models import AgentccRequestLog


def _log(organization, workspace, request_id, triggered=False, metadata=None):
    return AgentccRequestLog.objects.create(
        organization=organization,
        workspace=workspace,
        request_id=request_id,
        model="gpt-4o-mini",
        provider="openai",
        status_code=200,
        latency_ms=10,
        cost=Decimal("0"),
        input_tokens=1,
        output_tokens=1,
        total_tokens=2,
        is_error=False,
        guardrail_triggered=triggered,
        metadata=metadata or {},
        started_at=timezone.now(),
    )


@pytest.fixture
def guardrail_logs(organization, workspace):
    _log(organization, workspace, "req-triggered", triggered=True)
    _log(
        organization,
        workspace,
        "req-skipped",
        metadata={"guardrail_misconfigured": "1"},
    )
    _log(organization, workspace, "req-plain", metadata={"team": "synthetic"})


def _request_ids(response):
    assert response.status_code == status.HTTP_200_OK, response.json()
    data = response.json()
    rows = data.get("results", data.get("result", []))
    if isinstance(rows, dict):
        rows = rows.get("results", [])
    return sorted(row["request_id"] for row in rows)


@pytest.mark.integration
@pytest.mark.api
class TestGuardrailActivityFilter:
    def test_includes_skipped_only_requests(self, auth_client, guardrail_logs):
        response = auth_client.get("/agentcc/request-logs/?guardrail_activity=true")
        assert _request_ids(response) == ["req-skipped", "req-triggered"]

    def test_false_excludes_both(self, auth_client, guardrail_logs):
        response = auth_client.get("/agentcc/request-logs/?guardrail_activity=false")
        assert _request_ids(response) == ["req-plain"]

    def test_triggered_filter_is_unchanged(self, auth_client, guardrail_logs):
        response = auth_client.get("/agentcc/request-logs/?guardrail_triggered=true")
        assert _request_ids(response) == ["req-triggered"]
