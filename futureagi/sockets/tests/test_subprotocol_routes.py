"""Prompt-stream and simulation sockets authenticate with the subprotocol offer.

Sockets go through the production JWT middleware and URL router with real
access tokens, as in test_membership_revalidation.py. The credential travels in
the ``fi.auth.v1`` / ``bearer.<token>`` offer; non-secret parameters such as
test_id and workspace_id stay in the query string and must still reach the
consumers. The legacy ``?token=`` handshake keeps working and is counted by a
structured log event that names the path only.
"""

import asyncio
import json
from unittest.mock import AsyncMock, call, patch
from urllib.parse import quote
from uuid import uuid4

import pytest
from channels.routing import URLRouter

from accounts.services.token_service import issue_tokens
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from sockets.routing import websocket_urlpatterns
from sockets.simulation_consumer import SimulationUpdateConsumer
from tfc.middleware.jwt_auth import (
    AUTH_PROTOCOL,
    INVALID_TOKEN_CLOSE_CODE,
    LIVE_RUN_INVALID_TOKEN_CLOSE_CODE,
    QUERY_TOKEN_AUTH_EVENT,
    QUERY_TOKEN_REFUSED_EVENT,
    JWTAuthMiddleware,
)

pytestmark = pytest.mark.django_db(transaction=True)

APPLICATION = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))
SIMULATION = "/ws/simulation-updates/"
PROMPT_STREAM = "/ws/prompt-stream/"


@pytest.fixture(autouse=True)
def process_channel_layer(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }


def access_token(user):
    return issue_tokens(user)["access"]


def offer(token):
    """The subprotocol offer the browser helper sends for ``token``."""

    return [AUTH_PROTOCOL, "bearer." + quote(token, safe="")]


def query_token_events(logger):
    return [
        entry
        for entry in logger.info.call_args_list
        if entry.args[:1] == (QUERY_TOKEN_AUTH_EVENT,)
    ]


async def publish_simulation_update(org, test_id):
    """Publish once one socket listens on the test's channel; return the message."""

    import redis.asyncio as aioredis
    from django.conf import settings

    channel = f"simulation_updates:{org.pk}:{test_id}"
    message = {"type": "simulation_update", "data": {"marker": uuid4().hex}}
    client = aioredis.from_url(settings.REDIS_URL)
    try:
        for _ in range(200):
            [(_, listening)] = await client.pubsub_numsub(channel)
            if listening >= 1:
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("simulation socket did not subscribe")
        await client.publish(channel, json.dumps(message))
    finally:
        await client.aclose()
    return message


def test_simulation_socket_uses_the_subprotocol_and_keeps_test_id(user):
    org = user.organization
    token = access_token(user)
    test_id = str(uuid4())
    query = f"test_id={test_id}&organization_id={org.pk}"

    async def run():
        socket = WebsocketCommunicator(
            APPLICATION, f"{SIMULATION}?{query}", subprotocols=offer(token)
        )
        assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
        try:
            # The consumer subscribes to the channel named by test_id, so a
            # delivered update proves the query parameter reached it.
            message = await publish_simulation_update(org, test_id)
            assert await socket.receive_json_from(timeout=10) == message
        finally:
            await socket.disconnect()

    with patch("tfc.middleware.jwt_auth.logger") as logger:
        asyncio.run(run())
    assert query_token_events(logger) == []


def test_prompt_stream_uses_the_subprotocol_and_keeps_workspace_id(user, workspace):
    token = access_token(user)
    seen = []

    class RecordingGate:
        """Record the workspace the consumer resolves; resolve nothing."""

        def __init__(self, *, user, workspace_id, auth_scope):
            seen.append(workspace_id)

        async def resolve_org_for_stop(self):
            return None

    async def run():
        socket = WebsocketCommunicator(
            APPLICATION,
            f"{PROMPT_STREAM}?workspace_id={workspace.pk}",
            subprotocols=offer(token),
        )
        assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
        try:
            await socket.send_json_to(
                {"type": "stop_streaming", "template_id": "t", "version": "v1"}
            )
            frame = await socket.receive_json_from(timeout=10)
            assert frame["type"] == "error"
        finally:
            await socket.disconnect()

    with (
        patch("sockets.prompt_stream_consumer.WorkspaceAccessGate", RecordingGate),
        patch("tfc.middleware.jwt_auth.logger") as logger,
    ):
        asyncio.run(run())
    assert seen == [str(workspace.pk)]
    assert query_token_events(logger) == []


@pytest.mark.parametrize("path", [SIMULATION, PROMPT_STREAM])
def test_query_token_is_refused_by_default_and_logged_by_path_only(
    user, workspace, path
):
    token = access_token(user)
    query = (
        f"token={quote(token, safe='')}&test_id={uuid4()}"
        f"&organization_id={user.organization_id}&workspace_id={workspace.pk}"
    )

    async def run():
        socket = WebsocketCommunicator(APPLICATION, f"{path}?{query}")
        assert await socket.connect(timeout=10) == (True, None)
        closed = await socket.receive_output(timeout=10)
        assert closed["type"] == "websocket.close"
        assert closed["code"] == INVALID_TOKEN_CLOSE_CODE
        await socket.wait()

    with (
        patch.object(SimulationUpdateConsumer, "_subscribe_redis", AsyncMock()),
        patch("tfc.middleware.jwt_auth.logger") as logger,
    ):
        asyncio.run(run())
    assert call(QUERY_TOKEN_REFUSED_EVENT, path=path) in logger.warning.mock_calls
    logged = repr(logger.mock_calls)
    assert token not in logged
    assert quote(token, safe="") not in logged


