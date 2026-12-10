"""End an open HTTP stream once its requester loses access.

A request's access is checked when it starts, but a streamed response (a file
download, a CSV export) keeps sending after that. ``recheck_access`` runs an
access check again while the body is sent, at most once per interval, and ends
the body as soon as the check fails. The body has to be sent through
``IncrementalStreamingHttpResponse`` for that to hold under ASGI. Open sockets
follow the same rule through ``sockets.membership``.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from functools import partial
from typing import Any, cast

import structlog
from asgiref.sync import sync_to_async
from django.conf import settings
from django.http import StreamingHttpResponse

from sockets.org_scope import organization_membership_is_active

logger = structlog.get_logger(__name__)

# The interval open sockets wait before they read membership again.
DEFAULT_RECHECK_SECONDS = 10

_STREAM_END = object()


def _next_chunk(chunks: Iterator[bytes]) -> bytes | object:
    return next(chunks, _STREAM_END)


class IncrementalStreamingHttpResponse(StreamingHttpResponse):
    """Send a synchronous body one chunk at a time under both WSGI and ASGI.

    Django's ASGI handler collects a synchronous iterator into a list before
    sending the body, so every chunk would be read, and every
    ``recheck_access`` check would run, before the first byte goes out.
    Reading one chunk per worker-thread call sends each chunk as it is read,
    runs the check while the body is being sent, and keeps memory bounded by
    the chunk size instead of the body size.

    Reads run on the request's thread-sensitive worker, the same one Django
    uses for response.close(), so a close after a client disconnect waits for
    the read in progress instead of running during it.
    """

    async def __aiter__(self):
        # Callers only supply synchronous chunks.
        chunks = iter(cast(Iterator[bytes], self.streaming_content))
        read_chunk = sync_to_async(_next_chunk)
        while True:
            chunk = await read_chunk(chunks)
            if chunk is _STREAM_END:
                return
            yield chunk


def recheck_access(
    chunks: Iterable[Any],
    still_allowed: Callable[[], bool],
    *,
    ended: Any = None,
) -> Iterator[Any]:
    """Pass ``chunks`` through while ``still_allowed()`` holds.

    The request's own check counts as the first one. Before each further
    chunk is read, once ``STREAM_ACCESS_RECHECK_SECONDS`` have passed since
    the last check, ``still_allowed()`` runs again. When it returns False the
    stream sends ``ended`` (if one is given) and stops, and ``chunks`` is
    closed. An error raised by the check ends the stream too.
    """
    interval = float(
        getattr(settings, "STREAM_ACCESS_RECHECK_SECONDS", DEFAULT_RECHECK_SECONDS)
    )
    return _rechecked(iter(chunks), still_allowed, interval, ended, time.monotonic())


def _rechecked(
    source: Iterator[Any],
    still_allowed: Callable[[], bool],
    interval: float,
    ended: Any,
    checked_at: float,
) -> Iterator[Any]:
    try:
        while True:
            if time.monotonic() - checked_at >= interval:
                if not still_allowed():
                    logger.info("stream_access_ended")
                    if ended is not None:
                        yield ended
                    return
                checked_at = time.monotonic()
            try:
                chunk = next(source)
            except StopIteration:
                return
            # A slow read may have outlasted the access: check again before
            # the chunk goes out.
            if time.monotonic() - checked_at >= interval:
                if not still_allowed():
                    logger.info("stream_access_ended")
                    if ended is not None:
                        yield ended
                    return
                checked_at = time.monotonic()
            yield chunk
    finally:
        close = getattr(source, "close", None)
        if close is not None:
            close()


async def arecheck_access(
    chunks: AsyncIterator[Any],
    still_allowed: Callable[[], bool],
    *,
    ended: Any = None,
) -> AsyncIterator[Any]:
    """``recheck_access`` for an async body.

    The check is synchronous (it reads the database), so it runs through
    ``sync_to_async`` on the request's worker thread. When it returns False the stream sends
    ``ended`` (if one is given) and stops, and ``chunks`` is closed.
    """
    interval = float(
        getattr(settings, "STREAM_ACCESS_RECHECK_SECONDS", DEFAULT_RECHECK_SECONDS)
    )
    check = sync_to_async(still_allowed)
    checked_at = time.monotonic()
    source = aiter(chunks)
    try:
        while True:
            if time.monotonic() - checked_at >= interval:
                if not await check():
                    logger.info("stream_access_ended")
                    if ended is not None:
                        yield ended
                    return
                checked_at = time.monotonic()
            try:
                chunk = await anext(source)
            except StopAsyncIteration:
                return
            # A slow read may have outlasted the access: check again before
            # the chunk goes out.
            if time.monotonic() - checked_at >= interval:
                if not await check():
                    logger.info("stream_access_ended")
                    if ended is not None:
                        yield ended
                    return
                checked_at = time.monotonic()
            yield chunk
    finally:
        close = getattr(source, "aclose", None)
        if close is not None:
            await close()


def astream_while_member(
    chunks: AsyncIterator[Any], request: Any, organization: Any, *, ended: Any = None
) -> AsyncIterator[Any]:
    """``arecheck_access`` with the request's membership as the check."""
    organization_id = getattr(organization, "pk", organization)
    return arecheck_access(
        chunks,
        partial(
            request_access_is_current,
            request,
            organization_id,
            every_workspace=_reads_every_workspace_at_start(request),
        ),
        ended=ended,
    )


def _reads_every_workspace_at_start(request: Any) -> bool:
    """Whether a request that resolved no workspace reads every workspace now.

    Taken once when the stream starts, so each later check can ask for the
    same access again.
    """
    if getattr(request, "workspace", None) is not None:
        return False
    from tfc.utils.base_viewset import reads_every_workspace

    return reads_every_workspace(request)


def request_access_is_current(
    request: Any, organization_id: Any, *, every_workspace: bool = False
) -> bool:
    """Whether the request's user still has the access it started with.

    Read again from the database on every call: the user is active and a
    member of ``organization_id`` (the rule open sockets apply), and, when the
    request resolved a workspace, may still open that workspace. A stream that
    started with no workspace and read every workspace (``every_workspace``)
    needs that organization-wide access again: an Admin moved below Admin
    stops reading it.
    """
    user = getattr(request, "user", None)
    user_id = getattr(user, "pk", None)
    if not organization_membership_is_active(user_id, organization_id):
        return False
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        if not every_workspace:
            return True
        from tfc.utils.base_viewset import reads_every_workspace

        return reads_every_workspace(request)
    return bool(user.can_access_workspace(workspace))


def stream_while_member(
    chunks: Iterable[Any], request: Any, organization: Any, *, ended: Any = None
) -> Iterator[Any]:
    """``recheck_access`` with the request's membership as the check.

    ``organization`` is the organization (or its id) the response reads from.
    Send the result through ``IncrementalStreamingHttpResponse``.
    """
    organization_id = getattr(organization, "pk", organization)
    return recheck_access(
        chunks,
        partial(
            request_access_is_current,
            request,
            organization_id,
            every_workspace=_reads_every_workspace_at_start(request),
        ),
        ended=ended,
    )
