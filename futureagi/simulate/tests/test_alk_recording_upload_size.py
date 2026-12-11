"""Recording requests stay within the body and file limits throughout upload."""

import asyncio
import io
import json
import runpy
import tempfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from django.core.exceptions import RequestAborted
from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.core.handlers.asgi import ASGIHandler, ASGIRequest
from rest_framework.exceptions import ParseError
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from simulate.views import alk_simulate_ingestion
from simulate.views.alk_recording_upload_asgi import (
    RecordingBodyLimit,
    recording_upload_max_concurrent_spools,
)
from tfc.telemetry.middleware import OTelContextMiddleware

pytestmark = pytest.mark.unit

MIB = 1024**2
CALL_ID = "30000000-0000-4000-8000-000000000001"
CALLS = "/simulate/api/alk-simulate/call-executions"
RECORDING = f"{CALLS}/{CALL_ID}/recording"
ROUTES = [RECORDING + suffix for suffix in ("", "/", ".json", ".json/")]


class BodyReader(ASGIHandler):
    """Use the handler's installed body reader, stopping before URL dispatch."""

    def __init__(self):
        self.bodies = []

    async def __call__(self, scope, receive, send):
        try:
            spool = await self.read_body(receive)
        except RequestAborted:
            return
        with spool:
            self.bodies.append(spool.read())


@pytest.fixture
def spools(monkeypatch):
    opened = []

    class Spool(tempfile.SpooledTemporaryFile):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.writes = []
            self.rollover_threads = []
            opened.append(self)

        def rollover(self):
            self.rollover_threads.append(threading.get_ident())
            super().rollover()

        def write(self, data):
            self.writes.append((self._rolled, threading.get_ident()))
            return super().write(data)

    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", Spool)
    return opened


def deployed_router(monkeypatch, handler):
    monkeypatch.setattr("tfc.telemetry.init_telemetry", lambda *, component: None)
    monkeypatch.setattr("django.core.asgi.get_asgi_application", lambda: handler)
    monkeypatch.setattr("tfc.asgi_startup.warm_http_urlconf", lambda: 0)
    monkeypatch.setattr("tfc.asgi_startup.warm_migration_modules", lambda: 0)
    entrypoint = Path(__file__).parents[2] / "tfc" / "asgi.py"
    return runpy.run_path(str(entrypoint))["http_router"]


def scope(path=RECORDING, *, length=None, prefix=""):
    return {
        "type": "http",
        "method": "POST",
        "root_path": prefix,
        "path": path,
        "headers": [] if length is None else [(b"content-length", length)],
    }


def chunk(data, *, last=False):
    return {"type": "http.request", "body": data, "more_body": not last}


def streamed_scope(path=RECORDING, *, prefix=""):
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "root_path": prefix,
        "path": path,
        "query_string": b"",
        "headers": [(b"host", b"example.test")],
        "client": ("127.0.0.1", 12345),
        "server": ("example.test", 80),
    }


def assert_too_large(send):
    start, end = [call.args[0] for call in send.await_args_list]
    assert start["type"] == "http.response.start" and start["status"] == 413
    assert (b"content-type", b"application/json") in start["headers"]
    assert end["type"] == "http.response.body"
    error = json.loads(end["body"])
    assert error["status"] is False and error["code"] == "payload_too_large"


def assert_busy(send):
    start, end = [call.args[0] for call in send.await_args_list]
    assert start["type"] == "http.response.start" and start["status"] == 503
    assert (b"content-type", b"application/json") in start["headers"]
    assert (b"retry-after", b"5") in start["headers"]
    assert end["type"] == "http.response.body"
    error = json.loads(end["body"])
    assert error["status"] is False and error["code"] == "service_unavailable"


@pytest.mark.parametrize("path", ROUTES)
async def test_declared_length_above_default_never_enters_django(monkeypatch, path):
    monkeypatch.delenv("ALK_MAX_RECORDING_UPLOAD_MB", raising=False)
    limit = 512 * MIB + 64 * 1024
    handler, receive, send = AsyncMock(), AsyncMock(), AsyncMock()
    router = deployed_router(monkeypatch, handler)
    await router(scope(path, length=str(limit + 1).encode()), receive, send)
    handler.assert_not_awaited()
    receive.assert_not_awaited()
    assert_too_large(send)
    # A declaration exactly at the ceiling is not refused.
    await router(scope(path, length=str(limit).encode()), receive, AsyncMock())
    handler.assert_awaited_once()


