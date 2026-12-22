"""The gRPC server writes one ``grpc_call`` line per call.

The interceptors are driven directly with a fake continuation, call details and
servicer context. ``end()`` on a fake context stands for the server sending the
status, which runs the end-of-call callbacks. All values are synthetic.
"""

import asyncio
import contextlib
import inspect
import threading

import grpc
import pytest
import structlog
from django.conf import settings
from structlog.testing import LogCapture

import tfc.grpc_call_log as grpc_call_log
from tfc.grpc_call_log import (
    GrpcCallLogInterceptor,
    SyncGrpcCallLogInterceptor,
    server_interceptors,
)

EXPORT = "/opentelemetry.proto.collector.trace.v1.TraceService/Export"
KEY_VALUE = "synthetic-key-value-7f3a"
SECRET_VALUE = "synthetic-secret-value-91c2"
PEER = "ipv4:192.0.2.10:50123"
PAYLOAD_MARKER = "synthetic-payload-marker-5d1e"
RESPONSE_MARKER = "synthetic-response-marker-c84b"
ABORT_DETAIL = "synthetic-abort-detail-02aa"
CLIENT_PATH = "/synthetic.Client/path-marker-6b0e"
EMAIL = "synthetic.user@example.test"
USER_ID = "00000000-0000-4000-8000-00000000a11c"
ORG_ID = "00000000-0000-4000-8000-0000000000b0"
WITH_KEY = (("x-api-key", KEY_VALUE), ("x-secret-key", SECRET_VALUE))
REFUSALS = [grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED]
FIELDS = {
    "event",
    "log_level",
    "method",
    "status",
    "duration_ms",
    "key_present",
    "outcome",
}
WAIT = 5.0


class _CallDetails:
    def __init__(self, method=EXPORT, metadata=WITH_KEY):
        self.method = method
        self.invocation_metadata = metadata


class _Context:
    """The parts of a grpc.aio servicer context the interceptor uses.

    With ``code_as_int`` code() returns the number, as the aio context may.
    """

    def __init__(self, code_as_int=False):
        self._code = None
        self._code_as_int = code_as_int
        self._callbacks = []

    def peer(self):
        return PEER

    def code(self):
        if not self._code_as_int:
            return self._code
        return 0 if self._code is None else self._code.value[0]

    def set_code(self, code):
        self._code = code

    def add_done_callback(self, callback):
        self._callbacks.append(callback)

    async def abort(self, code, details=""):
        self._code = code
        raise grpc.aio.AbortError()

    def end(self):
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback(self)


class _NoCallbackContext:
    """A context that cannot report the end of the call."""

    def code(self):
        return None


class _Aborted(Exception):
    pass


class _SyncContext:
    """The parts of a grpc.server servicer context the interceptor uses."""

    def __init__(self, accepts_callbacks=True):
        self._code = None
        self._accepts = accepts_callbacks
        self._callbacks = []

    def code(self):
        return self._code

    def add_callback(self, callback):
        if self._accepts:
            self._callbacks.append(callback)
        return self._accepts

    def abort(self, code, details=""):
        # grpc.server's abort sets the code, then raises a bare Exception.
        self._code = code
        raise _Aborted()

    def end(self):
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback()


async def _respond(request, context):
    assert request == PAYLOAD_MARKER
    return RESPONSE_MARKER


def _respond_sync(request, context):
    assert request == PAYLOAD_MARKER
    return RESPONSE_MARKER


def _aborting(code):
    async def behaviour(request, context):
        await context.abort(code, ABORT_DETAIL)

    return behaviour


async def _intercept(handler, details=None):
    async def continuation(_details):
        return handler

    return await GrpcCallLogInterceptor().intercept_service(
        continuation, details or _CallDetails()
    )


def _intercept_sync(handler, details=None):
    return SyncGrpcCallLogInterceptor().intercept_service(
        lambda _details: handler, details or _CallDetails()
    )


async def _serve_unary(handler, context, request=PAYLOAD_MARKER):
    """As the aio server serves a unary call: deserialise, run the handler,
    serialise the response, then send the status."""
    try:
        if handler.request_deserializer is not None:
            request = handler.request_deserializer(request)
        response = await handler.unary_unary(request, context)
        if handler.response_serializer is not None:
            handler.response_serializer(response)
        return response
    finally:
        context.end()


