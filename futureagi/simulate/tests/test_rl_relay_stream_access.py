"""RL episode relay streams stop once the requester's membership ends."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.http import StreamingHttpResponse

from accounts.stream_access import arecheck_access
from simulate.services import rl_sessions
from simulate.views.rl_front_door import EpisodeRelayView


def _collect_async(stream):
    async def _run():
        items = []
        async for chunk in stream:
            items.append(chunk)
        return items

    return asyncio.run(_run())


@pytest.mark.unit
def test_arecheck_access_stops_and_closes_source_when_membership_ends(
    settings,
) -> None:
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    closed = False
    allowed = iter([True, False])

    async def source():
        nonlocal closed
        try:
            yield b"chunk-1"
            yield b"chunk-2"
            yield b"chunk-3"
        finally:
            closed = True

    chunks = _collect_async(arecheck_access(source(), lambda: next(allowed, False)))
    assert chunks == []
    assert closed is True


@pytest.mark.unit
def test_relay_stops_streaming_and_closes_upstream_when_membership_ends(
    settings,
) -> None:
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    org_id = uuid4()
    session = SimpleNamespace(id=uuid4(), organization_id=org_id)
    request = SimpleNamespace(user=SimpleNamespace(pk=uuid4()), workspace=None)

    upstream = MagicMock()
    upstream.status_code = 200
    upstream.headers = {"Content-Type": "text/event-stream"}
    upstream.iter_content.return_value = iter([b"data: one\n\n", b"data: two\n\n"])

    checks = iter([True, True, False])

    with (
        patch.object(
            rl_sessions,
            "_send_upstream",
            return_value=(upstream, b"", False),
        ),
        patch(
            "accounts.stream_access.request_access_is_current",
            side_effect=lambda *_a, **_kw: next(checks, False),
        ),
        patch(
            "accounts.stream_access._reads_every_workspace_at_start",
            return_value=False,
        ),
    ):
        response = rl_sessions.relay(
            session,
            "POST",
            "env/call",
            b"{}",
            request=request,
        )
        assert isinstance(response, StreamingHttpResponse)
        received = _collect_async(response)

    assert received == [b"data: one\n\n"]
    upstream.close.assert_called_once()


@pytest.mark.unit
def test_relay_completes_while_member_remains_active(settings) -> None:
    settings.STREAM_ACCESS_RECHECK_SECONDS = 0
    org_id = uuid4()
    session = SimpleNamespace(id=uuid4(), organization_id=org_id)
    request = SimpleNamespace(user=SimpleNamespace(pk=uuid4()), workspace=None)

    upstream = MagicMock()
    upstream.status_code = 200
    upstream.headers = {"Content-Type": "application/json"}
    upstream.iter_content.return_value = iter([b'{"ok":', b"true}"])

    with (
        patch.object(
            rl_sessions,
            "_send_upstream",
            return_value=(upstream, b"", False),
        ),
        patch(
            "accounts.stream_access.request_access_is_current",
            return_value=True,
        ),
        patch(
            "accounts.stream_access._reads_every_workspace_at_start",
            return_value=False,
        ),
        patch.object(rl_sessions, "record_call") as record_call,
    ):
        response = rl_sessions.relay(
            session,
            "POST",
            "env/call",
            b"{}",
            request=request,
        )
        received = _collect_async(response)

    assert received == [b'{"ok":', b"true}"]
    record_call.assert_called_once_with(session.id, b"{}", b'{"ok":true}')
    upstream.close.assert_called_once()


@pytest.mark.unit
def test_episode_relay_view_forwards_request_to_relay() -> None:
    session = SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        state=rl_sessions.RlSession.State.READY,
    )
    playable = SimpleNamespace(name="demo")
    request = SimpleNamespace(
        method="POST",
        GET={},
        headers={"Accept": "text/event-stream"},
        body=b"{}",
    )
    sentinel = StreamingHttpResponse(iter([b"ok"]))

    with (
        patch("simulate.views.rl_front_door._sid", return_value="sid-1"),
        patch.object(rl_sessions, "live_session", return_value=session),
        patch("simulate.views.rl_front_door._session_environment"),
        patch.object(rl_sessions.Playable, "of_session", return_value=playable),
        patch.object(rl_sessions, "verify_request_pin"),
        patch("simulate.views.rl_front_door.request_body", return_value=b"{}"),
        patch.object(rl_sessions, "relay", return_value=sentinel) as mock_relay,
    ):
        resp = EpisodeRelayView()._relay(request, "call")

    assert resp is sentinel
    assert mock_relay.call_args.kwargs["request"] is request
