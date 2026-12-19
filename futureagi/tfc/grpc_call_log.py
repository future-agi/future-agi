"""One ``grpc_call`` log line per call on the gRPC server.

The line names the method, its final status, how long the call took, whether
the caller sent an ``x-api-key`` header and the status class (``outcome``). It
never holds request or response messages, header values, peer addresses, error
text or anything bound to the logging context, such as user or organization
fields. A failure while writing it never changes how the call ends.

The line is built on the calling thread from those fixed fields only and put on
a bounded queue without waiting. One background thread writes it, inside an
empty logging context, so a slow or failing log handler never holds up a call.
A full queue drops the line and a failed write is swallowed; both are counted
and reported by one warning per process.

The line is written when the server says the call has ended, after the
response is serialised and the status sent. A call that ends before its
handler runs (unknown method, a failed method lookup, a request that cannot be
deserialised) also gets one line.

``grpc.aio.server`` (``grpcrunaioserver``) and ``grpc.server``
(``grpcrunserver``) need different interceptors; ``server_interceptors`` picks
the one for the command this process runs.

Imports only the standard library, ``grpc`` and ``structlog``: the settings
module imports this file to build ``GRPC_FRAMEWORK["SERVER_INTERCEPTORS"]``.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import inspect
import os
import queue
import sys
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

import grpc
import structlog

logger = structlog.get_logger(__name__)

EVENT = "grpc_call"
WARNING_EVENT = "grpc_call_log_lines_lost"
API_KEY_HEADER = "x-api-key"
REFUSED_STATUSES = frozenset({"UNAUTHENTICATED", "PERMISSION_DENIED"})
# Written instead of the method name when no handler serves the call: the name
# is then whatever the client sent.
UNKNOWN_METHOD = "unknown"
# The command that serves with grpc.server; grpcrunaioserver uses grpc.aio.
SYNC_SERVER_COMMAND = "grpcrunserver"
QUEUE_SIZE = 10_000
_MAX_METHOD_LENGTH = 256
_STATUS_NAMES: dict[int, str] = {code.value[0]: code.name for code in grpc.StatusCode}
# A client that goes away ends the call with one of these.
_CANCELLED = (asyncio.CancelledError, GeneratorExit)
# What each server sends when a message cannot be converted to or from bytes:
# grpc.aio answers the converter's exception with UNKNOWN, grpc.server aborts
# with INTERNAL.
_AIO_CONVERSION_STATUS = "UNKNOWN"
_SYNC_CONVERSION_STATUS = "INTERNAL"
# Statuses that mean no handler code chose one.
_UNSET_STATUSES = frozenset({"OK", "UNKNOWN", "CANCELLED"})


# ---------------------------------------------------------------------------
# Writing lines off the calling thread
# ---------------------------------------------------------------------------


class _WriterState:
    """The writer thread, its queue and locks, and whether the warning was
    written. One instance, never rebound; functions change its attributes."""

    def __init__(self) -> None:
        self.queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=QUEUE_SIZE)
        self.writer: threading.Thread | None = None
        self.writer_lock = threading.Lock()
        self.counts_lock = threading.Lock()
        self.warned = False


_STATE = _WriterState()
_counts = {"dropped": 0, "failed": 0}


def stats() -> dict[str, int]:
    """Lines dropped because the queue was full, and writes that failed."""
    with _STATE.counts_lock:
        return dict(_counts)


def _count(name: str) -> None:
    with _STATE.counts_lock:
        _counts[name] += 1


def _start_writer() -> None:
    writer = _STATE.writer
    if writer is not None and writer.is_alive():
        return
    with _STATE.writer_lock:
        if _STATE.writer is None or not _STATE.writer.is_alive():
            _STATE.writer = threading.Thread(
                target=_write_lines, name="grpc-call-log", daemon=True
            )
            _STATE.writer.start()


def _reset_after_fork() -> None:
    # A forked child has no writer thread, and the parent's queue and locks may
    # have been held mid-operation when it forked.
    _STATE.queue = queue.Queue(maxsize=QUEUE_SIZE)
    _STATE.writer = None
    _STATE.writer_lock = threading.Lock()
    _STATE.counts_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _enqueue(record: dict[str, Any]) -> None:
    """Hand a line to the writer thread. Never waits."""
    try:
        _start_writer()
        _STATE.queue.put_nowait(record)
    except queue.Full:
        _count("dropped")
    except Exception:  # noqa: BLE001 - best-effort call log; never fails the RPC
        _count("failed")


def _emit(record: dict[str, Any]) -> None:
    logger.info(EVENT, **record)


def _warn_once() -> None:
    if _STATE.warned:
        return
    counts = stats()
    if not (counts["dropped"] or counts["failed"]):
        return
    _STATE.warned = True
    with contextlib.suppress(Exception):
        contextvars.Context().run(logger.warning, WARNING_EVENT, **counts)


def _write_one(record: dict[str, Any]) -> None:
    try:
        # An empty context: nothing a call bound for its own logging (user,
        # organization) can reach the line.
        contextvars.Context().run(_emit, record)
    except Exception:  # noqa: BLE001 - a failing log handler is counted, not raised
        _count("failed")
    _warn_once()


def _write_lines() -> None:
    while True:
        work = _STATE.queue
        record = work.get()
        try:
            _write_one(record)
        finally:
            work.task_done()


def flush(timeout: float = 1.0) -> bool:
    """Wait up to ``timeout`` seconds for queued lines to be written."""
    work = _STATE.queue
    with work.all_tasks_done:
        return work.all_tasks_done.wait_for(lambda: not work.unfinished_tasks, timeout)


atexit.register(flush)


# ---------------------------------------------------------------------------
# The line
# ---------------------------------------------------------------------------


def _status_name(code: object) -> str | None:
    """The name of a status code given as the enum, its number, or None."""
    if isinstance(code, grpc.StatusCode):
        return str(code.name)
    if isinstance(code, int) and not isinstance(code, bool):
        return _STATUS_NAMES.get(code)
    return None


def _context_status(context: Any) -> str | None:
    try:
        return _status_name(context.code())
    except Exception:  # noqa: BLE001 - any context, even None; never fails the RPC
        return None


def _final_status(context: Any, error: BaseException | None) -> str:
    if isinstance(error, _CANCELLED):
        return "CANCELLED"
    status = _context_status(context)
    if error is None:
        return status or "OK"
    # context.abort() sets the code before it raises; any other exception
    # leaves it unset and gRPC answers UNKNOWN.
    if status is None or status == "OK":
        return "UNKNOWN"
    return status


def _outcome(status: str) -> str:
    """The class of the final status: ok, refused (UNAUTHENTICATED or
    PERMISSION_DENIED, whatever refused the call) or error."""
    if status == "OK":
        return "ok"
    if status in REFUSED_STATUSES:
        return "refused"
    return "error"


def _method_name(handler_call_details: Any) -> str:
    try:
        method = handler_call_details.method
        if isinstance(method, bytes):
            method = method.decode("utf-8", "replace")
        if isinstance(method, str):
            return method[:_MAX_METHOD_LENGTH]
    except Exception:  # noqa: BLE001 - unreadable name is logged as unknown
        return UNKNOWN_METHOD
    return UNKNOWN_METHOD


def _key_present(handler_call_details: Any) -> bool:
    """Whether the call carries the header. Reads header names only."""
    try:
        for item in handler_call_details.invocation_metadata or ():
            name = item[0]
            if isinstance(name, bytes):
                name = name.decode("ascii", "replace")
            if isinstance(name, str) and name.lower() == API_KEY_HEADER:
                return True
    except Exception:  # noqa: BLE001 - unreadable headers count as no key
        return False
    return False


class _Call:
    """One call's line, written once by whichever path ends the call first.

    The handler's own exit records ``handler_status``; the server's end-of-call
    callback then writes the line. grpc.server runs that callback on another
    thread, so ``finish`` takes a lock.
    """

    def __init__(self, handler_call_details: Any, aio: bool) -> None:
        self.started = time.monotonic()
        self.method = _method_name(handler_call_details)
        self.key_present = _key_present(handler_call_details)
        self.conversion_status = (
            _AIO_CONVERSION_STATUS if aio else _SYNC_CONVERSION_STATUS
        )
        self.aio = aio
        self.handler_started = False
        self.handler_status: str | None = None
        self.conversion_failed = False
        self._done = False
        self._lock = threading.Lock()

    def finish(self, status: str) -> None:
        with contextlib.suppress(Exception):
            with self._lock:
                if self._done:
                    return
                self._done = True
            _enqueue(
                {
                    "method": self.method,
                    "status": status,
                    "duration_ms": round((time.monotonic() - self.started) * 1000, 3),
                    "key_present": self.key_present,
                    "outcome": _outcome(status),
                }
            )

    def not_served(self, status: str) -> None:
        """No handler serves the call: never write the client's method text."""
        self.method = UNKNOWN_METHOD
        self.finish(status)

    def watch_end(self, context: Any) -> bool:
        """Ask the server to call ``ended`` once the call is over. False when it
        cannot, and the handler's exit then writes the line."""
        try:
            if self.aio:
                context.add_done_callback(lambda _context: self.ended())
                return True
            return context.add_callback(self.ended) is True
        except Exception:  # noqa: BLE001 - the handler's exit writes the line
            return False

    def _converted(self, status: str) -> str:
        # Once a message fails to convert, the server ends the call with its
        # conversion status, unless the handler set a code of its own.
        if self.conversion_failed and status in _UNSET_STATUSES:
            return self.conversion_status
        return status

    def handler_ended(
        self, context: Any, error: BaseException | None, watched: bool
    ) -> None:
        with contextlib.suppress(Exception):
            status = self._converted(_final_status(context, error))
            self.handler_status = status
            if not watched:
                self.finish(status)

    def ended(self) -> None:
        """The server has sent the status. Never raises into gRPC."""
        with contextlib.suppress(Exception):
            # None: the call ended while its handler was still running.
            status = self.handler_status or "CANCELLED"
            self.finish(self._converted(status))

    def conversion_error(self) -> None:
        self.conversion_failed = True
        if not self.handler_started:
            # The request never reached the handler.
            self.finish(self.conversion_status)