def _serve_unary_sync(handler, context, request=PAYLOAD_MARKER):
    """As grpc.server serves a unary call."""
    try:
        if handler.request_deserializer is not None:
            request = handler.request_deserializer(request)
        response = handler.unary_unary(request, context)
        if handler.response_serializer is not None:
            handler.response_serializer(response)
        return response
    finally:
        context.end()


async def _run_unary(behaviour, context, details=None):
    handler = grpc.unary_unary_rpc_method_handler(behaviour)
    wrapped = await _intercept(handler, details)
    return await _serve_unary(wrapped, context)


def _lines(records):
    return [r for r in records if r.get("event") == "grpc_call"]


@contextlib.contextmanager
def _captured(*processors):
    """Capture log entries, running ``processors`` first.

    Like structlog's capture_logs, the shared processor list is changed in
    place so loggers already in use see it. Queued lines are written before
    the block ends.
    """
    capture = LogCapture()
    chain = structlog.get_config()["processors"]
    saved = list(chain)
    chain[:] = [*processors, capture]
    structlog.configure(processors=chain)
    try:
        yield capture.entries
    finally:
        try:
            assert grpc_call_log.flush(WAIT)
        finally:
            chain[:] = saved
            structlog.configure(processors=chain)


@pytest.fixture(autouse=True)
def _settled_writer(monkeypatch):
    assert grpc_call_log.flush(WAIT)
    structlog.contextvars.clear_contextvars()
    monkeypatch.setattr(grpc_call_log, "_counts", {"dropped": 0, "failed": 0})
    monkeypatch.setattr(grpc_call_log._STATE, "warned", False)
    yield
    assert grpc_call_log.flush(WAIT)
    structlog.contextvars.clear_contextvars()


def test_a_completed_call_writes_one_ok_line():
    with _captured() as records:
        response = asyncio.run(_run_unary(_respond, _Context()))

    assert response == RESPONSE_MARKER
    [line] = _lines(records)
    assert set(line) == FIELDS
    assert line["method"] == EXPORT
    assert line["status"] == "OK"
    assert line["outcome"] == "ok"
    assert line["key_present"] is True
    assert isinstance(line["duration_ms"], float)
    assert line["duration_ms"] >= 0


def test_a_call_without_the_key_header_is_marked_so():
    details = _CallDetails(metadata=(("user-agent", "synthetic-client/1.0"),))

    with _captured() as records:
        asyncio.run(_run_unary(_respond, _Context(), details))

    [line] = _lines(records)
    assert line["key_present"] is False
    assert line["status"] == "OK"


@pytest.mark.parametrize("code_as_int", [False, True])
@pytest.mark.parametrize("code", REFUSALS)
def test_a_refused_call_is_logged_once_as_refused_and_still_aborts(code, code_as_int):
    context = _Context(code_as_int=code_as_int)

    with _captured() as records:
        with pytest.raises(grpc.aio.AbortError):
            asyncio.run(_run_unary(_aborting(code), context))

    [line] = _lines(records)
    assert set(line) == FIELDS
    assert line["status"] == code.name
    assert line["outcome"] == "refused"
    assert line["key_present"] is True


def test_another_abort_is_an_error_outcome():
    code = grpc.StatusCode.RESOURCE_EXHAUSTED

    with _captured() as records:
        with pytest.raises(grpc.aio.AbortError):
            asyncio.run(_run_unary(_aborting(code), _Context()))

    [line] = _lines(records)
    assert line["status"] == "RESOURCE_EXHAUSTED"
    assert line["outcome"] == "error"


def test_an_unexpected_exception_is_unknown_and_propagates():
    async def failing(request, context):
        raise RuntimeError(ABORT_DETAIL)

    with _captured() as records:
        with pytest.raises(RuntimeError):
            asyncio.run(_run_unary(failing, _Context()))

    [line] = _lines(records)
    assert line["status"] == "UNKNOWN"
    assert line["outcome"] == "error"


def test_an_aio_call_cancelled_mid_handler_is_logged_once_as_cancelled():
    async def run():
        started = asyncio.Event()

        async def waiting(request, context):
            started.set()
            await asyncio.Event().wait()

        call = asyncio.create_task(_run_unary(waiting, _Context()))
        await started.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    with _captured() as records:
        asyncio.run(run())

    [line] = _lines(records)
    assert line["status"] == "CANCELLED"
    assert line["outcome"] == "error"


