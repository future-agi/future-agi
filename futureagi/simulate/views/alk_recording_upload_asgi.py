"""Apply the recording request limit and disk spool only to recording uploads."""

import asyncio
import json
import os
import re
import tempfile
import threading
from contextvars import ContextVar

from django.core.exceptions import RequestAborted
from django.core.handlers.asgi import ASGIHandler

from tfc.utils.api_errors import build_error_envelope
from tfc.utils.asgi_uploads import http_path, serve_bounded_upload

_RECORDING_PATH = re.compile(
    r"/simulate/api/alk-simulate/call-executions/[0-9a-fA-F-]{36}"
    r"/recording(?:\.[a-z0-9]+)?/?"
)
_MULTIPART_OVERHEAD_BYTES = 64 * 1024
_SPOOL_MEMORY_BYTES = 2_621_440
_DEFAULT_MAX_CONCURRENT_SPOOLS = 4
_recording_request = ContextVar("recording_request", default=False)


def recording_upload_limit_bytes() -> int:
    return int(os.getenv("ALK_MAX_RECORDING_UPLOAD_MB", "512")) * 1024**2


def recording_upload_max_concurrent_spools() -> int:
    raw = os.getenv("ALK_MAX_CONCURRENT_RECORDING_UPLOADS")
    if raw is None or not raw.strip():
        return _DEFAULT_MAX_CONCURRENT_SPOOLS
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_MAX_CONCURRENT_SPOOLS
    return value if value > 0 else _DEFAULT_MAX_CONCURRENT_SPOOLS


async def _send_busy(send) -> None:
    body = json.dumps(
        build_error_envelope(
            "Too many concurrent recording uploads; retry shortly.",
            status_code=503,
            code="service_unavailable",
        )
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 503,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"retry-after", b"5"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _read_recording_body(receive):
    spool = tempfile.SpooledTemporaryFile(max_size=_SPOOL_MEMORY_BYTES, mode="w+b")
    size = 0
    try:
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                raise RequestAborted
            data = event.get("body", b"")
            if size <= _SPOOL_MEMORY_BYTES < size + len(data):
                # Move to disk before copying the chunk that crosses the threshold.
                await asyncio.to_thread(spool.rollover)
            size += len(data)
            if size > _SPOOL_MEMORY_BYTES:
                await asyncio.to_thread(spool.write, data)
            else:
                spool.write(data)
            if not event.get("more_body", False):
                break
        spool.seek(0)
        return spool
    except BaseException:
        spool.close()
        raise


class RecordingBodyLimit:
    def __init__(self, app, *, max_concurrent: int | None = None):
        self.app = app
        self._max_concurrent = max_concurrent
        self._active_spools = 0
        self._lock = threading.Lock()
        if isinstance(app, ASGIHandler):
            default_read_body = app.read_body

            async def read_body(receive):
                if _recording_request.get():
                    return await _read_recording_body(receive)
                return await default_read_body(receive)

            # Django's reader has no scope argument. Select the spool for this
            # request without changing the global upload threshold or handler class.
            vars(app)["read_body"] = read_body

    def _spool_limit(self) -> int:
        if self._max_concurrent is not None:
            return max(self._max_concurrent, 1)
        return recording_upload_max_concurrent_spools()

    def _try_acquire_spool(self) -> bool:
        limit = self._spool_limit()
        with self._lock:
            if self._active_spools >= limit:
                return False
            self._active_spools += 1
            return True

    def _release_spool(self) -> None:
        with self._lock:
            self._active_spools = max(self._active_spools - 1, 0)

    async def __call__(self, scope, receive, send):
        route = http_path(scope)
        if not _RECORDING_PATH.fullmatch(route):
            return await self.app(scope, receive, send)
        if not self._try_acquire_spool():
            await _send_busy(send)
            return
        # Django removes root_path verbatim from path to obtain path_info.
        mount = (scope.get("root_path") or "").rstrip("/")
        scope = {**scope, "root_path": mount, "path": mount + route}
        token = _recording_request.set(True)
        try:
            await serve_bounded_upload(
                self.app,
                scope,
                receive,
                send,
                limit=recording_upload_limit_bytes() + _MULTIPART_OVERHEAD_BYTES,
                message="The recording exceeds the upload size limit.",
            )
        finally:
            _recording_request.reset(token)
            self._release_spool()
