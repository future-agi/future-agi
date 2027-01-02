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


@pytest.mark.integration
def test_failing_org_does_not_block_tool_calls_or_mcp_usage_in_same_batch(organization):
    other_org = Organization.objects.create(name="Other Organization Mixed")
    batch = [
        _entry("bad-payload-org", organization),
        _entry("transient-fail-org", other_org),
        {"kind": "tool_call", "event_id": "tc-1"},
        {"kind": "mcp_call", "event_id": "mcp-1"},
    ]
    seen_tool_calls = []
    seen_mcp_calls = []

    def fail_by_org(org, objects):
        if org.id == organization.id:
            raise ValueError("bad field")
        raise OperationalError("temporary db error")

    with (
        patch.object(log_ingestion, "_save_request_logs", fail_by_org),
        patch(
            "agentcc.services.mcp_tool_call_ingestion.ingest",
            side_effect=lambda items: seen_tool_calls.extend(items) or len(items),
        ),
        patch(
            "agentcc.services.mcp_usage_ingestion.ingest_mcp_call_usage",
            side_effect=lambda items: seen_mcp_calls.extend(items) or len(items),
        ),
        pytest.raises(OperationalError, match="temporary db error"),
    ):
        log_ingestion.ingest_request_logs(batch)

    assert seen_tool_calls == [{"kind": "tool_call", "event_id": "tc-1"}]
    assert seen_mcp_calls == [{"kind": "mcp_call", "event_id": "mcp-1"}]


@pytest.mark.integration
def test_tool_call_value_error_does_not_skip_mcp_usage_or_downgrade_org_error(
    organization,
):
    batch = [
        _entry("org-op-error", organization),
        {"kind": "tool_call", "event_id": "tc-bad"},
        {"kind": "mcp_call", "event_id": "mcp-ok"},
    ]
    seen_mcp_calls = []

    with (
        patch.object(
            log_ingestion,
            "_save_request_logs",
            side_effect=OperationalError("db blip"),
        ),
        patch(
            "agentcc.services.mcp_tool_call_ingestion.ingest",
            side_effect=ValueError("bad tool call"),
        ),
        patch(
            "agentcc.services.mcp_usage_ingestion.ingest_mcp_call_usage",
            side_effect=lambda items: seen_mcp_calls.extend(items) or len(items),
        ),
        pytest.raises(OperationalError, match="db blip"),
    ):
        log_ingestion.ingest_request_logs(batch)

    assert seen_mcp_calls == [{"kind": "mcp_call", "event_id": "mcp-ok"}]
