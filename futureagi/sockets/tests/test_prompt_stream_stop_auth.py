"""Regression tests for PromptStreamConsumer stop authorization."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from sockets.prompt_stream_consumer import (
    TEMPLATE_NOT_FOUND_MESSAGE,
    PromptStreamConsumer,
)
from sockets.workspace_access import PERMISSION_DENIED, WorkspaceAccessResult


@pytest.fixture(autouse=True)
def _no_db_cleanup(monkeypatch):
    monkeypatch.setattr("channels.db.close_old_connections", lambda: None)


def _make_consumer(access_result: WorkspaceAccessResult):
    consumer = PromptStreamConsumer()
    consumer.user = MagicMock(id="user-1")
    consumer.workspace_id = "ws-a"
    consumer.session_uuid = "sess-1"
    consumer.channel_name = "chan-1"
    consumer.channel_layer = MagicMock()
    consumer.scope = {}
    consumer.sent_frames = []

    async def _send_json(payload):
        consumer.sent_frames.append(payload)

    consumer.send_json = _send_json

    gate = MagicMock()
    gate.resolve = AsyncMock(return_value=access_result)
    consumer._access_gate = MagicMock(return_value=gate)

    ws_manager = MagicMock()
    ws_manager.set_stop_streaming = AsyncMock()
    consumer._make_ws_manager = MagicMock(return_value=ws_manager)
    return consumer, ws_manager


def test_stop_streaming_denied_without_workspace_access_leaves_cache_untouched():
    denied = WorkspaceAccessResult(
        workspace=None,
        org_id=None,
        reason=PERMISSION_DENIED,
        message="You do not have permission to use this workspace.",
    )
    consumer, ws_manager = _make_consumer(denied)

    asyncio.run(
        consumer.handle_stop_streaming({"template_id": "tpl-1", "version": "v1"})
    )

    ws_manager.set_stop_streaming.assert_not_awaited()
    assert len(consumer.sent_frames) == 1
    assert consumer.sent_frames[0]["type"] == "error"


def test_stop_streaming_denied_for_other_workspace_template(monkeypatch):
    ws_a = SimpleNamespace(id="ws-a", organization_id="org-1", is_default=False)
    allowed = WorkspaceAccessResult(workspace=ws_a, org_id="org-1")
    consumer, ws_manager = _make_consumer(allowed)

    tpl_in_ws_b = SimpleNamespace(
        id="tpl-b", organization_id="org-1", workspace_id="ws-b"
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.PromptTemplate.objects.get",
        lambda **kw: tpl_in_ws_b,
    )

    asyncio.run(
        consumer.handle_stop_streaming({"template_id": "tpl-b", "version": "v1"})
    )

    ws_manager.set_stop_streaming.assert_not_awaited()
    assert len(consumer.sent_frames) == 1
    assert consumer.sent_frames[0]["type"] == "error"
    assert consumer.sent_frames[0]["message"] == TEMPLATE_NOT_FOUND_MESSAGE


def test_stop_streaming_authorized_writes_stop_flag_and_acknowledges(monkeypatch):
    ws_a = SimpleNamespace(id="ws-a", organization_id="org-1", is_default=False)
    allowed = WorkspaceAccessResult(workspace=ws_a, org_id="org-1")
    consumer, ws_manager = _make_consumer(allowed)

    tpl_in_ws_a = SimpleNamespace(
        id="tpl-a", organization_id="org-1", workspace_id="ws-a"
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.PromptTemplate.objects.get",
        lambda **kw: tpl_in_ws_a,
    )

    asyncio.run(
        consumer.handle_stop_streaming({"template_id": "tpl-a", "version": "v1"})
    )

    ws_manager.set_stop_streaming.assert_awaited_once_with("tpl-a", "v1")
    assert len(consumer.sent_frames) == 1
    assert consumer.sent_frames[0]["type"] == "stop_acknowledged"
