"""Lifecycle cleanup for LiteLLM cached async HTTP clients.

LiteLLM caches async HTTP clients (``httpx.AsyncClient`` / ``AsyncHTTPHandler``
and provider SDK clients) in ``litellm.in_memory_llm_clients_cache``. It must
**never** have ``litellm.aclient_session`` overwritten with an
``aiohttp.ClientSession`` because LiteLLM passes ``litellm.aclient_session`` to
``openai.AsyncOpenAI(http_client=...)``, which requires ``httpx.AsyncClient``.

This module coordinates shutdown cleanup across two execution contexts without
mutating process-wide client globals or clobbering other threads' active loops:
1. ASGI lifespan (``tfc/asgi.py``): marks the ASGI event loop as managed on
   startup and calls ``litellm.close_litellm_async_clients()`` on shutdown.
2. Async prompt runs (``run_template_async``): leaves ASGI-managed loops alone,
   and on ephemeral loops (e.g. ``async_to_sync`` / ``asyncio.run``) closes only
   LiteLLM cached async clients bound to that ephemeral loop before it exits.
"""

from __future__ import annotations

import asyncio
import threading
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_LOOP_LOCK = threading.Lock()
_MANAGED_LOOPS: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()


def _import_litellm() -> Any | None:
    try:
        import litellm
    except ImportError:
        return None
    return litellm


async def _close_client_safely(client: Any) -> None:
    for method_name in ("close", "aclose"):
        close_fn = getattr(client, method_name, None)
        if not callable(close_fn):
            continue
        try:
            result = close_fn()
            if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
                await result
        except Exception:
            logger.warning(
                "Failed to close LiteLLM cached async client",
                exc_info=True,
            )
        return


def _client_belongs_to_loop(
    cache_key: Any,
    client: Any,
    loop: asyncio.AbstractEventLoop,
) -> bool:
    loop_id = str(id(loop))
    if isinstance(cache_key, str) and loop_id in cache_key:
        return True
    if isinstance(cache_key, tuple) and (loop in cache_key or id(loop) in cache_key):
        return True

    candidates = [client]
    for attr in ("client", "_client", "session", "_session"):
        inner = getattr(client, attr, None)
        if inner is not None:
            candidates.append(inner)

    for obj in candidates:
        for loop_attr in ("_loop", "loop", "event_loop"):
            if getattr(obj, loop_attr, None) is loop:
                return True
    return False


async def _close_litellm_clients_for_loop(
    litellm_mod: Any,
    loop: asyncio.AbstractEventLoop,
) -> None:
    """Close only LiteLLM cached async clients associated with ``loop``."""
    cache = getattr(litellm_mod, "in_memory_llm_clients_cache", None)
    cache_dict = getattr(cache, "cache_dict", None)
    if not isinstance(cache_dict, dict):
        return

    ttl_dict = getattr(cache, "ttl_dict", None)
    to_close: list[Any] = []
    for key, value in list(cache_dict.items()):
        if not _client_belongs_to_loop(key, value, loop):
            continue
        cache_dict.pop(key, None)
        if isinstance(ttl_dict, dict):
            ttl_dict.pop(key, None)
        to_close.append(value)

    for client in to_close:
        await _close_client_safely(client)


def register_litellm_asgi_loop() -> None:
    """Mark the running ASGI event loop as managed until lifespan shutdown."""
    loop = asyncio.get_running_loop()
    with _LOOP_LOCK:
        _MANAGED_LOOPS.add(loop)


async def close_litellm_async_clients() -> None:
    """Close LiteLLM's cached async clients on ASGI lifespan shutdown."""
    loop = asyncio.get_running_loop()
    with _LOOP_LOCK:
        _MANAGED_LOOPS.discard(loop)

    litellm_mod = _import_litellm()
    if litellm_mod is None:
        return

    close_fn = getattr(litellm_mod, "close_litellm_async_clients", None)
    if not callable(close_fn):
        return
    try:
        result = close_fn()
        if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
            await result
    except Exception:
        logger.warning(
            "Failed to close LiteLLM cached async clients",
            exc_info=True,
        )


@asynccontextmanager
async def managed_litellm_async_session() -> AsyncIterator[None]:
    """Scope per-loop LiteLLM client cleanup to ephemeral event loops.

    Never assigns ``litellm.aclient_session``. On ASGI-managed loops, cached
    clients stay alive for reuse until ``close_litellm_async_clients()`` runs on
    lifespan shutdown. On ephemeral loops (e.g. ``async_to_sync`` /
    ``asyncio.run``), closes only cached clients bound to this loop on exit so
    concurrent threads' clients are never disturbed.
    """
    loop = asyncio.get_running_loop()
    with _LOOP_LOCK:
        is_managed = loop in _MANAGED_LOOPS

    try:
        yield None
    finally:
        if not is_managed:
            litellm_mod = _import_litellm()
            if litellm_mod is not None:
                await _close_litellm_clients_for_loop(litellm_mod, loop)