@pytest.mark.parametrize(
    ("mount", "path"),
    [
        ("/mounted", "/mounted" + RECORDING),
        # Django removes "/mounted/" verbatim, so "//" still routes here.
        ("/mounted/", "/mounted/" + RECORDING),
        ("/mounted/", "/mounted/" + RECORDING + ".json/"),
    ],
)
async def test_mounted_recording_checks_declared_size_before_read(
    monkeypatch, mount, path
):
    monkeypatch.setenv("ALK_MAX_RECORDING_UPLOAD_MB", "1")
    handler, receive, send = AsyncMock(), AsyncMock(), AsyncMock()
    length = str(MIB + 64 * 1024 + 1).encode()
    request_scope = scope(path, length=length, prefix=mount)
    # The guard covers exactly the route Django resolves for this spelling.
    assert ASGIRequest(request_scope, io.BytesIO()).path_info.startswith(RECORDING)
    await RecordingBodyLimit(handler)(request_scope, receive, send)
    handler.assert_not_awaited()
    receive.assert_not_awaited()
    assert_too_large(send)


@pytest.mark.parametrize("length", [None, b"invalid", b"1"])
async def test_first_chunk_over_limit_stops_reading_and_closes_spool(
    monkeypatch, spools, length
):
    monkeypatch.setenv("ALK_MAX_RECORDING_UPLOAD_MB", "1")
    monkeypatch.setattr(
        "simulate.views.alk_recording_upload_asgi._SPOOL_MEMORY_BYTES", 1
    )
    handler = BodyReader()
    receive = AsyncMock(
        side_effect=[chunk(b"x" * (MIB + 64 * 1024)), chunk(b"x"), chunk(b"tail")]
    )
    send = AsyncMock()
    await RecordingBodyLimit(handler)(
        scope("/mounted" + RECORDING + ".json/", length=length, prefix="/mounted"),
        receive,
        send,
    )
    assert_too_large(send)
    assert receive.await_count == 2
    assert handler.bodies == []
    assert len(spools) == 1 and spools[0].closed
    assert spools[0]._rolled and len(spools[0].writes) == 1


@pytest.mark.parametrize(
    ("mount", "path"),
    [
        ("", RECORDING),
        ("", RECORDING + "/"),
        ("/mounted", "/mounted" + RECORDING),
        ("/mounted/", "/mounted/" + RECORDING + ".json/"),
    ],
)
async def test_streamed_over_limit_without_content_length_through_real_asgi_handler(
    monkeypatch, spools, mount, path
):
    """A streamed over-limit recording with no Content-Length stops before
    dispatch through the real ASGIHandler and deployed http_router."""
    monkeypatch.setenv("ALK_MAX_RECORDING_UPLOAD_MB", "1")
    monkeypatch.setattr(
        "simulate.views.alk_recording_upload_asgi._SPOOL_MEMORY_BYTES", 1
    )
    handler = ASGIHandler()
    dispatched = []
    original_create_request = handler.create_request

    def spy_create_request(req_scope, body_file):
        dispatched.append(req_scope["path"])
        return original_create_request(req_scope, body_file)

    monkeypatch.setattr(handler, "create_request", spy_create_request)
    router = deployed_router(monkeypatch, handler)
    receive = AsyncMock(
        side_effect=[
            chunk(b"x" * (MIB + 64 * 1024)),
            chunk(b"x"),
            chunk(b"tail", last=True),
        ]
    )
    send = AsyncMock()
    await router(streamed_scope(path, prefix=mount), receive, send)
    assert_too_large(send)
    assert receive.await_count == 2
    assert dispatched == []
    assert len(spools) == 1 and spools[0]._rolled and spools[0].closed


