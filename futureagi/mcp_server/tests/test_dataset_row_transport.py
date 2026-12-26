"""Verify dataset row validation at the authenticated MCP protocol boundary."""

import json
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.db import DatabaseError, connections

from mcp_server.models.session import MCPSession
from mcp_server.tests.test_streamable_transport import (
    protocol_client as protocol_client,
)
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = pytest.mark.django_db(transaction=True)


def _dataset_id(user, workspace):
    dataset = Dataset.objects.create(
        name="MCP row validation",
        user=user,
        organization=workspace.organization,
        workspace=workspace,
    )
    Column.objects.create(
        dataset=dataset,
        name="trace_id",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    return str(dataset.id)


def test_stdio_row_append_succeeds_when_usage_insert_fails(
    auth_client, user, workspace
):
    dataset_id = _dataset_id(user, workspace)
    row = {"cells": [{"column_name": "trace_id", "value": "first"}]}
    with (
        patch(
            "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
            None,
        ),
        patch(
            "mcp_server.views.transport.record_usage",
            side_effect=[DatabaseError("audit unavailable"), None],
        ) as audit,
    ):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": "add_dataset_rows",
                "params": {"dataset_id": dataset_id, "rows": [row]},
            },
            format="json",
        )

    assert response.status_code == 200, response.content
    expected_receipt = "Successfully added 1 row(s)"
    assert response.data["result"]["is_error"] is False
    assert response.data["result"]["data"] == expected_receipt
    assert json.loads(response.data["result"]["content"]) == expected_receipt
    assert Row.objects.filter(dataset_id=dataset_id).count() == 1
    assert Cell.objects.get(dataset_id=dataset_id).value == "first"
    session = MCPSession.objects.get(pk=response.data["session_id"])
    assert (session.tool_call_count, session.error_count) == (1, 0)
    audit.assert_called_once()


@pytest.mark.asyncio
async def test_streamable_call_succeeds_when_usage_insert_fails(
    sync_thread_connections_closed, protocol_client, user
):
    """A usage-recording failure is logged, not surfaced as a tool error,
    and must not drop the session counters either."""
    with patch(
        "mcp_server.usage_helpers.record_usage",
        side_effect=DatabaseError("audit unavailable"),
    ) as audit:
        async with protocol_client() as client:
            result = await client.call_tool("whoami", {})

    assert result.isError is False
    assert result.structuredContent["id"] == str(user.id)
    audit.assert_called_once()

    @sync_to_async
    def counters():
        session = (
            MCPSession.objects.filter(transport="streamable_http")
            .order_by("-started_at", "-pk")
            .first()
        )
        return session.tool_call_count, session.error_count

    assert await counters() == (1, 0)


@pytest.fixture
async def sync_thread_connections_closed():
    """Close the connections the test's ORM calls opened on asgiref's shared sync thread.

    Without an outer sync context, ``sync_to_async`` runs every thread-sensitive call on one
    process-wide thread. A connection left open there outlives this test: the next test on
    the worker that reaches that thread (``database_sync_to_async`` checks the connection
    first) touches the database without access and fails.
    """
    yield
    await sync_to_async(connections.close_all)()


def test_stdio_row_append_preserves_validation_error_when_usage_insert_fails(
    auth_client, user, workspace
):
    dataset_id = _dataset_id(user, workspace)
    valid = {"cells": [{"column_name": "trace_id", "value": "first"}]}
    invalid = {"cells": [{"column_name": "missing", "value": "lost"}]}
    with (
        patch(
            "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
            None,
        ),
        patch(
            "mcp_server.views.transport.record_usage",
            side_effect=[DatabaseError("audit unavailable"), None],
        ) as audit,
    ):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": "add_dataset_rows",
                "params": {"dataset_id": dataset_id, "rows": [valid, invalid]},
            },
            format="json",
        )

    assert response.status_code == 400, response.content
    assert response.data["status"] is False
    assert "unknown or non-writable columns: missing" in response.data["message"]
    assert Row.objects.filter(dataset_id=dataset_id).count() == 0
    session = MCPSession.objects.get(user=user, workspace=workspace)
    assert (session.tool_call_count, session.error_count) == (1, 1)
    audit.assert_called_once()


@pytest.mark.asyncio
async def test_mcp_rejects_invalid_rows_and_preserves_75_valid_rows(
    sync_thread_connections_closed, protocol_client, user, workspace
):
    @sync_to_async
    def contents(dataset_id):
        return (
            Row.objects.filter(dataset_id=dataset_id).count(),
            list(
                Cell.objects.filter(dataset_id=dataset_id)
                .order_by("row__order")
                .values_list("value", flat=True)
            ),
        )

    dataset_id = await sync_to_async(_dataset_id)(user, workspace)
    valid = {"cells": [{"column_name": "trace_id", "value": "first"}]}
    invalid_rows = [
        {"trace_id": "legacy flat row"},
        {"cells": [{"column_name": "trace_id", "values": "typo"}]},
        {"cells": [{"column_name": "missing", "value": "lost"}]},
        {
            "cells": [
                {"column_name": "trace_id", "value": "first"},
                {"column_name": "trace_id", "value": "second"},
            ]
        },
    ]
    with patch(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request", None
    ):
        async with protocol_client() as client:
            for invalid in invalid_rows:
                rejected = await client.call_tool(
                    "add_dataset_rows",
                    {
                        "dataset_id": dataset_id,
                        "rows": [valid, invalid],
                    },
                )
                assert rejected.isError, rejected
                assert await contents(dataset_id) == (0, [])

            expected = [f"trace-{i}" for i in range(75)]
            accepted = await client.call_tool(
                "add_dataset_rows",
                {
                    "dataset_id": dataset_id,
                    "rows": [
                        {"cells": [{"column_name": "trace_id", "value": value}]}
                        for value in expected
                    ],
                },
            )
            assert not accepted.isError, accepted
            assert await contents(dataset_id) == (75, expected)

            rejected = await client.call_tool(
                "add_dataset_rows",
                {
                    "dataset_id": dataset_id,
                    "rows": [valid, invalid_rows[2]],
                },
            )
            assert rejected.isError, rejected
            assert await contents(dataset_id) == (75, expected)
