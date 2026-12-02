"""Recording upload size is enforced before Django's ASGI handler buffers the body."""

import io
import json
import runpy
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from django.core.exceptions import RequestAborted
from django.core.files.uploadedfile import TemporaryUploadedFile
from django.core.handlers import asgi as django_asgi
from django.http import HttpRequest
from django.test import RequestFactory
from rest_framework.exceptions import ParseError

from simulate.views import alk_recording_upload_asgi
from simulate.views.alk_recording_upload_asgi import (
    RecordingBodyLimit,
    spool_recordings_to_disk,
)
from simulate.views.alk_simulate_ingestion import RecordingMultiPartParser
from tfc import asgi_startup
from tfc.telemetry.middleware import OTelContextMiddleware, is_sensitive_body_path

pytestmark = pytest.mark.unit

MIB = 1024 * 1024
CALL_ID = "3f1c2a4e-8b7d-4c1e-9a2f-5d6e7f8a9b0c"
ALK_BASE = "/simulate/api/alk-simulate/call-executions"
RECORDING_PATH = f"{ALK_BASE}/{CALL_ID}/recording/"
# Every routed form of the recording action.
RECORDING_PATHS = [
    RECORDING_PATH,
    f"{ALK_BASE}/{CALL_ID}/recording",
    f"{ALK_BASE}/{CALL_ID}/recording.json",
    f"{ALK_BASE}/{CALL_ID}/recording.json/",
]


@pytest.fixture(autouse=True)
def default_recording_limit(monkeypatch):
    monkeypatch.delenv("ALK_MAX_RECORDING_UPLOAD_MB", raising=False)


@pytest.fixture
def body_app(settings, monkeypatch):
    # The default spool stays in memory while the recording spool rolls to disk
    # on its first write, so `_rolled` shows which reader ran, and rejected
    # bodies prove cleanup of a file on disk.
    settings.FILE_UPLOAD_MAX_MEMORY_SIZE = 1024**3
    monkeypatch.setattr(alk_recording_upload_asgi, "RECORDING_SPOOL_MEMORY_BYTES", 1)
    original = tempfile.SpooledTemporaryFile
    spools = []
    dispatched = []

    def spool(*args, **kwargs):
        value = original(*args, **kwargs)
        spools.append(value)
        return value

    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", spool)
    handler = spool_recordings_to_disk(object.__new__(django_asgi.ASGIHandler))

    async def app(scope, receive, send):
        # The deployed handler's read_body; URL dispatch is skipped. Django's
        # handler likewise returns without a response on RequestAborted.
        try:
            body = await handler.read_body(receive)
        except RequestAborted:
            return
        try:
            content = body.read()
            dispatched.append(content)
        finally:
            body.close()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": content})

    return app, spools, dispatched


def load_http_router(monkeypatch, django_app):
    monkeypatch.setattr("tfc.telemetry.init_telemetry", lambda *, component: None)
    monkeypatch.setattr("django.core.asgi.get_asgi_application", lambda: django_app)
    monkeypatch.setattr(asgi_startup, "warm_http_urlconf", lambda: 0)
    # Execute the actual composition root with only unrelated startup adapters
    # disabled, so removing the tfc.asgi wiring fails these tests too.
    module = runpy.run_path(str(Path(__file__).parents[2] / "tfc" / "asgi.py"))
    return module["http_router"]


def scope(path=RECORDING_PATH, headers=(), **extra):
    return {
        "type": "http",
        "path": path,
        "method": "POST",
        "headers": list(headers),
        **extra,
    }


def chunk(body, *, more=True):
    return {"type": "http.request", "body": body, "more_body": more}


def assert_413(sent):
    assert [message["type"] for message in sent] == [
        "http.response.start",
        "http.response.body",
    ]
    assert sent[0]["status"] == 413
    error = json.loads(sent[1]["body"])
    assert error["status"] is False
    assert error["code"] == "payload_too_large"


@pytest.mark.parametrize("path", RECORDING_PATHS)
async def test_declared_600_mib_recording_never_enters_django_or_reads_body(
    monkeypatch, path
):
    app = AsyncMock(
        side_effect=AssertionError("Do not enter Django for a known oversized request")
    )
    receive = AsyncMock(side_effect=AssertionError("Do not read an oversized body"))
    send = AsyncMock()
    router = load_http_router(monkeypatch, app)
    await router(
        scope(path, [(b"content-length", str(600 * MIB).encode())]), receive, send
    )
    app.assert_not_awaited()
    receive.assert_not_awaited()
    assert_413([call.args[0] for call in send.await_args_list])


