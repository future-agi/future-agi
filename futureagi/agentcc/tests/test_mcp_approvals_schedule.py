"""Production Temporal schedule registration tests for MCP approval audit reconciliation."""

from unittest.mock import patch

from tfc.temporal.common import registry
from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
from tfc.temporal.schedules import (
    AGENTCC_MCP_APPROVAL_SCHEDULES,
    ALL_SCHEDULES,
    agentcc_mcp_approvals,
    get_all_schedules,
)


def test_mcp_approval_reconciliation_schedule_is_registered():
    by_id = {cfg.schedule_id: cfg for cfg in ALL_SCHEDULES}
    assert "agentcc-mcp-approvals-reconcile" in by_id
    cfg = by_id["agentcc-mcp-approvals-reconcile"]
    assert cfg.activity_name == "reconcile_agentcc_mcp_approvals_activity"
    assert cfg.interval_seconds == 60
    assert cfg.queue == "default"

    all_ids = {c.schedule_id for c in get_all_schedules()}
    assert "agentcc-mcp-approvals-reconcile" in all_ids
    assert AGENTCC_MCP_APPROVAL_SCHEDULES == [cfg]


def test_mcp_approval_reconciliation_activity_is_in_worker_registry():
    assert (
        "tfc.temporal.schedules.agentcc_mcp_approvals"
        in registry.TEMPORAL_ACTIVITY_MODULES
    )
    registry._import_temporal_activity_modules()
    assert "reconcile_agentcc_mcp_approvals_activity" in _ACTIVITY_REGISTRY


def test_mcp_approval_reconciliation_activity_delegates_to_reconcile_task():
    expected = {"enabled": True, "orgs": 2, "projected": 3, "expired": 1, "errors": 0}
    with patch(
        "agentcc.approval_tasks.reconcile_mcp_approvals",
        return_value=expected,
    ) as mock_reconcile:
        result = agentcc_mcp_approvals.reconcile_agentcc_mcp_approvals_activity._original_func()
    assert result == expected
    mock_reconcile.assert_called_once_with()
