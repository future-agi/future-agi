"""Address lookups on a worker loop get threads of their own.

A job thread that sends a live update waits for the loop to send it
(``async_to_sync``), and opening the connection needs ``loop.getaddrinfo``. By
default that lookup queues for the threads the jobs run on, so with all of them
waiting to send, no lookup can start.

This covers lookups only: loop code that a job thread waits on, and that needs a
job thread for anything else, can still deadlock.
"""

import asyncio
import socket
from concurrent.futures import ThreadPoolExecutor

import structlog

logger = structlog.get_logger(__name__)

THREAD_NAME_PREFIX = "temporal-dns"
_MARKER = "_fi_own_lookup_threads"


def has_own_lookup_threads(loop: asyncio.AbstractEventLoop) -> bool:
    return getattr(loop.getaddrinfo, _MARKER, False)


def give_lookups_own_threads(loop: asyncio.AbstractEventLoop) -> None:
    """Run ``loop.getaddrinfo`` on a pool that nothing else uses.

    Does nothing the second time. A loop it cannot change is logged and left as
    it was. The pool is shut down, without waiting, when the loop closes.
    """
    if has_own_lookup_threads(loop):
        return
    if not isinstance(loop, asyncio.BaseEventLoop):
        # uvloop takes the attribute and never calls it, so say so.
        _report_not_installed(loop, "not a standard asyncio loop")
        return

    pool = ThreadPoolExecutor(thread_name_prefix=THREAD_NAME_PREFIX)
    close_loop = loop.close

    async def getaddrinfo(host, port, *, family=0, type=0, proto=0, flags=0):
        # Read on each call, and logged in debug mode, as the loop's own does.
        resolve = socket.getaddrinfo
        if loop.get_debug():
            resolve = getattr(loop, "_getaddrinfo_debug", resolve)
        return await loop.run_in_executor(
            pool, resolve, host, port, family, type, proto, flags
        )

    def close():
        try:
            close_loop()
        finally:
            # A running loop refuses to close and still needs its lookups.
            if loop.is_closed():
                # A lookup stuck in the resolver must not hold up shutdown.
                pool.shutdown(wait=False, cancel_futures=True)
                _restore(loop, replacements, earlier)

    setattr(getaddrinfo, _MARKER, True)
    replacements = {"getaddrinfo": getaddrinfo, "close": close}
    # A wrapper already on the loop goes back when ours comes off.
    earlier = {name: vars(loop)[name] for name in replacements if name in vars(loop)}
    try:
        for name, replacement in replacements.items():
            setattr(loop, name, replacement)
    except (AttributeError, TypeError) as exc:
        _restore(loop, replacements, earlier)
        pool.shutdown(wait=False)
        _report_not_installed(loop, str(exc))


def _restore(loop, replacements, earlier) -> None:
    """Take off the replacements that are still ours, and only those."""
    for name, replacement in replacements.items():
        if vars(loop).get(name) is not replacement:
            continue
        if name in earlier:
            setattr(loop, name, earlier[name])
        else:
            delattr(loop, name)


def _report_not_installed(loop, reason: str) -> None:
    logger.error(
        "worker_lookup_threads_not_installed",
        loop_type=type(loop).__qualname__,
        error=reason,
    )
