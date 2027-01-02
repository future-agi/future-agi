"""Regression tests for Falcon socket close idempotency, stop scoping, and post-close frame drop."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ee.falcon_ai.consumers import (
    WORKSPACE_ACCESS_CLOSE_CODE,
    FalconAIConsumer,
)

pytestmark = pytest.mark.unit


def _make_consumer() -> FalconAIConsumer:
    consumer = FalconAIConsumer()
    consumer._close_sent = False
    consumer._refused = False
    consumer._workspace_closed = False
    consumer._agent_runs = set()
    consumer._agent_task = None
    consumer._reconnected_conversation_id = None
    consumer._explicit_workspace_unavailable = False
    consumer.user = SimpleNamespace(id="user-1")
    consumer.workspace = SimpleNamespace(id="ws-1")
    return consumer


@pytest.mark.asyncio
async def test_ensure_workspace_sends_at_most_one_close_when_already_closing():
    consumer = _make_consumer()
    consumer._close_sent = True
    consumer._workspace_still_allowed = AsyncMock(return_value=False)
    consumer.close = AsyncMock()
    consumer._stop_all_agent_runs = AsyncMock()

    allowed = await consumer._ensure_workspace()

    assert allowed is False
    consumer.close.assert_not_awaited()
    consumer._stop_all_agent_runs.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_workspace_stops_agent_runs_even_if_close_raises():
    consumer = _make_consumer()
    consumer._workspace_still_allowed = AsyncMock(return_value=False)
    consumer.close = AsyncMock(side_effect=RuntimeError("socket already closed"))
    consumer._stop_all_agent_runs = AsyncMock()

    with pytest.raises(RuntimeError, match="socket already closed"):
        await consumer._ensure_workspace()

    consumer.close.assert_awaited_once_with(code=WORKSPACE_ACCESS_CLOSE_CODE)
    consumer._stop_all_agent_runs.assert_awaited_once()


@pytest.mark.asyncio
async def test_websocket_receive_drops_frames_after_workspace_access_close():
    consumer = _make_consumer()
    consumer._workspace_still_allowed = AsyncMock(return_value=False)
    consumer._stop_all_agent_runs = AsyncMock()
    consumer.base_send = AsyncMock()

    # Let FalconAIConsumer.close run so _close_sent flips to True as in production.
    allowed = await consumer._ensure_workspace()
    assert allowed is False
    assert consumer._close_sent is True

    consumer.receive_json = AsyncMock()
    await consumer.websocket_receive(
        {"type": "websocket.receive", "text": '{"type":"chat"}'}
    )
    consumer.receive_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_stop_does_not_cancel_different_conversation_task():
    consumer = _make_consumer()
    running_task = MagicMock()
    running_task.done.return_value = False
    running_task._run_source_id = "conv-A"
    consumer._agent_task = running_task
    consumer._cancel_agent_task = AsyncMock()
    consumer.send_json = AsyncMock()
    consumer._ensure_workspace = AsyncMock(return_value=True)
    consumer._owns_conversation = AsyncMock(return_value=False)

    await consumer._handle_stop({"type": "stop", "conversation_id": "conv-B"})
    consumer._cancel_agent_task.assert_not_awaited()

    await consumer._handle_stop({"type": "stop", "conversation_id": "conv-A"})
    consumer._cancel_agent_task.assert_awaited_once()
    consumer.send_json.assert_awaited_once_with(
        {"type": "stopped", "data": {"conversation_id": "conv-A"}}
    )
