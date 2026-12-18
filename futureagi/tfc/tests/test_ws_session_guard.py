"""Offline unit tests for tfc.middleware.ws_session_guard.SessionGuard."""

from __future__ import annotations

import asyncio

from tfc.middleware.ws_session_guard import WS_CLOSE_SESSION_ENDED, SessionGuard


def test_session_guard_closes_idle_socket_when_session_ends():
    async def scenario():
        checks = 0
        sent = []
        disconnected = asyncio.Event()

        async def is_live(token_id, user_id, organization_id=None):
            nonlocal checks
            checks += 1
            return checks < 2

        async def receive():
            await asyncio.sleep(5)
            return {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            sent.append(message)

        async def app(scope, app_receive, app_send):
            assert scope["session_guard"] is guard
            await app_send({"type": "websocket.accept"})
            msg = await app_receive()
            if msg.get("type") == "websocket.disconnect":
                disconnected.set()

        guard = SessionGuard("tok-1", "user-1", interval=0.02, is_live=is_live)
        await asyncio.wait_for(guard.run(app, {}, receive, send), timeout=2.0)
        assert guard.ended is True
        assert guard.closed is True
        assert disconnected.is_set()
        assert {"type": "websocket.close", "code": WS_CLOSE_SESSION_ENDED} in sent

    asyncio.run(scenario())


def test_session_guard_survives_transient_check_error_and_serves_org():
    async def scenario():
        seen_orgs = []
        sent = []

        async def is_live(token_id, user_id, organization_id=None):
            seen_orgs.append(organization_id)
            if len(seen_orgs) == 1:
                raise RuntimeError("db temporarily unreachable")
            return False

        async def receive():
            await asyncio.sleep(5)
            return {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            sent.append(message)

        async def app(scope, app_receive, app_send):
            scope["session_guard"].serve_organization("org-42")
            await app_send({"type": "websocket.accept"})
            await app_receive()

        guard = SessionGuard("tok-2", "user-2", interval=0.02, is_live=is_live)
        await asyncio.wait_for(guard.run(app, {}, receive, send), timeout=2.0)
        assert seen_orgs == ["org-42", "org-42"]
        assert {"type": "websocket.close", "code": WS_CLOSE_SESSION_ENDED} in sent

    asyncio.run(scenario())


def test_session_guard_drops_late_frames_after_close():
    async def scenario():
        sent = []

        async def is_live(token_id, user_id, organization_id=None):
            return True

        async def receive():
            await asyncio.sleep(5)
            return {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            sent.append(message)

        async def app(scope, app_receive, app_send):
            await app_send({"type": "websocket.accept"})
            await app_send({"type": "websocket.close", "code": 1000})
            await app_send({"type": "websocket.send", "text": "must-not-send"})

        guard = SessionGuard("tok-3", "user-3", interval=10.0, is_live=is_live)
        await asyncio.wait_for(guard.run(app, {}, receive, send), timeout=2.0)
        assert [m["type"] for m in sent] == ["websocket.accept", "websocket.close"]

    asyncio.run(scenario())