async def test_chunked_recording_without_length_is_cut_off_after_the_limit(
    monkeypatch, body_app
):
    monkeypatch.setenv("ALK_MAX_RECORDING_UPLOAD_MB", "1")
    app, spools, dispatched = body_app
    router = load_http_router(monkeypatch, app)
    chunk_size = 64 * 1024
    received = 0
    sent = []

    async def receive():
        nonlocal received
        assert received < 4 * MIB, "The rejected upload must not be drained"
        received += chunk_size
        return chunk(b"x" * chunk_size)

    async def send(message):
        sent.append(message)

    await router(scope(), receive, send)
    assert_413(sent)
    # Cut off once the 1 MiB file allowance plus multipart framing is passed.
    assert MIB < received <= MIB + 64 * 1024 + chunk_size
    assert dispatched == []
    assert len(spools) == 1 and spools[0].closed and spools[0]._rolled


@pytest.mark.parametrize(
    "headers", [[], [(b"content-length", b"1")], [(b"content-length", b"invalid")]]
)
@pytest.mark.parametrize("prefix", ["", "/hosted"])
@pytest.mark.parametrize("path", RECORDING_PATHS)
async def test_actual_bytes_stop_the_spool_whatever_the_declared_length(
    body_app, monkeypatch, headers, prefix, path
):
    monkeypatch.setattr(
        alk_recording_upload_asgi, "recording_request_limit_bytes", lambda: 8
    )
    app, spools, dispatched = body_app
    chunks = iter(
        [
            chunk(b"1234"),
            chunk(b"5678"),
            chunk(b"9"),
            chunk(b"unread tail", more=False),
        ]
    )
    reads = 0
    sent = []

    async def receive():
        nonlocal reads
        reads += 1
        return next(chunks)

    async def send(message):
        sent.append(message)

    await RecordingBodyLimit(app)(
        scope(prefix + path, headers, root_path=prefix), receive, send
    )
    assert_413(sent)
    assert reads == 3
    assert dispatched == []
    assert len(spools) == 1 and spools[0].closed and spools[0]._rolled


async def test_recording_within_the_limit_reaches_django_intact(body_app, monkeypatch):
    monkeypatch.setattr(
        alk_recording_upload_asgi, "recording_request_limit_bytes", lambda: 8
    )
    app, spools, dispatched = body_app
    chunks = iter([chunk(b"1234"), chunk(b"5678", more=False)])
    sent = []

    async def receive():
        return next(chunks)

    async def send(message):
        sent.append(message)

    await RecordingBodyLimit(app)(scope(), receive, send)
    assert sent[0]["status"] == 200
    assert sent[1]["body"] == b"12345678"
    assert dispatched == [b"12345678"]
    assert len(spools) == 1 and spools[0].closed and spools[0]._rolled


async def test_client_disconnect_mid_recording_closes_spool_without_a_413(body_app):
    app, spools, dispatched = body_app
    messages = iter([chunk(b"1234"), chunk(b"5678"), {"type": "http.disconnect"}])
    reads = 0
    sent = []

    async def receive():
        nonlocal reads
        reads += 1
        return next(messages)

    async def send(message):
        sent.append(message)

    await RecordingBodyLimit(app)(scope(), receive, send)
    assert sent == [] and dispatched == []
    assert reads == 3
    assert len(spools) == 1 and spools[0].closed and spools[0]._rolled


@pytest.mark.parametrize(
    "path",
    [
        f"{ALK_BASE}/{CALL_ID}/result/",
        f"{ALK_BASE}/{CALL_ID}/status/",
        f"{ALK_BASE}/not-a-call-id/recording/",
        "/model-hub/datasets/upload/",
    ],
)
async def test_other_routes_keep_their_existing_upload_policy(path):
    app = AsyncMock()
    receive = AsyncMock()
    send = AsyncMock()
    request_scope = scope(path, [(b"content-length", str(600 * MIB).encode())])
    await RecordingBodyLimit(app)(request_scope, receive, send)
    app.assert_awaited_once_with(request_scope, receive, send)
    send.assert_not_awaited()


def body_reader(handler, bodies):
    # Reads the body as Django's handler does, then records where it was kept.
    async def app(scope, receive, send):
        body = await handler.read_body(receive)
        try:
            bodies.append((body._rolled, body.read()))
        finally:
            body.close()

    return app


def eight_byte_receive():
    chunks = iter([chunk(b"1234"), chunk(b"5678", more=False)])

    async def receive():
        return next(chunks)

    return receive


@pytest.mark.parametrize("path", RECORDING_PATHS)
async def test_accepted_recording_body_is_spooled_to_a_temporary_file(
    settings, monkeypatch, path
):
    settings.FILE_UPLOAD_MAX_MEMORY_SIZE = 1024**3
    monkeypatch.setattr(alk_recording_upload_asgi, "RECORDING_SPOOL_MEMORY_BYTES", 4)
    handler = spool_recordings_to_disk(object.__new__(django_asgi.ASGIHandler))
    bodies = []
    app = RecordingBodyLimit(body_reader(handler, bodies))
    await app(scope(path), eight_byte_receive(), AsyncMock())
    assert bodies == [(True, b"12345678")]


