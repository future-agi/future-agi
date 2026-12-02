"""Limit ALK recording uploads before Django ASGI's own whole-request body spool."""

from __future__ import annotations

import json
import os
import re
import tempfile
from contextvars import ContextVar

from asgiref.sync import sync_to_async
from django.core.exceptions import RequestAborted
from django.core.handlers.asgi import ASGIHandler

from tfc.utils.api_errors import build_error_envelope

# The router also serves the action with a format suffix, such as ".json".
_RECORDING_PATH = re.compile(
    r"^/simulate/api/alk-simulate/call-executions/[0-9a-fA-F-]{36}"
    r"/recording(?:\.[a-z0-9]+)?/?$"
)
# Multipart boundaries, part headers and the small form fields sent beside the
# file (filename, sha256, kind) fit comfortably inside this allowance.
_MULTIPART_OVERHEAD_BYTES = 64 * 1024
# A recording request body larger than this is spooled to a temporary file
# rather than memory. Django's own default for FILE_UPLOAD_MAX_MEMORY_SIZE.
RECORDING_SPOOL_MEMORY_BYTES = 2_621_440
# Set while RecordingBodyLimit hands a recording request to Django.
_recording_request: ContextVar[bool] = ContextVar("recording_request", default=False)


def recording_upload_limit_bytes() -> int:
    """Largest accepted recording file. The default covers the longest call
    (max_call_duration_in_minutes <= 180): an 8 kHz 16-bit WAV is ~1 MB/min
    mono, ~2 MB/min stereo, so 180 min is ~345 MB. Env-tunable for higher
    sample rates."""
    return int(os.getenv("ALK_MAX_RECORDING_UPLOAD_MB", "512")) * 1024 * 1024


def recording_request_limit_bytes() -> int:
    return recording_upload_limit_bytes() + _MULTIPART_OVERHEAD_BYTES


async def _send_too_large(send):
    body = json.dumps(
        build_error_envelope(
            "The recording exceeds the upload size limit.",
            status_code=413,
            code="payload_too_large",
        )
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class RecordingBodyLimit:
    """Wrap Django, not its middleware: ASGIHandler buffers before middleware.

    Content-Length is an early rejection hint; the received bytes are counted
    too, so chunked requests without Content-Length are cut off at the same
    limit. Other HTTP routes and protocols are untouched.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        prefix = scope.get("root_path", "")
        if prefix and path.startswith(prefix):
            path = path[len(prefix) :]
        if scope["type"] != "http" or not _RECORDING_PATH.match(path):
            return await self.app(scope, receive, send)
        limit = recording_request_limit_bytes()
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    length = int(value)
                except ValueError:
                    continue  # Still count actual bytes; Django validates headers.
                if length > limit:
                    await _send_too_large(send)
                    return
        received = 0
        rejected = False
        complete = False

        async def bounded_receive():
            nonlocal received, rejected, complete
            if rejected:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request" and not complete:
                received += len(message.get("body", b""))
                if received > limit:
                    rejected = True
                    # A normal disconnect makes ASGIHandler close its partially
                    # filled spool and return before dispatching any view.
                    return {"type": "http.disconnect"}
                complete = not message.get("more_body", False)
            return message

        token = _recording_request.set(True)
        try:
            await self.app(scope, bounded_receive, send)
        finally:
            _recording_request.reset(token)
        if rejected:
            await _send_too_large(send)


async def _read_recording_body(receive):
    """``ASGIHandler.read_body`` with a small in-memory threshold."""
    body_file = tempfile.SpooledTemporaryFile(
        max_size=RECORDING_SPOOL_MEMORY_BYTES, mode="w+b"
    )
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            body_file.close()
            raise RequestAborted()
        if "body" in message:
            if getattr(body_file, "_rolled", False):
                write = sync_to_async(body_file.write, thread_sensitive=False)
                await write(message["body"])
            else:
                body_file.write(message["body"])
        if not message.get("more_body", False):
            break
    body_file.seek(0)
    return body_file


def spool_recordings_to_disk(handler):
    """Spool recording request bodies to a temporary file in Django's handler.

    ``ASGIHandler.read_body`` keeps a body in memory up to the global
    FILE_UPLOAD_MAX_MEMORY_SIZE (1 GB), so an accepted recording would sit in
    memory before the view runs. Other requests keep the default spool. Any
    other application is returned unchanged.
    """
    if not isinstance(handler, ASGIHandler):
        return handler
    default_read_body = handler.read_body

    async def read_body(receive):
        if _recording_request.get():
            return await _read_recording_body(receive)
        return await default_read_body(receive)

    # Set on the instance dict so this handler's method is shadowed, not the class.
    vars(handler)["read_body"] = read_body
    return handler
