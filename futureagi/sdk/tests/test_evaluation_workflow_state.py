"""Unit tests for sdk.utils.evaluation_workflow_state.workflow_state."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.service import RPCError, RPCStatusCode

from sdk.utils.evaluation_workflow_state import (
    ABSENT,
    RUNNING,
    UNKNOWN,
    workflow_id_state,
    workflow_state,
)

EVAL_ID = "11111111-1111-1111-1111-111111111111"


def _client(describe=None, describe_error=None):
    handle = MagicMock()
    handle.describe = AsyncMock(return_value=describe, side_effect=describe_error)
    client = MagicMock()
    client.get_workflow_handle.return_value = handle
    return client


def _run(get_client):
    with (
        patch("tfc.temporal.common.client.get_client", get_client),
        patch(
            "tfc.temporal.common.client._run_async_in_sync_context",
            side_effect=lambda fn: asyncio.run(fn()),
        ),
    ):
        return workflow_state(EVAL_ID)


def _status(name):
    return SimpleNamespace(status=SimpleNamespace(name=name))


def test_not_found_is_absent():
    err = RPCError("nf", RPCStatusCode.NOT_FOUND, b"")
    assert _run(AsyncMock(return_value=_client(describe_error=err))) == ABSENT


def test_unavailable_is_unknown():
    err = RPCError("down", RPCStatusCode.UNAVAILABLE, b"")
    assert _run(AsyncMock(return_value=_client(describe_error=err))) == UNKNOWN


def test_plain_exception_from_get_client_is_unknown():
    assert _run(AsyncMock(side_effect=RuntimeError("no client"))) == UNKNOWN


def test_plain_exception_from_describe_is_unknown():
    client = _client(describe_error=RuntimeError("boom"))
    assert _run(AsyncMock(return_value=client)) == UNKNOWN


def test_running_workflow_is_running():
    client = _client(describe=_status("RUNNING"))
    assert _run(AsyncMock(return_value=client)) == RUNNING


@pytest.mark.parametrize("name", ["COMPLETED", "FAILED", "TERMINATED"])
def test_closed_workflow_is_absent(name):
    client = _client(describe=_status(name))
    assert _run(AsyncMock(return_value=client)) == ABSENT


def test_workflow_id_state_queries_arbitrary_batch_workflow_id():
    batch_wf_id = "evaluation-batch-sdk-1234abcd"
    client = _client(describe=_status("RUNNING"))
    with (
        patch("tfc.temporal.common.client.get_client", AsyncMock(return_value=client)),
        patch(
            "tfc.temporal.common.client._run_async_in_sync_context",
            side_effect=lambda fn: asyncio.run(fn()),
        ),
    ):
        assert workflow_id_state(batch_wf_id) == RUNNING

    client.get_workflow_handle.assert_called_once_with(batch_wf_id)

    err = RPCError("nf", RPCStatusCode.NOT_FOUND, b"")
    absent_client = _client(describe_error=err)
    with (
        patch(
            "tfc.temporal.common.client.get_client",
            AsyncMock(return_value=absent_client),
        ),
        patch(
            "tfc.temporal.common.client._run_async_in_sync_context",
            side_effect=lambda fn: asyncio.run(fn()),
        ),
    ):
        assert workflow_id_state(batch_wf_id) == ABSENT
