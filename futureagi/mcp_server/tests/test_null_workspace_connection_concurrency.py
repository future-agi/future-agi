"""Tests for NULL-workspace MCPConnection uniqueness and concurrency-safe lookup."""

from unittest.mock import MagicMock, patch

from django.db import IntegrityError

from mcp_server.models.connection import MCPConnection
from mcp_server.usage_helpers import get_or_create_connection


def test_mcp_connection_defines_null_workspace_unique_constraint():
    names = {c.name for c in MCPConnection._meta.constraints}
    assert "unique_mcp_connection_per_user_workspace" in names
    assert "unique_mcp_connection_per_user_org_null_workspace" in names


def test_get_or_create_connection_recovers_from_concurrent_integrity_error():
    user = MagicMock(name="user")
    org = MagicMock(name="org")
    existing = MagicMock(name="existing_conn")

    qs_first = MagicMock()
    qs_first.order_by.return_value.first.return_value = None
    qs_second = MagicMock()
    qs_second.order_by.return_value.first.return_value = existing

    with (
        patch.object(
            MCPConnection.no_workspace_objects,
            "filter",
            side_effect=[qs_first, qs_second],
        ) as mock_filter,
        patch.object(
            MCPConnection.no_workspace_objects,
            "create",
            side_effect=IntegrityError("duplicate key"),
        ),
        patch(
            "mcp_server.usage_helpers.MCPToolGroupConfig.no_workspace_objects.get_or_create",
            return_value=(MagicMock(), False),
        ) as mock_tool_cfg,
        patch("django.db.transaction.atomic"),
    ):
        conn = get_or_create_connection(user, org, None, connection_mode="remote")

    assert conn is existing
    # Both lookups include organization and workspace__isnull=True
    for call in mock_filter.call_args_list:
        assert call.kwargs["user"] is user
        assert call.kwargs["organization"] is org
        assert call.kwargs["workspace__isnull"] is True
        assert call.kwargs["deleted"] is False
    mock_tool_cfg.assert_called_once_with(connection=existing)