async def test_concurrent_pre_auth_spools_capped_through_real_asgi_router(
    monkeypatch, spools
):
    """Concurrent pre-auth disk spools are bounded; requests above the cap
    get 503 without reading or spooling, and slots free on disconnect/413."""
    monkeypatch.setenv("ALK_MAX_CONCURRENT_RECORDING_UPLOADS", "2")
    monkeypatch.setenv("ALK_MAX_RECORDING_UPLOAD_MB", "1")
    monkeypatch.setattr(
        "simulate.views.alk_recording_upload_asgi._SPOOL_MEMORY_BYTES", 1
    )
    handler = ASGIHandler()
    router = deployed_router(monkeypatch, handler)

    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]

    def make_slow_receive(idx):
        calls = 0

        async def _receive():
            nonlocal calls
            calls += 1
            if calls == 1:
                return chunk(b"xx")
            entered[idx].set()
            await release[idx].wait()
            return {"type": "http.disconnect"}

        return _receive

    task1 = asyncio.create_task(
        router(streamed_scope(RECORDING), make_slow_receive(0), AsyncMock())
    )
    task2 = asyncio.create_task(
        router(streamed_scope(RECORDING + "/"), make_slow_receive(1), AsyncMock())
    )
    try:
        await asyncio.wait_for(
            asyncio.gather(entered[0].wait(), entered[1].wait()), timeout=5
        )
        assert len(spools) == 2
        assert all(s._rolled and not s.closed for s in spools)

        # Third concurrent recording upload is rejected before reading or spooling.
        other_call = f"{CALLS}/30000000-0000-4000-8000-000000000002/recording.json/"
        third_receive = AsyncMock(return_value=chunk(b"blocked", last=True))
        third_send = AsyncMock()
        await router(
            streamed_scope("/mounted" + other_call, prefix="/mounted"),
            third_receive,
            third_send,
        )
        assert_busy(third_send)
        third_receive.assert_not_awaited()
        assert len(spools) == 2

        # Disconnecting the first upload frees its slot for a new upload.
        release[0].set()
        await asyncio.wait_for(task1, timeout=5)
        assert sum(s.closed for s in spools) == 1

        fourth_receive = AsyncMock(
            side_effect=[chunk(b"x" * (MIB + 64 * 1024)), chunk(b"x")]
        )
        fourth_send = AsyncMock()
        await router(streamed_scope(RECORDING), fourth_receive, fourth_send)
        assert_too_large(fourth_send)
        assert len(spools) == 3 and spools[2].closed
    finally:
        for ev in release:
            ev.set()
        await asyncio.gather(task1, task2, return_exceptions=True)

    assert all(s.closed for s in spools)


