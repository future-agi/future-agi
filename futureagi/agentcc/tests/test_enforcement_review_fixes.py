"""Regression tests for denied-call request-log retention and counts."""

from datetime import timedelta

import pytest
from django.utils import timezone

from agentcc.models import AgentccRequestLog, AgentccToolCall
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.tests.test_enforcement_denied_rows import denied_entry
from agentcc.tests.test_enforcement_denied_rows import gateway_key as gateway_key
from agentcc.tests.test_mcp_tool_call_ingestion import request_entry, tool_call_entry


@pytest.mark.integration
def test_old_denied_call_keeps_telemetry_but_not_request_log(gateway_key, organization):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        privacy={"retention": {"request_log_days": 7}},
    )
    event_id = "tc-denied-retention"
    record = denied_entry(
        organization,
        event_id,
        started_at=(timezone.now() - timedelta(days=10)).isoformat(),
    )

    added = ingest_request_logs([record])

    assert AgentccToolCall.objects.filter(event_id=event_id).exists()
    assert not AgentccRequestLog.no_workspace_objects.filter(
        request_id=f"mcp_{event_id}"
    ).exists()
    assert added == 0


@pytest.mark.integration
def test_ingested_count_includes_new_denied_request_log(gateway_key, organization):
    records = [
        request_entry("req-denied-count"),
        denied_entry(organization, "tc-denied-count"),
        tool_call_entry(organization, event_id="tc-success-count", outcome="success"),
    ]

    assert ingest_request_logs(records) == 2
    assert ingest_request_logs(records) == 0
    assert set(
        AgentccRequestLog.no_workspace_objects.filter(
            organization=organization
        ).values_list("request_id", flat=True)
    ) == {"req-denied-count", "mcp_tc-denied-count"}