def test_a_code_set_before_returning_is_the_logged_status():
    async def not_found(request, context):
        context.set_code(grpc.StatusCode.NOT_FOUND)
        return RESPONSE_MARKER

    with _captured() as records:
        response = asyncio.run(_run_unary(not_found, _Context()))

    assert response == RESPONSE_MARKER
    [line] = _lines(records)
    assert line["status"] == "NOT_FOUND"
    assert line["outcome"] == "error"


def test_a_served_method_name_is_decoded_and_capped():
    name = "/synthetic.Service/" + "m" * 400
    details = _CallDetails(method=name.encode(), metadata=((b"x-api-key", b"v"),))

    with _captured() as records:
        asyncio.run(_run_unary(_respond, _Context(), details))

    [line] = _lines(records)
    assert line["method"] == name[:256]
    assert len(line["method"]) == 256
    assert line["key_present"] is True


def test_an_abort_mid_stream_is_logged_once_and_re_raised():
    async def stream(request, context):
        yield "first"
        await context.abort(grpc.StatusCode.PERMISSION_DENIED, ABORT_DETAIL)
        yield "never"

    handler = grpc.unary_stream_rpc_method_handler(stream)

    async def run():
        wrapped = await _intercept(handler)
        context = _Context()
        received = []
        try:
            with pytest.raises(grpc.aio.AbortError):
                async for message in wrapped.unary_stream(PAYLOAD_MARKER, context):
                    received.append(message)
        finally:
            context.end()
        return received

    with _captured() as records:
        received = asyncio.run(run())

    assert received == ["first"]
    [line] = _lines(records)
    assert line["status"] == "PERMISSION_DENIED"
    assert line["outcome"] == "refused"
    assert ABORT_DETAIL not in repr(records)


def test_a_stream_is_not_buffered_and_its_duration_covers_the_whole_stream():
    produced = []

    async def stream(request, context):
        for message in ("first", "second"):
            produced.append(message)
            yield message
            await asyncio.sleep(0.05)

    handler = grpc.unary_stream_rpc_method_handler(stream)

    async def run():
        wrapped = await _intercept(handler)
        context = _Context()
        received = []
        try:
            async for message in wrapped.unary_stream(PAYLOAD_MARKER, context):
                # Each message arrives before the next one is made.
                assert produced == [*received, message]
                received.append(message)
        finally:
            context.end()
        return received

    with _captured() as records:
        received = asyncio.run(run())

    assert received == ["first", "second"]
    [line] = _lines(records)
    assert line["status"] == "OK"
    # Two 50 ms pauses inside the stream; the event loop may wake a timer
    # slightly early, hence the margin.
    assert line["duration_ms"] >= 90


async def _two_requests():
    yield PAYLOAD_MARKER
    yield PAYLOAD_MARKER


async def _count_requests(requests, context):
    return len([request async for request in requests])


async def _echo_each(requests, context):
    async for request in requests:
        yield request


async def _reply_twice(request, context):
    yield RESPONSE_MARKER
    yield RESPONSE_MARKER


def test_a_unary_stream_handler_keeps_its_kind_and_logs_once():
    handler = grpc.unary_stream_rpc_method_handler(_reply_twice)

    async def run():
        wrapped = await _intercept(handler)
        assert inspect.isasyncgenfunction(wrapped.unary_stream)
        assert wrapped.request_streaming is False
        assert wrapped.response_streaming is True
        context = _Context()
        try:
            return [m async for m in wrapped.unary_stream(PAYLOAD_MARKER, context)]
        finally:
            context.end()

    with _captured() as records:
        messages = asyncio.run(run())

    assert messages == [RESPONSE_MARKER, RESPONSE_MARKER]
    [line] = _lines(records)
    assert line["status"] == "OK"


def test_a_stream_unary_handler_keeps_its_kind_and_logs_once():
    handler = grpc.stream_unary_rpc_method_handler(_count_requests)

    async def run():
        wrapped = await _intercept(handler)
        assert inspect.iscoroutinefunction(wrapped.stream_unary)
        assert wrapped.request_streaming is True
        assert wrapped.response_streaming is False
        context = _Context()
        try:
            return await wrapped.stream_unary(_two_requests(), context)
        finally:
            context.end()

    with _captured() as records:
        count = asyncio.run(run())

    assert count == 2
    [line] = _lines(records)
    assert line["status"] == "OK"