@pytest.mark.parametrize("path", [SIMULATION, PROMPT_STREAM])
def test_query_token_legacy_opt_in_still_connects_and_is_counted_by_path_only(
    settings, user, workspace, path
):
    settings.WS_ALLOW_QUERY_TOKEN_AUTH = True
    token = access_token(user)
    query = (
        f"token={quote(token, safe='')}&test_id={uuid4()}"
        f"&organization_id={user.organization_id}&workspace_id={workspace.pk}"
    )

    async def run():
        socket = WebsocketCommunicator(APPLICATION, f"{path}?{query}")
        assert await socket.connect(timeout=10) == (True, None)
        await socket.disconnect()

    with (
        patch.object(SimulationUpdateConsumer, "_subscribe_redis", AsyncMock()),
        patch("tfc.middleware.jwt_auth.logger") as logger,
    ):
        asyncio.run(run())
    assert query_token_events(logger) == [call(QUERY_TOKEN_AUTH_EVENT, path=path)]
    logged = repr(logger.mock_calls)
    assert token not in logged
    assert quote(token, safe="") not in logged


@pytest.mark.parametrize("path", [SIMULATION, PROMPT_STREAM])
def test_refused_subprotocol_token_gets_the_invalid_token_close_code(path):
    async def run():
        socket = WebsocketCommunicator(
            APPLICATION,
            f"{path}?test_id=synthetic-test&workspace_id=synthetic-workspace",
            subprotocols=offer("synthetic-invalid-token"),
        )
        assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
        closed = await socket.receive_output(timeout=10)
        assert closed["type"] == "websocket.close"
        assert closed["code"] == INVALID_TOKEN_CLOSE_CODE
        await socket.wait()

    with patch("tfc.middleware.jwt_auth.logger") as logger:
        asyncio.run(run())
    assert query_token_events(logger) == []


def test_live_run_socket_uses_subprotocol_and_refuses_invalid_token_with_4401():
    live_run_path = f"/ws/simulate/runs/{uuid4()}/"

    async def run():
        socket = WebsocketCommunicator(
            APPLICATION,
            live_run_path,
            subprotocols=offer("synthetic-invalid-token"),
        )
        assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
        closed = await socket.receive_output(timeout=10)
        assert closed["type"] == "websocket.close"
        assert closed["code"] == LIVE_RUN_INVALID_TOKEN_CLOSE_CODE
        await socket.wait()

    with patch("tfc.middleware.jwt_auth.logger") as logger:
        asyncio.run(run())
    assert query_token_events(logger) == []


def test_live_run_socket_rejects_query_string_token_without_subprotocol(user):
    token = access_token(user)
    live_run_path = f"/ws/simulate/runs/{uuid4()}/?token={quote(token, safe='')}"

    async def run():
        socket = WebsocketCommunicator(APPLICATION, live_run_path)
        assert await socket.connect(timeout=10) == (True, None)
        closed = await socket.receive_output(timeout=10)
        assert closed["type"] == "websocket.close"
        assert closed["code"] == LIVE_RUN_INVALID_TOKEN_CLOSE_CODE
        await socket.wait()

    with patch("tfc.middleware.jwt_auth.logger") as logger:
        asyncio.run(run())
    assert query_token_events(logger) == []


def test_epoch_socket_uses_the_subprotocol_and_receives_channel_layer_update(
    user, workspace
):
    from simulate.utils.websocket_notifications import notify_epoch_update

    org = user.organization
    token = access_token(user)
    query = f"scope=epochs&workspace_id={workspace.pk}&organization_id={org.pk}"
    fix_run_id = str(uuid4())
    env_id = str(uuid4())

    async def run():
        socket = WebsocketCommunicator(
            APPLICATION, f"{SIMULATION}?{query}", subprotocols=offer(token)
        )
        assert await socket.connect(timeout=10) == (True, AUTH_PROTOCOL)
        try:
            await asyncio.to_thread(
                notify_epoch_update,
                fix_run_id=fix_run_id,
                organization_id=org.pk,
                environment_id=env_id,
                workspace_id=workspace.pk,
                event="stage_changed",
                state="running",
                stage="diagnose",
                step="diagnose",
            )
            received = await socket.receive_json_from(timeout=10)
            assert received == {
                "type": "epoch_update",
                "data": {
                    "event": "stage_changed",
                    "fix_run_id": fix_run_id,
                    "environment_id": env_id,
                    "workspace_id": str(workspace.pk),
                    "state": "running",
                    "stage": "diagnose",
                    "step": "diagnose",
                    "queue": None,
                    "eval_grading": None,
                },
            }
        finally:
            await socket.disconnect()

    with patch("tfc.middleware.jwt_auth.logger") as logger:
        asyncio.run(run())
    assert query_token_events(logger) == []
