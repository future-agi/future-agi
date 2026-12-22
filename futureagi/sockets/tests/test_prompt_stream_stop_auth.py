"""Regression tests for PromptStreamConsumer stop authorization and scoping."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from model_hub.utils.websocket_direct_manager import WebSocketDirectManager
from sockets.prompt_stream_consumer import (
    TEMPLATE_NOT_FOUND_MESSAGE,
    WS_CLOSE_CODE_PERMISSION_DENIED,
    PromptStreamConsumer,
)
from sockets.workspace_access import PERMISSION_DENIED, WorkspaceAccessResult


def _make_consumer(access_result: WorkspaceAccessResult, *, session_uuid="sess-1"):
    consumer = PromptStreamConsumer()
    consumer.user = MagicMock(id="user-1")
    consumer.workspace_id = "ws-a"
    consumer.session_uuid = session_uuid
    consumer.channel_name = "chan-1"
    consumer.channel_layer = MagicMock()
    consumer.scope = {}
    consumer.sent_frames = []
    consumer.close = AsyncMock()

    async def _send_json(payload):
        consumer.sent_frames.append(payload)

    consumer.send_json = _send_json

    gate = MagicMock()
    gate.resolve = AsyncMock(return_value=access_result)
    consumer._access_gate = MagicMock(return_value=gate)

    ws_manager = MagicMock()
    ws_manager.set_stop_streaming = AsyncMock()
    ws_manager.set_stop_improve_prompt = AsyncMock()
    ws_manager.set_stop_generate_prompt = AsyncMock()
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

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def _fake_exec(content, template_id, *, resolved=None):
            started.set()
            await release.wait()

        consumer.execute_template_async = _fake_exec
        await consumer.handle_run_template({"template_id": "tpl-a", "version": "v1"})
        await started.wait()
        consumer.sent_frames.clear()

        await consumer.handle_stop_streaming({"template_id": "tpl-a", "version": "v1"})
        release.set()
        await asyncio.gather(*list(consumer._tasks))

    asyncio.run(scenario())

    ws_manager.set_stop_streaming.assert_awaited_once_with("tpl-a", "v1")
    assert len(consumer.sent_frames) == 1
    assert consumer.sent_frames[0]["type"] == "stop_acknowledged"


def test_workspace_check_runs_before_execution_started_and_task_scheduling():
    denied = WorkspaceAccessResult(
        workspace=None,
        org_id=None,
        reason=PERMISSION_DENIED,
        message="You do not have permission to use this workspace.",
    )
    for method, payload in (
        ("handle_run_template", {"template_id": "tpl-a", "version": "v1"}),
        (
            "handle_improve_prompt",
            {"existing_prompt": "Hi", "improvement_requirements": "Short"},
        ),
        ("handle_generate_prompt", {"statement": "Summarize text"}),
    ):
        consumer, _ = _make_consumer(denied)
        asyncio.run(getattr(consumer, method)(payload))

        assert not consumer._tasks
        assert not consumer._active_runs
        assert [f["type"] for f in consumer.sent_frames] == ["error"]
        consumer.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)


def test_stop_rejected_for_other_connection_or_finished_run(monkeypatch):
    ws_a = SimpleNamespace(id="ws-a", organization_id="org-1", is_default=False)
    allowed = WorkspaceAccessResult(workspace=ws_a, org_id="org-1")
    consumer_a, mgr_a = _make_consumer(allowed, session_uuid="sess-a")
    consumer_b, mgr_b = _make_consumer(allowed, session_uuid="sess-b")

    tpl_in_ws_a = SimpleNamespace(
        id="tpl-a", organization_id="org-1", workspace_id="ws-a"
    )
    monkeypatch.setattr(
        "sockets.prompt_stream_consumer.PromptTemplate.objects.get",
        lambda **kw: tpl_in_ws_a,
    )

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def _fake_exec(content, template_id, *, resolved=None):
            started.set()
            await release.wait()

        consumer_a.execute_template_async = _fake_exec
        await consumer_a.handle_run_template({"template_id": "tpl-a", "version": "v1"})
        await started.wait()

        # Connection B cannot stop Connection A's active run.
        await consumer_b.handle_stop_streaming(
            {"template_id": "tpl-a", "version": "v1"}
        )
        mgr_b.set_stop_streaming.assert_not_awaited()
        assert consumer_b.sent_frames[-1]["type"] == "error"

        # Once Connection A's run finishes, stopping it is also rejected.
        release.set()
        await asyncio.gather(*list(consumer_a._tasks))
        consumer_a.sent_frames.clear()
        await consumer_a.handle_stop_streaming(
            {"template_id": "tpl-a", "version": "v1"}
        )
        mgr_a.set_stop_streaming.assert_not_awaited()
        assert consumer_a.sent_frames[-1]["type"] == "error"

    asyncio.run(scenario())


def test_stop_improve_and_generate_require_active_run_on_same_connection():
    ws_a = SimpleNamespace(id="ws-a", organization_id="org-1", is_default=False)
    allowed = WorkspaceAccessResult(workspace=ws_a, org_id="org-1")
    consumer, ws_manager = _make_consumer(allowed)

    asyncio.run(consumer.handle_stop_improve_prompt({"improve_id": "improve_other"}))
    asyncio.run(
        consumer.handle_stop_generate_prompt({"generation_id": "generate_other"})
    )

    ws_manager.set_stop_improve_prompt.assert_not_awaited()
    ws_manager.set_stop_generate_prompt.assert_not_awaited()
    assert [f["type"] for f in consumer.sent_frames] == ["error", "error"]


def test_stop_flags_are_isolated_per_connection_session(monkeypatch):
    store = {}
    fake_cache = SimpleNamespace(
        get=lambda k: store.get(k),
        set=lambda k, v, timeout=None: store.__setitem__(k, v),
        delete=lambda k: store.pop(k, None),
    )
    monkeypatch.setattr("model_hub.utils.websocket_direct_manager.cache", fake_cache)

    mgr_a = WebSocketDirectManager(
        organization_id="org-1",
        channel_name="chan-a",
        session_uuid="sess-a",
        channel_layer=None,
    )
    mgr_b = WebSocketDirectManager(
        organization_id="org-1",
        channel_name="chan-b",
        session_uuid="sess-b",
        channel_layer=None,
    )

    async def scenario():
        await mgr_a.set_stop_streaming("tpl-a", "v1")
        assert await mgr_a.is_streaming_stopped("tpl-a", "v1") is True
        assert await mgr_b.is_streaming_stopped("tpl-a", "v1") is False

        await mgr_a.set_stop_improve_prompt("imp-1")
        assert await mgr_a.is_improve_prompt_stopped("imp-1") is True
        assert await mgr_b.is_improve_prompt_stopped("imp-1") is False

        await mgr_a.set_stop_generate_prompt("gen-1")
        assert await mgr_a.is_generate_prompt_stopped("gen-1") is True
        assert await mgr_b.is_generate_prompt_stopped("gen-1") is False

        await mgr_a.cleanup_streaming_data("tpl-a", "v1")
        assert await mgr_a.is_streaming_stopped("tpl-a", "v1") is False

    asyncio.run(scenario())