def test_a_stream_stream_handler_keeps_its_kind_and_logs_once():
    handler = grpc.stream_stream_rpc_method_handler(_echo_each)

    async def run():
        wrapped = await _intercept(handler)
        assert inspect.isasyncgenfunction(wrapped.stream_stream)
        assert wrapped.request_streaming is True
        assert wrapped.response_streaming is True
        context = _Context()
        try:
            return [m async for m in wrapped.stream_stream(_two_requests(), context)]
        finally:
            context.end()

    with _captured() as records:
        messages = asyncio.run(run())

    assert messages == [PAYLOAD_MARKER, PAYLOAD_MARKER]
    [line] = _lines(records)
    assert line["status"] == "OK"


def test_an_unknown_method_is_logged_as_a_fixed_token():
    details = _CallDetails(method=CLIENT_PATH + "x" * 5000)

    with _captured() as records:
        handler = asyncio.run(_intercept(None, details))

    assert handler is None
    [line] = _lines(records)
    assert set(line) == FIELDS
    assert line["method"] == grpc_call_log.UNKNOWN_METHOD
    assert line["status"] == "UNIMPLEMENTED"
    assert line["key_present"] is True
    assert CLIENT_PATH not in repr(records)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (RuntimeError(ABORT_DETAIL), "UNKNOWN"),
        (asyncio.CancelledError(), "CANCELLED"),
    ],
)
def test_a_call_that_ends_in_the_method_lookup_is_logged_once(error, status):
    async def continuation(_details):
        raise error

    async def run():
        with pytest.raises(type(error)):
            await GrpcCallLogInterceptor().intercept_service(
                continuation, _CallDetails(method=CLIENT_PATH)
            )

    with _captured() as records:
        asyncio.run(run())

    [line] = _lines(records)
    assert line["method"] == grpc_call_log.UNKNOWN_METHOD
    assert line["status"] == status
    assert CLIENT_PATH not in repr(records)
    assert ABORT_DETAIL not in repr(records)


def test_a_request_that_cannot_be_deserialised_is_logged_once():
    def deserialize(data):
        raise ValueError(ABORT_DETAIL)

    handler = grpc.unary_unary_rpc_method_handler(
        _respond, request_deserializer=deserialize
    )

    async def run():
        wrapped = await _intercept(handler)
        with pytest.raises(ValueError):
            await _serve_unary(wrapped, _Context())

    with _captured() as records:
        asyncio.run(run())

    [line] = _lines(records)
    assert line["method"] == EXPORT
    assert line["status"] == "UNKNOWN"
    assert ABORT_DETAIL not in repr(records)


def test_the_line_is_written_only_once_the_status_is_sent():
    handler = grpc.unary_unary_rpc_method_handler(_respond)
    context = _Context()

    with _captured() as records:
        wrapped = asyncio.run(_intercept(handler))
        response = asyncio.run(wrapped.unary_unary(PAYLOAD_MARKER, context))
        assert grpc_call_log.flush(WAIT)
        before_end = list(_lines(records))
        context.end()

    assert response == RESPONSE_MARKER
    assert before_end == []
    [line] = _lines(records)
    assert line["status"] == "OK"


def test_a_response_that_cannot_be_serialised_is_not_logged_as_ok():
    def serialize(message):
        raise ValueError(ABORT_DETAIL)

    handler = grpc.unary_unary_rpc_method_handler(
        _respond, response_serializer=serialize
    )

    async def run():
        wrapped = await _intercept(handler)
        with pytest.raises(ValueError):
            await _serve_unary(wrapped, _Context())

    with _captured() as records:
        asyncio.run(run())

    [line] = _lines(records)
    assert line["status"] == "UNKNOWN"
    assert line["outcome"] == "error"


def test_without_an_end_callback_the_handler_exit_writes_the_line():
    handler = grpc.unary_unary_rpc_method_handler(_respond)
    context = _NoCallbackContext()

    with _captured() as records:
        wrapped = asyncio.run(_intercept(handler))
        response = asyncio.run(wrapped.unary_unary(PAYLOAD_MARKER, context))

    assert response == RESPONSE_MARKER
    [line] = _lines(records)
    assert line["status"] == "OK"


