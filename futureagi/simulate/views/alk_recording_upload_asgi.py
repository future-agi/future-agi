"""Apply the recording request limit and disk spool only to recording uploads."""

import asyncio
import os
import re
import tempfile
from contextvars import ContextVar

from django.core.exceptions import RequestAborted
from django.core.handlers.asgi import ASGIHandler

from tfc.utils.asgi_uploads import http_path, serve_bounded_upload

_RECORDING_PATH = re.compile(
    r"/simulate/api/alk-simulate/call-executions/[0-9a-fA-F-]{36}"
    r"/recording(?:\.[a-z0-9]+)?/?"
)
_MULTIPART_OVERHEAD_BYTES = 64 * 1024
_SPOOL_MEMORY_BYTES = 2_621_440
_recording_request = ContextVar("recording_request", default=False)


def recording_upload_limit_bytes() -> int:
    return int(os.getenv("ALK_MAX_RECORDING_UPLOAD_MB", "512")) * 1024**2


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
    def __init__(self, app):
        self.app = app
        if isinstance(app, ASGIHandler):
            default_read_body = app.read_body

            async def read_body(receive):
                if _recording_request.get():
                    return await _read_recording_body(receive)
                return await default_read_body(receive)

            # Django's reader has no scope argument. Select the spool for this
            # request without changing the global upload threshold or handler class.
            vars(app)["read_body"] = read_body

    async def __call__(self, scope, receive, send):
        route = http_path(scope)
        if not _RECORDING_PATH.fullmatch(route):
            return await self.app(scope, receive, send)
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
