"""A real grpc.aio server runs the call log's end-of-call callback.

The server listens on a free local port and serves one bytes-in, bytes-out
method. All values are synthetic.
"""

import asyncio
import time

import pytest

grpc = pytest.importorskip("grpc")
pytest.importorskip("grpc.aio")

import tfc.grpc_call_log as grpc_call_log  # noqa: E402

SERVICE = "synthetic.Echo"
METHOD = f"/{SERVICE}/Call"
MISSING = f"/{SERVICE}/Missing"
WAIT = 5.0


class _RecordingLogger:
    def __init__(self):
        self.lines = []

    def info(self, event, **fields):
        self.lines.append({"event": event, **fields})

    def warning(self, event, **fields):
        pass


def _same(value):
    return value


async def _echo(request, context):
    return request


async def _written(sink, count):
    # The server runs end-of-call callbacks when its task for the call is done,
    # which can be after the client has its reply.
    deadline = time.monotonic() + WAIT
    while len(sink.lines) < count and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert grpc_call_log.flush(WAIT)
    return list(sink.lines)


async def _call_served_and_missing(sink):
    handler = grpc.unary_unary_rpc_method_handler(
        _echo, request_deserializer=_same, response_serializer=_same
    )
    server = grpc.aio.server(interceptors=[grpc_call_log.GrpcCallLogInterceptor()])
    server.add_generic_rpc_handlers(
        (grpc.method_handlers_generic_handler(SERVICE, {"Call": handler}),)
    )
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
            reply = await channel.unary_unary(METHOD)(b"ping", timeout=WAIT)
            served = await _written(sink, 1)
            with pytest.raises(grpc.aio.AioRpcError) as missing:
                await channel.unary_unary(MISSING)(b"ping", timeout=WAIT)
            both = await _written(sink, 2)
    finally:
        await server.stop(None)
    return reply, missing.value.code(), served, both


def test_a_real_aio_server_runs_the_end_of_call_hook_once(monkeypatch):
    assert grpc_call_log.flush(WAIT)
    sink = _RecordingLogger()
    monkeypatch.setattr(grpc_call_log, "logger", sink)
    ended = []
    original_ended = grpc_call_log._Call.ended

    def recording_ended(self):
        ended.append(self.method)
        original_ended(self)

    monkeypatch.setattr(grpc_call_log._Call, "ended", recording_ended)

    reply, missing_code, served, both = asyncio.run(_call_served_and_missing(sink))

    assert reply == b"ping"
    # The server's done callback, not the handler's exit, wrote the line.
    assert ended == [METHOD]
    [line] = served
    assert line["method"] == METHOD
    assert line["status"] == "OK"
    assert line["outcome"] == "ok"
    assert missing_code == grpc.StatusCode.UNIMPLEMENTED
    [_, unknown] = both
    assert unknown["method"] == grpc_call_log.UNKNOWN_METHOD
    assert unknown["status"] == "UNIMPLEMENTED"
    assert unknown["outcome"] == "error"