async def test_non_recording_routes_bypass_recording_spool_cap(monkeypatch, spools):
    monkeypatch.setenv("ALK_MAX_CONCURRENT_RECORDING_UPLOADS", "1")
    monkeypatch.setattr(
        "simulate.views.alk_recording_upload_asgi._SPOOL_MEMORY_BYTES", 1
    )
    handler = BodyReader()
    app = RecordingBodyLimit(handler)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_receive():
        nonlocal calls
        calls += 1
        if calls == 1:
            return chunk(b"xx")
        entered.set()
        await release.wait()
        return {"type": "http.disconnect"}

    task = asyncio.create_task(app(scope(), slow_receive, AsyncMock()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await app(
            scope(f"{CALLS}/{CALL_ID}/result/"),
            AsyncMock(return_value=chunk(b"other", last=True)),
            AsyncMock(),
        )
        assert handler.bodies == [b"other"]
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=5)


async def test_spool_slot_released_after_handler_error(monkeypatch):
    monkeypatch.setenv("ALK_MAX_CONCURRENT_RECORDING_UPLOADS", "1")
    calls = 0

    async def flaky_app(req_scope, receive, send):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")

    app = RecordingBodyLimit(flaky_app)
    with pytest.raises(RuntimeError, match="boom"):
        await app(scope(), AsyncMock(), AsyncMock())

    send = AsyncMock()
    await app(scope(), AsyncMock(), send)
    send.assert_not_awaited()
    assert calls == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 4),
        ("", 4),
        ("   ", 4),
        ("not-an-int", 4),
        ("0", 4),
        ("-2", 4),
        ("2", 2),
    ],
)
def test_max_concurrent_spools_env_parsing(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("ALK_MAX_CONCURRENT_RECORDING_UPLOADS", raising=False)
    else:
        monkeypatch.setenv("ALK_MAX_CONCURRENT_RECORDING_UPLOADS", raw)
    assert recording_upload_max_concurrent_spools() == expected


@pytest.mark.parametrize("mount", ["", "/mounted", "/mounted/"])
async def test_exact_limit_arrives_intact_with_disk_writes_off_loop(
    monkeypatch, settings, spools, mount
):
    settings.FILE_UPLOAD_MAX_MEMORY_SIZE = 1024**3
    monkeypatch.setenv("ALK_MAX_RECORDING_UPLOAD_MB", "3")
    handler = BodyReader()
    router = deployed_router(monkeypatch, handler)
    prefix = b"a" * (5 * MIB // 2)
    tail = b"c" * (MIB // 2 + 64 * 1024 - 1)
    receive = AsyncMock(
        side_effect=[chunk(prefix), chunk(b"b"), chunk(tail, last=True)]
    )
    send = AsyncMock()
    await router(scope(mount + RECORDING, prefix=mount), receive, send)
    assert handler.bodies == [prefix + b"b" + tail]
    send.assert_not_awaited()
    (spool,) = spools
    assert spool.closed
    assert [rolled for rolled, _ in spool.writes] == [False, True, True]
    (rollover_thread,) = spool.rollover_threads
    loop_thread = threading.get_ident()
    assert rollover_thread != loop_thread
    assert all(thread != loop_thread for rolled, thread in spool.writes if rolled)


async def test_disconnect_closes_partial_recording_without_response(
    monkeypatch, settings, spools
):
    settings.FILE_UPLOAD_MAX_MEMORY_SIZE = 1024
    monkeypatch.setattr(
        "simulate.views.alk_recording_upload_asgi._SPOOL_MEMORY_BYTES", 1
    )
    handler, send = BodyReader(), AsyncMock()
    receive = AsyncMock(side_effect=[chunk(b"part"), {"type": "http.disconnect"}])
    await RecordingBodyLimit(handler)(scope(), receive, send)
    assert handler.bodies == []
    (spool,) = spools
    assert spool._rolled and spool.closed
    send.assert_not_awaited()


@pytest.mark.parametrize(
    "path", [f"{CALLS}/{CALL_ID}/result/", f"{CALLS}/no/recording/"]
)
async def test_other_routes_keep_default_reader(monkeypatch, settings, spools, path):
    monkeypatch.setenv("ALK_MAX_RECORDING_UPLOAD_MB", "0")
    settings.FILE_UPLOAD_MAX_MEMORY_SIZE = 1
    handler = BodyReader()
    receive = AsyncMock(side_effect=[chunk(b"abc", last=True)])
    app = RecordingBodyLimit(handler)
    await app(scope(), AsyncMock(return_value=chunk(b"ok", last=True)), AsyncMock())
    await app(scope(path, length=b"65537"), receive, AsyncMock())
    assert handler.bodies == [b"ok", b"abc"]
    assert [spool._rolled for spool in spools] == [False, True]


@pytest.mark.parametrize("path", ROUTES)
def test_tracing_leaves_recording_body_unread(settings, path):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.ALLOWED_HOSTS = ["example.test"]
    request = APIRequestFactory().post(
        path,
        {"kind": "combined", "file": SimpleUploadedFile("call.wav", b"abc")},
        format="multipart",
        HTTP_HOST="example.test",
        SCRIPT_NAME="/mounted",
    )
    span = Mock()
    OTelContextMiddleware(lambda request: None)._capture_request(span, request)
    attributes = {call.args[0] for call in span.set_attribute.call_args_list}
    assert "http.request.headers" in attributes
    assert "http.request.files" not in attributes
    assert "http.request.body" not in attributes
    assert not request._read_started


def form(fields):
    raw = APIRequestFactory().post(RECORDING, fields, format="multipart")
    return Request(raw, parsers=[alk_simulate_ingestion.RecordingMultiPartParser()])


@pytest.fixture
def small_field_budget(monkeypatch):
    monkeypatch.setattr(alk_simulate_ingestion, "_MAX_RECORDING_FIELD_BYTES", 10)
    monkeypatch.setattr(
        alk_simulate_ingestion.RecordingUploadHandler, "chunk_size", 4096
    )


@pytest.mark.parametrize("size", [3, 32 * 1024])
def test_recording_uses_disk_and_keeps_form_fields(
    settings, tmp_path, small_field_budget, size
):
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path)
    content = b"r" * size
    request = form({"kind": "stereo", "file": SimpleUploadedFile("call.wav", content)})
    with request.FILES["file"] as upload:
        assert isinstance(upload, TemporaryUploadedFile)
        assert upload.read() == content
        assert request.data["kind"] == "stereo"
    assert not list(tmp_path.iterdir())


def test_long_form_field_stops_parsing_before_its_end(
    settings, tmp_path, small_field_budget
):
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path)
    request = form(
        {"file": SimpleUploadedFile("call.wav", b"abc"), "note": "x" * (32 * 1024)}
    )
    with pytest.raises(ParseError, match="form fields exceed the size limit"):
        request.FILES.get("file")
    assert request.stream.read(1)
    assert not list(tmp_path.iterdir())


def test_repeated_fields_share_one_budget(settings, tmp_path, small_field_budget):
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path)
    request = form(
        {"kind": ["stereo", "stereo"], "file": SimpleUploadedFile("call.wav", b"abc")}
    )
    with pytest.raises(ParseError, match="form fields exceed the size limit"):
        request.FILES.get("file")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("second_name", ["file", "track"])
def test_second_file_part_is_refused_and_removed(settings, tmp_path, second_name):
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path)
    fields = {"file": [SimpleUploadedFile("first.wav", b"abc")]}
    fields.setdefault(second_name, []).append(SimpleUploadedFile("second.wav", b"def"))
    request = form(fields)
    with pytest.raises(ParseError, match="Only one recording file"):
        request.FILES.get("file")
    assert not list(tmp_path.iterdir())
