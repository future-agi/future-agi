"""Tests for MCP tool call Pricing V2 usage event emission."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from mcp_server import usage_helpers


def test_record_usage_emits_mcp_byo_calls_usage_event():
    org_id = uuid4()
    ws_id = uuid4()
    rec_id = uuid4()
    session = SimpleNamespace(
        organization=MagicMock(),
        organization_id=org_id,
        workspace=MagicMock(),
        workspace_id=ws_id,
        user=MagicMock(),
    )
    fake_record = SimpleNamespace(id=rec_id)
    emitted = []

    with (
        patch.object(
            usage_helpers.MCPUsageRecord.objects, "create", return_value=fake_record
        ),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        usage_helpers.record_usage(
            session,
            tool_name="list_projects",
            tool_group="observe",
            params={"limit": 10},
            status="ok",
            error_msg=None,
            latency_ms=42,
        )

    assert len(emitted) == 1
    ev = emitted[0]
    assert ev.org_id == str(org_id)
    assert ev.event_type == "mcp_byo_calls"
    assert ev.amount == 1
    assert ev.properties["tool_name"] == "list_projects"
    assert ev.properties["workspace_id"] == str(ws_id)


def test_record_usage_does_not_fail_when_emitter_raises():
    session = SimpleNamespace(
        organization=MagicMock(),
        organization_id=uuid4(),
        workspace=MagicMock(),
        workspace_id=uuid4(),
        user=MagicMock(),
    )
    with (
        patch.object(
            usage_helpers.MCPUsageRecord.objects,
            "create",
            return_value=SimpleNamespace(id=uuid4()),
        ),
        patch("ee.usage.services.emitter.emit", side_effect=RuntimeError("redis down")),
    ):
        usage_helpers.record_usage(
            session,
            tool_name="list_projects",
            tool_group="observe",
            params={},
            status="ok",
            error_msg=None,
            latency_ms=10,
        )
