"""Shared lifecycle management for LiteLLM async aiohttp client sessions.

LiteLLM uses ``litellm.aclient_session`` (an ``aiohttp.ClientSession``) and its
internal async client cache when executing async LLM calls and logging hooks.
If those sessions are left open when an ASGI server shuts down or when an
ephemeral event loop exits, ``aiohttp`` emits ``Unclosed client session``
warnings and leaks sockets.

This module coordinates three execution contexts without cross-thread clobbering:
1. ASGI lifespan (``tfc/asgi.py``): opens one shared ``aiohttp.ClientSession``
   per ASGI event loop on startup and closes it (plus LiteLLM's cached async
   clients) on shutdown.
2. Async prompt runs (``run_template_async``): reuses the ASGI-managed session
   when running on a managed loop, or scopes a dedicated ``aiohttp.ClientSession``
   to ephemeral loops (e.g. ``async_to_sync`` / ``asyncio.run``) and closes it
   before the loop exits.
3. Synchronous prompt worker threads (``PromptTemplateViewSet.run``): closes
   any unmanaged LiteLLM async sessions when no ASGI-managed loop owns them.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import threading
from typing import Any
import weakref

import structlog

logger = structlog.get_logger(__name__)

_SESSION_LOCK = threading.Lock()
_MANAGED_LOOPS: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()
_MANAGED_SESSIONS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = (
    weakref.WeakKeyDictionary()
)


def _import_aiohttp_and_litellm() -> tuple[Any, Any] | None:
    try:
        import aiohttp
        import litellm
    except ImportError:
        return None
    return aiohttp, litellm


def _is_session_closed(session: Any) -> bool:
    return session is None or bool(getattr(session, "closed", True))


def _session_loop(session: Any) -> asyncio.AbstractEventLoop | None:
    loop = getattr(session, "_loop", None)
    return loop if isinstance(loop, asyncio.AbstractEventLoop) else None


async def _close_session_safely(session: Any) -> None:
    if _is_session_closed(session):
        return
    try:
        await session.close()
    except Exception:
        logger.warning("Failed to close LiteLLM aiohttp client session", exc_info=True)


async def _close_litellm_cached_clients(litellm_mod: Any) -> None:
    close_fn = getattr(litellm_mod, "close_litellm_async_clients", None)
    if not callable(close_fn):
        return
    try:
        result = close_fn()
        if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
            await result
    except Exception:
        logger.warning("Failed to close LiteLLM cached async clients", exc_info=True)


async def start_litellm_async_session() -> Any:
    """Ensure a shared ``aiohttp.ClientSession`` is bound to the running loop."""
    deps = _import_aiohttp_and_litellm()
    if deps is None:
        return None
    aiohttp, litellm = deps
    loop = asyncio.get_running_loop()

    with _SESSION_LOCK:
        _MANAGED_LOOPS.add(loop)
        existing = _MANAGED_SESSIONS.get(loop)
        if not _is_session_closed(existing):
            if getattr(litellm, "aclient_session", None) is not existing:
                litellm.aclient_session = existing
            return existing

    session = aiohttp.ClientSession()
    stale_to_close = None
    with _SESSION_LOCK:
        existing = _MANAGED_SESSIONS.get(loop)
        if not _is_session_closed(existing):
            stale_to_close = session
            session = existing
        else:
            _MANAGED_SESSIONS[loop] = session
        litellm.aclient_session = session

    if stale_to_close is not None:
        await _close_session_safely(stale_to_close)
    return session


async def close_litellm_async_session() -> None:
    """Close the ASGI-managed LiteLLM session and cached async clients."""
    deps = _import_aiohttp_and_litellm()
    if deps is None:
        return
    _, litellm = deps
    loop = asyncio.get_running_loop()

    sessions_to_close: list[Any] = []
    with _SESSION_LOCK:
        _MANAGED_LOOPS.discard(loop)
        managed = _MANAGED_SESSIONS.pop(loop, None)
        current = getattr(litellm, "aclient_session", None)
        if managed is not None:
            sessions_to_close.append(managed)
            if current is managed:
                litellm.aclient_session = None
        if (
            current is not None
            and current is not managed
            and _session_loop(current) in (None, loop)
        ):
            sessions_to_close.append(current)
            litellm.aclient_session = None

    for session in sessions_to_close:
        await _close_session_safely(session)
    await _close_litellm_cached_clients(litellm)


@asynccontextmanager
async def managed_litellm_async_session() -> AsyncIterator[Any]:
    """Reuse an ASGI-managed session, or scope one to an ephemeral event loop."""
    deps = _import_aiohttp_and_litellm()
    if deps is None:
        yield None
        return
    aiohttp, litellm = deps
    loop = asyncio.get_running_loop()

    with _SESSION_LOCK:
        is_managed = loop in _MANAGED_LOOPS

    if is_managed:
        session = await start_litellm_async_session()
        yield session
        return

    session = aiohttp.ClientSession()
    installed = False
    previous = None
    with _SESSION_LOCK:
        previous = getattr(litellm, "aclient_session", None)
        prev_loop = _session_loop(previous)
        if (
            _is_session_closed(previous)
            or prev_loop is loop
            or (prev_loop is not None and prev_loop not in _MANAGED_LOOPS)
        ):
            litellm.aclient_session = session
            installed = True

    try:
        yield session
    finally:
        has_managed_loops = False
        with _SESSION_LOCK:
            if installed and getattr(litellm, "aclient_session", None) is session:
                litellm.aclient_session = (
                    previous if not _is_session_closed(previous) else None
                )
            has_managed_loops = bool(_MANAGED_LOOPS)

        await _close_session_safely(session)
        if not has_managed_loops:
            await _close_litellm_cached_clients(litellm)


def close_litellm_sync_thread_sessions() -> None:
    """Close orphaned LiteLLM async sessions created outside an ASGI loop."""
    deps = _import_aiohttp_and_litellm()
    if deps is None:
        return
    _, litellm = deps

    orphan = None
    should_close_cached = False
    with _SESSION_LOCK:
        has_managed_loops = bool(_MANAGED_LOOPS)
        current = getattr(litellm, "aclient_session", None)
        current_loop = _session_loop(current)
        if not _is_session_closed(current) and (
            current_loop is None or current_loop not in _MANAGED_LOOPS
        ):
            if current_loop is None or not current_loop.is_running():
                orphan = current
                litellm.aclient_session = None
        should_close_cached = not has_managed_loops

    if orphan is None and not should_close_cached:
        return

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return

    orphan_loop = _session_loop(orphan) if orphan is not None else None
    if (
        orphan is not None
        and orphan_loop is not None
        and not orphan_loop.is_closed()
        and not orphan_loop.is_running()
    ):
        try:
            orphan_loop.run_until_complete(_close_session_safely(orphan))
        except Exception:
            logger.warning(
                "Failed to close orphaned LiteLLM aiohttp session on its loop",
                exc_info=True,
            )
        orphan = None

    async def _cleanup() -> None:
        if orphan is not None:
            await _close_session_safely(orphan)
        if should_close_cached:
            await _close_litellm_cached_clients(litellm)

    if orphan is not None or should_close_cached:
        try:
            asyncio.run(_cleanup())
        except Exception:
            logger.warning(
                "Failed to run LiteLLM sync-thread async client cleanup",
                exc_info=True,
            )