# ---------------------------------------------------------------------------
# Wrapping handlers
# ---------------------------------------------------------------------------


def _watch_converter(
    convert: Callable[[Any], Any] | None, call: _Call
) -> Callable[[Any], Any] | None:
    """Wrap a (de)serializer so that a failure is seen here, not guessed."""
    if convert is None:
        return None

    def converter(value):
        try:
            return convert(value)
        except BaseException:
            call.conversion_error()
            raise

    return converter


def _iterate(behaviour, request, context):
    return iter(behaviour(request, context))


def _wrap_behaviour(
    behaviour: Callable[..., Any], call: _Call, streams_responses: bool
) -> Callable[..., Any]:
    """Wrap one handler function, keeping its kind.

    The aio server picks how to run a handler from its kind (coroutine, async
    generator, plain function or generator), so the wrapper has the same kind.
    Plain functions and generators run in a copy of the caller's context:
    grpc.server reuses its worker threads, and logging fields one call binds
    must not still be bound for the next call on that thread.
    """
    if streams_responses and inspect.isasyncgenfunction(behaviour):

        async def async_stream(request, context):
            call.handler_started = True
            watched = call.watch_end(context)
            error = None
            responses = behaviour(request, context)
            try:
                async for response in responses:
                    yield response
            except BaseException as exc:
                error = exc
                raise
            finally:
                try:
                    await responses.aclose()
                finally:
                    call.handler_ended(context, error, watched)

        return async_stream

    if inspect.iscoroutinefunction(behaviour):

        async def async_call(request, context):
            call.handler_started = True
            watched = call.watch_end(context)
            error = None
            try:
                return await behaviour(request, context)
            except BaseException as exc:
                error = exc
                raise
            finally:
                call.handler_ended(context, error, watched)

        return async_call

    if streams_responses:

        def sync_stream(request, context):
            call.handler_started = True
            watched = call.watch_end(context)
            scope = contextvars.copy_context()
            error = None
            responses = None
            try:
                responses = scope.run(_iterate, behaviour, request, context)
                while True:
                    try:
                        response = scope.run(next, responses)
                    except StopIteration:
                        return
                    yield response
            except BaseException as exc:
                error = exc
                raise
            finally:
                try:
                    close = getattr(responses, "close", None)
                    if close is not None:
                        scope.run(close)
                finally:
                    call.handler_ended(context, error, watched)

        return sync_stream

    def sync_call(request, context):
        call.handler_started = True
        watched = call.watch_end(context)
        error = None
        try:
            return contextvars.copy_context().run(behaviour, request, context)
        except BaseException as exc:
            error = exc
            raise
        finally:
            call.handler_ended(context, error, watched)

    return sync_call