async def test_other_request_bodies_keep_the_default_spool(settings, monkeypatch):
    settings.FILE_UPLOAD_MAX_MEMORY_SIZE = 1024**3
    monkeypatch.setattr(alk_recording_upload_asgi, "RECORDING_SPOOL_MEMORY_BYTES", 4)
    handler = spool_recordings_to_disk(object.__new__(django_asgi.ASGIHandler))
    bodies = []
    app = RecordingBodyLimit(body_reader(handler, bodies))
    result_path = f"{ALK_BASE}/{CALL_ID}/result/"
    await app(scope(), eight_byte_receive(), AsyncMock())
    await app(scope(result_path), eight_byte_receive(), AsyncMock())
    # A body read outside any request keeps the default too.
    await body_reader(handler, bodies)(scope(), eight_byte_receive(), AsyncMock())
    assert bodies == [
        (True, b"12345678"),
        (False, b"12345678"),
        (False, b"12345678"),
    ]


async def test_large_recording_is_written_to_the_rolled_file_off_the_event_loop(
    settings, monkeypatch
):
    settings.FILE_UPLOAD_MAX_MEMORY_SIZE = 1024**3
    original = alk_recording_upload_asgi.sync_to_async
    offloaded = []

    def tracking_sync_to_async(func, **kwargs):
        offloaded.append(kwargs)
        return original(func, **kwargs)

    monkeypatch.setattr(
        alk_recording_upload_asgi, "sync_to_async", tracking_sync_to_async
    )
    handler = spool_recordings_to_disk(object.__new__(django_asgi.ASGIHandler))
    piece = b"x" * MIB
    # The default 2.5 MiB threshold is crossed by the third chunk; the two
    # chunks after it are written to the file on disk.
    messages = iter([chunk(piece)] * 4 + [chunk(piece, more=False)])
    bodies = []

    async def receive():
        return next(messages)

    app = RecordingBodyLimit(body_reader(handler, bodies))
    await app(scope(), receive, AsyncMock())
    [(rolled, content)] = bodies
    assert rolled is True
    assert content.count(b"x") == len(content) == 5 * MIB
    assert offloaded == [{"thread_sensitive": False}] * 2


def test_spool_leaves_other_applications_unchanged():
    app = AsyncMock()
    assert spool_recordings_to_disk(app) is app


def test_deployed_http_router_spools_recordings_in_djangos_handler(monkeypatch):
    handler = object.__new__(django_asgi.ASGIHandler)
    load_http_router(monkeypatch, handler)
    assert "read_body" in vars(handler)


@pytest.mark.parametrize("path", RECORDING_PATHS)
def test_request_tracing_never_reads_a_recording_body(path):
    assert is_sensitive_body_path(path)
    request = RequestFactory().post(path, data={"kind": "mixed", "sha256": "0" * 64})
    span = MagicMock()

    OTelContextMiddleware(lambda request: None)._capture_request(span, request)

    captured_attributes = [call.args[0] for call in span.set_attribute.call_args_list]
    assert "http.request.body" not in captured_attributes
    assert "http.request.files" not in captured_attributes
    # Not even read: the recording is parsed once, by the view.
    assert not hasattr(request, "_body")


BOUNDARY = "recording-form-boundary"
FORM_MEDIA_TYPE = f"multipart/form-data; boundary={BOUNDARY}"


def multipart_body(*parts):
    body = b""
    for name, filename, content in parts:
        disposition = f'form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{filename}"'
        body += f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n\r\n".encode()
        body += content + b"\r\n"
    return body + f"--{BOUNDARY}--\r\n".encode()


def parse_recording_form(body):
    request = HttpRequest()
    request.META = {"CONTENT_TYPE": FORM_MEDIA_TYPE, "CONTENT_LENGTH": str(len(body))}
    return RecordingMultiPartParser().parse(
        io.BytesIO(body), FORM_MEDIA_TYPE, {"request": request, "encoding": "utf-8"}
    )


def test_recording_form_keeps_its_one_file_in_a_temporary_file(settings, tmp_path):
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path)
    parsed = parse_recording_form(
        multipart_body(("kind", None, b"mixed"), ("file", "call.wav", b"RIFF"))
    )
    upload = parsed.files["file"]
    try:
        assert isinstance(upload, TemporaryUploadedFile)
        assert upload.read() == b"RIFF"
        assert parsed.data["kind"] == "mixed"
    finally:
        upload.close()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("second_name", ["file", "other"])
def test_recording_form_with_a_second_file_part_is_rejected_and_cleaned_up(
    settings, tmp_path, second_name
):
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path)
    body = multipart_body(
        ("file", "call.wav", b"RIFF"), (second_name, "more.wav", b"RIFF")
    )
    with pytest.raises(ParseError):
        parse_recording_form(body)
    # The first file is closed, and no file was opened for the second part.
    assert list(tmp_path.iterdir()) == []