def test_lines_hold_no_header_values_messages_peers_or_error_text():
    refused = _aborting(grpc.StatusCode.UNAUTHENTICATED)

    with _captured() as records:
        asyncio.run(_run_unary(_respond, _Context()))
        with pytest.raises(grpc.aio.AbortError):
            asyncio.run(_run_unary(refused, _Context()))
        asyncio.run(_intercept(None, _CallDetails(method=CLIENT_PATH)))

    assert len(_lines(records)) == 3
    text = repr(records)
    for value in (
        KEY_VALUE,
        SECRET_VALUE,
        PEER,
        PAYLOAD_MARKER,
        RESPONSE_MARKER,
        ABORT_DETAIL,
        CLIENT_PATH,
    ):
        assert value not in text


def test_lines_hold_no_fields_bound_to_the_logging_context():
    async def respond_as_user(request, context):
        structlog.contextvars.bind_contextvars(user_email=EMAIL, user_id=USER_ID)
        return RESPONSE_MARKER

    structlog.contextvars.bind_contextvars(user_email=EMAIL, organization_id=ORG_ID)
    with _captured(structlog.contextvars.merge_contextvars) as records:
        asyncio.run(_run_unary(respond_as_user, _Context()))
        structlog.get_logger("synthetic.probe").info("probe")

    [line] = _lines(records)
    assert set(line) == FIELDS
    for value in (EMAIL, USER_ID, ORG_ID):
        assert value not in repr(line)
    # The same chain does add bound fields to other lines.
    [probe] = [r for r in records if r.get("event") == "probe"]
    assert probe["user_email"] == EMAIL