_HANDLER_KINDS = (
    ("unary_unary", grpc.unary_unary_rpc_method_handler, False),
    ("unary_stream", grpc.unary_stream_rpc_method_handler, True),
    ("stream_unary", grpc.stream_unary_rpc_method_handler, False),
    ("stream_stream", grpc.stream_stream_rpc_method_handler, True),
)


def _wrap_handler(handler: Any, call: _Call) -> Any:
    for attribute, build, streams_responses in _HANDLER_KINDS:
        behaviour = getattr(handler, attribute, None)
        if behaviour is not None:
            return build(
                _wrap_behaviour(behaviour, call, streams_responses),
                request_deserializer=_watch_converter(
                    handler.request_deserializer, call
                ),
                response_serializer=_watch_converter(handler.response_serializer, call),
            )
    return handler


def _served(handler: Any, call: _Call) -> Any:
    if handler is None:
        # No such method: gRPC answers UNIMPLEMENTED, as without this.
        call.not_served("UNIMPLEMENTED")
        return None
    try:
        return _wrap_handler(handler, call)
    except Exception:  # noqa: BLE001 - serve the call unwrapped, never fail it
        return handler


class GrpcCallLogInterceptor(grpc.aio.ServerInterceptor):
    """For ``grpc.aio.server`` (``grpcrunaioserver``): one ``grpc_call`` line
    per call."""

    async def intercept_service(self, continuation, handler_call_details):
        call = _Call(handler_call_details, aio=True)
        try:
            handler = await continuation(handler_call_details)
        except BaseException as exc:
            # The lookup failed or the call was cancelled during it.
            call.not_served(_final_status(None, exc))
            raise
        return _served(handler, call)


class SyncGrpcCallLogInterceptor(grpc.ServerInterceptor):
    """For ``grpc.server`` (``grpcrunserver``): one ``grpc_call`` line per
    call."""

    def intercept_service(self, continuation, handler_call_details):
        call = _Call(handler_call_details, aio=False)
        try:
            handler = continuation(handler_call_details)
        except BaseException as exc:
            call.not_served(_final_status(None, exc))
            raise
        return _served(handler, call)


def _management_command(argv: Sequence[str]) -> str | None:
    """The command of a ``manage.py``, ``django-admin`` or ``python -m django``
    command line."""
    if len(argv) < 2:
        return None
    program = str(argv[0]).replace("\\", "/")
    name = program.rsplit("/", 1)[-1]
    if name in {"manage.py", "django-admin", "django-admin.py"}:
        return str(argv[1])
    if program.endswith("django/__main__.py"):
        return str(argv[1])
    return None


def server_interceptors(argv: Sequence[str] | None = None) -> list[Any]:
    """The interceptors for the gRPC server this process runs.

    ``grpcrunserver`` passes them to ``grpc.server``, which calls
    ``intercept_service`` and needs a handler back; ``grpcrunaioserver`` (what
    the entrypoint runs) passes them to ``grpc.aio.server``, which awaits it.
    Processes that serve no gRPC get the aio one, which nothing calls.
    """
    command = _management_command(sys.argv if argv is None else argv)
    if command == SYNC_SERVER_COMMAND:
        return [SyncGrpcCallLogInterceptor()]
    return [GrpcCallLogInterceptor()]