class _BlockingLogger:
    """A log sink that holds its first write until released."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.lines = []
        self.warnings = []
        self.threads = []
        self.timed_out = False

    def info(self, event, **fields):
        self.threads.append(threading.get_ident())
        self.entered.set()
        if not self.release.wait(WAIT):
            self.timed_out = True
        self.lines.append(fields)

    def warning(self, event, **fields):
        self.warnings.append((event, fields))


def test_a_blocked_log_sink_does_not_hold_up_calls(monkeypatch):
    sink = _BlockingLogger()
    monkeypatch.setattr(grpc_call_log, "logger", sink)

    try:
        assert asyncio.run(_run_unary(_respond, _Context())) == RESPONSE_MARKER
        assert sink.entered.wait(WAIT)
        # The writer is stuck in the sink; calls still complete.
        for _ in range(3):
            assert asyncio.run(_run_unary(_respond, _Context())) == RESPONSE_MARKER
        # Nothing has been written yet, and not on the serving thread.
        assert sink.lines == []
        assert threading.get_ident() not in sink.threads
    finally:
        sink.release.set()
        assert grpc_call_log.flush(WAIT)

    assert not sink.timed_out
    assert len(sink.lines) == 4
    assert sink.warnings == []


def test_a_full_queue_drops_lines_counts_them_and_warns_once(monkeypatch):
    sink = _BlockingLogger()
    monkeypatch.setattr(grpc_call_log, "logger", sink)
    record = {"method": EXPORT, "status": "OK"}

    try:
        grpc_call_log._enqueue(dict(record))
        assert sink.entered.wait(WAIT)
        for _ in range(grpc_call_log.QUEUE_SIZE + 2):
            grpc_call_log._enqueue(dict(record))
        assert grpc_call_log.stats()["dropped"] == 2
    finally:
        sink.release.set()
        assert grpc_call_log.flush(WAIT)

    assert len(sink.lines) == grpc_call_log.QUEUE_SIZE + 1
    [(event, counts)] = sink.warnings
    assert event == grpc_call_log.WARNING_EVENT
    assert counts == {"dropped": 2, "failed": 0}


class _FailingLogger:
    def __init__(self):
        self.calls = 0

    def info(self, *args, **kwargs):
        self.calls += 1
        raise RuntimeError("log sink unavailable")

    def warning(self, *args, **kwargs):
        self.calls += 1
        raise RuntimeError("log sink unavailable")


def test_a_failing_log_sink_does_not_change_the_call_or_print(monkeypatch, capsys):
    sink = _FailingLogger()
    monkeypatch.setattr(grpc_call_log, "logger", sink)
    refused = _aborting(grpc.StatusCode.UNAUTHENTICATED)

    assert asyncio.run(_run_unary(_respond, _Context())) == RESPONSE_MARKER
    with pytest.raises(grpc.aio.AbortError):
        asyncio.run(_run_unary(refused, _Context()))
    assert asyncio.run(_intercept(None)) is None
    assert grpc_call_log.flush(WAIT)

    assert grpc_call_log.stats() == {"dropped": 0, "failed": 3}
    # Three lines, then a single warning attempt.
    assert sink.calls == 4
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == ""


def test_a_plain_function_handler_stays_a_plain_function():
    handler = grpc.unary_unary_rpc_method_handler(_respond_sync)
    wrapped = asyncio.run(_intercept(handler))
    context = _Context()

    assert not inspect.iscoroutinefunction(wrapped.unary_unary)
    with _captured() as records:
        assert wrapped.unary_unary(PAYLOAD_MARKER, context) == RESPONSE_MARKER
        context.end()
    [line] = _lines(records)
    assert line["status"] == "OK"


def test_a_streamed_response_is_logged_once_after_the_last_message():
    async def stream(request, context):
        yield "first"
        yield "second"

    handler = grpc.unary_stream_rpc_method_handler(stream)

    async def run():
        wrapped = await _intercept(handler)
        assert inspect.isasyncgenfunction(wrapped.unary_stream)
        context = _Context()
        try:
            return [m async for m in wrapped.unary_stream(PAYLOAD_MARKER, context)]
        finally:
            context.end()

    with _captured() as records:
        messages = asyncio.run(run())

    assert messages == ["first", "second"]
    [line] = _lines(records)
    assert line["status"] == "OK"
    assert line["outcome"] == "ok"


def test_the_handler_keeps_its_serializers():
    def deserialize(data):
        return ("in", data)

    def serialize(message):
        return ("out", message)

    handler = grpc.unary_unary_rpc_method_handler(
        _respond, request_deserializer=deserialize, response_serializer=serialize
    )
    wrapped = asyncio.run(_intercept(handler))
    plain = asyncio.run(_intercept(grpc.unary_unary_rpc_method_handler(_respond)))

    assert wrapped.request_deserializer(b"x") == ("in", b"x")
    assert wrapped.response_serializer("y") == ("out", "y")
    assert wrapped.request_streaming is False
    assert wrapped.response_streaming is False
    assert plain.request_deserializer is None
    assert plain.response_serializer is None


# grpc.server (grpcrunserver)


def test_the_sync_server_gets_a_handler_and_one_line_after_the_status():
    handler = grpc.unary_unary_rpc_method_handler(_respond_sync)
    context = _SyncContext()

    wrapped = _intercept_sync(handler)

    assert not inspect.isawaitable(wrapped)
    assert not inspect.iscoroutinefunction(wrapped.unary_unary)
    with _captured() as records:
        response = wrapped.unary_unary(PAYLOAD_MARKER, context)
        assert grpc_call_log.flush(WAIT)
        before_end = list(_lines(records))
        context.end()

    assert response == RESPONSE_MARKER
    assert before_end == []
    [line] = _lines(records)
    assert set(line) == FIELDS
    assert line["method"] == EXPORT
    assert line["status"] == "OK"


@pytest.mark.parametrize("code", REFUSALS)
def test_the_sync_server_logs_a_refused_call_once(code):
    def refuse(request, context):
        context.abort(code, ABORT_DETAIL)

    wrapped = _intercept_sync(grpc.unary_unary_rpc_method_handler(refuse))

    with _captured() as records:
        with pytest.raises(_Aborted):
            _serve_unary_sync(wrapped, _SyncContext())

    [line] = _lines(records)
    assert line["status"] == code.name
    assert line["outcome"] == "refused"
    assert ABORT_DETAIL not in repr(records)


def test_the_sync_server_logs_an_unknown_method_as_the_token():
    with _captured() as records:
        handler = _intercept_sync(None, _CallDetails(method=CLIENT_PATH))

    assert handler is None
    [line] = _lines(records)
    assert line["method"] == grpc_call_log.UNKNOWN_METHOD
    assert line["status"] == "UNIMPLEMENTED"
    assert CLIENT_PATH not in repr(records)


def test_the_sync_server_logs_a_failed_lookup_once():
    def continuation(_details):
        raise RuntimeError(ABORT_DETAIL)

    interceptor = SyncGrpcCallLogInterceptor()

    with _captured() as records:
        with pytest.raises(RuntimeError):
            interceptor.intercept_service(continuation, _CallDetails())

    [line] = _lines(records)
    assert line["method"] == grpc_call_log.UNKNOWN_METHOD
    assert line["status"] == "UNKNOWN"


def test_the_sync_server_logs_a_failed_serialisation_as_internal():
    def serialize(message):
        raise ValueError(ABORT_DETAIL)

    handler = grpc.unary_unary_rpc_method_handler(
        _respond_sync, response_serializer=serialize
    )
    wrapped = _intercept_sync(handler)

    with _captured() as records:
        with pytest.raises(ValueError):
            _serve_unary_sync(wrapped, _SyncContext())

    [line] = _lines(records)
    assert line["status"] == "INTERNAL"


def test_the_sync_server_logs_a_call_that_ends_mid_handler_as_cancelled():
    def respond_after_end(request, context):
        # The end-of-call callback runs on another thread while this runs.
        context.end()
        return RESPONSE_MARKER

    wrapped = _intercept_sync(grpc.unary_unary_rpc_method_handler(respond_after_end))

    with _captured() as records:
        assert wrapped.unary_unary(PAYLOAD_MARKER, _SyncContext()) == RESPONSE_MARKER

    [line] = _lines(records)
    assert line["status"] == "CANCELLED"


def test_the_sync_server_writes_the_line_on_exit_if_the_call_already_ended():
    wrapped = _intercept_sync(grpc.unary_unary_rpc_method_handler(_respond_sync))

    with _captured() as records:
        context = _SyncContext(accepts_callbacks=False)
        assert wrapped.unary_unary(PAYLOAD_MARKER, context) == RESPONSE_MARKER

    [line] = _lines(records)
    assert line["status"] == "OK"


def test_the_sync_server_streams_and_logs_once():
    def stream(request, context):
        yield "first"
        yield "second"

    wrapped = _intercept_sync(grpc.unary_stream_rpc_method_handler(stream))
    context = _SyncContext()

    with _captured() as records:
        messages = list(wrapped.unary_stream(PAYLOAD_MARKER, context))
        context.end()

    assert messages == ["first", "second"]
    [line] = _lines(records)
    assert line["status"] == "OK"


def test_logging_fields_one_call_binds_are_unbound_for_the_next_call():
    """grpc.server reuses worker threads; each call starts from the thread's
    own context, not from what the previous call bound."""
    seen = []

    def bind_user(request, context):
        structlog.contextvars.bind_contextvars(user_id=USER_ID, user_email=EMAIL)
        return RESPONSE_MARKER

    def look(request, context):
        seen.append(structlog.contextvars.get_contextvars())
        return RESPONSE_MARKER

    structlog.contextvars.bind_contextvars(organization_id=ORG_ID)
    first = _intercept_sync(grpc.unary_unary_rpc_method_handler(bind_user))
    second = _intercept_sync(grpc.unary_unary_rpc_method_handler(look))

    with _captured(structlog.contextvars.merge_contextvars) as records:
        _serve_unary_sync(first, _SyncContext())
        _serve_unary_sync(second, _SyncContext())

    assert seen == [{"organization_id": ORG_ID}]
    assert structlog.contextvars.get_contextvars() == {"organization_id": ORG_ID}
    lines = _lines(records)
    assert len(lines) == 2
    for line in lines:
        assert set(line) == FIELDS


# Choosing the interceptor


def test_the_grpc_server_settings_install_the_aio_interceptor():
    [interceptor] = settings.GRPC_FRAMEWORK["SERVER_INTERCEPTORS"]

    assert isinstance(interceptor, GrpcCallLogInterceptor)
    assert isinstance(interceptor, grpc.aio.ServerInterceptor)


@pytest.mark.parametrize(
    "argv",
    [
        ["manage.py", "grpcrunserver"],
        ["/app/backend/manage.py", "grpcrunserver", "--dev"],
        ["/usr/lib/python3/site-packages/django/__main__.py", "grpcrunserver"],
    ],
)
def test_grpcrunserver_gets_the_sync_interceptor(argv):
    [interceptor] = server_interceptors(argv)

    assert isinstance(interceptor, SyncGrpcCallLogInterceptor)
    assert isinstance(interceptor, grpc.ServerInterceptor)
    assert not isinstance(interceptor, grpc.aio.ServerInterceptor)


@pytest.mark.parametrize(
    "argv",
    [
        ["manage.py", "grpcrunaioserver"],
        ["/app/backend/manage.py", "grpcrunaioserver", "--dev"],
        ["manage.py", "runserver"],
        ["pytest"],
        [],
    ],
)
def test_other_commands_get_the_aio_interceptor(argv):
    [interceptor] = server_interceptors(argv)

    assert isinstance(interceptor, GrpcCallLogInterceptor)
    assert isinstance(interceptor, grpc.aio.ServerInterceptor)
