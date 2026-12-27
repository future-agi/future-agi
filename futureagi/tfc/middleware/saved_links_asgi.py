"""Saved file URLs in everything the app sends, written for the current store.

Full URLs of uploaded files are saved in dataset cells, spans, calls and
prompts. After uploads move to another store they still name the old one.
``SavedLinksApp`` wraps the whole ASGI application, so it covers the API, MCP
and the sockets in one place, and it sees a body only once the views are done
with it, recordings a user may not hear already taken out. The rewrite itself
is ``tfc.utils.storage_client.relink_saved_urls``; without
STORAGE_REWRITE_OLD_LINKS messages pass through untouched.
"""

from __future__ import annotations

from typing import Any

from tfc.utils import storage_client
from tfc.utils.storage_config import rewrites_old_links

# A body whose length is declared is collected up to this size and sent with
# its new length. A longer one is sent as it comes, without a length.
_COLLECT_MAX_BYTES = 8 * 1024 * 1024

_TEXT_TYPES = frozenset(
    {
        b"application/json",
        b"application/x-ndjson",
        b"application/ndjson",
        b"application/jsonl",
        b"application/x-jsonlines",
        b"application/csv",
        b"application/xml",
    }
)
# A body with one of these is left as it is: it is compressed, a part of a
# file, or named byte for byte by its tag. So is one with Cache-Control:
# no-transform, which a view sets on a stored file it returns as it is. A view
# that compresses or tags a body with saved URLs rewrites them itself.
_FIXED_BODY_HEADERS = frozenset({b"content-encoding", b"content-range", b"etag"})


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> bytes:
    return next((value for key, value in headers if key.lower() == name), b"")


def _is_rewritable(headers: list[tuple[bytes, bytes]]) -> bool:
    if any(name.lower() in _FIXED_BODY_HEADERS for name, _ in headers):
        return False
    if b"no-transform" in _header(headers, b"cache-control").lower():
        return False
    kind = _header(headers, b"content-type").split(b";")[0].strip().lower()
    return kind.startswith(b"text/") or kind in _TEXT_TYPES or kind.endswith(b"+json")


def _with_length(message: dict[str, Any], length: int | None) -> dict[str, Any]:
    """The start of a response with another Content-Length, or with none."""
    headers = [
        (name, value)
        for name, value in message["headers"]
        if name.lower() != b"content-length"
    ]
    if length is not None:
        headers.append((b"content-length", str(length).encode("ascii")))
    return {**message, "headers": headers}


class _HttpSend:
    """``send`` for one HTTP response."""

    def __init__(self, send):
        self._send = send
        # The start message, while the body is being collected.
        self._start: dict[str, Any] | None = None
        self._declared = 0
        # The collected body. Joined once: a file comes in thousands of pieces.
        self._pieces: list[bytes] = []
        self._collected = 0
        # The end of a streamed piece: a URL that may go on.
        self._held = b""
        self._rewriting = False

    async def __call__(self, message):
        kind = message["type"]
        if kind == "http.response.start":
            await self._begin(message)
        elif kind == "http.response.body" and self._rewriting:
            await self._body(message)
        else:
            if self._start is not None:
                await self._stop_collecting(self._start)
            await self._send(message)

    async def _begin(self, message):
        headers = list(message.get("headers") or [])
        if not _is_rewritable(headers):
            await self._send(message)
            return
        self._rewriting = True
        message = {**message, "headers": headers}
        length = _header(headers, b"content-length")
        if length.isdigit() and int(length) <= _COLLECT_MAX_BYTES:
            self._start = message
            self._declared = int(length)
        else:
            await self._send(_with_length(message, None) if length else message)

    async def _stop_collecting(self, start):
        self._start = None
        self._held, self._pieces = b"".join(self._pieces), []
        await self._send(_with_length(start, None))

    async def _body(self, message):
        chunk = bytes(message.get("body", b""))
        more = message.get("more_body", False)
        if self._start is not None:
            self._pieces.append(chunk)
            self._collected += len(chunk)
            if not more:
                await self._whole(self._start, message, b"".join(self._pieces))
                return
            if self._collected <= _COLLECT_MAX_BYTES:
                return
            await self._stop_collecting(self._start)
            data = self._held
        else:
            data = self._held + chunk
        cut = storage_client.saved_url_cut(data) if more else len(data)
        self._held = data[cut:]
        body = storage_client.relink_saved_urls(data[:cut])
        # An empty piece is sent only when the app sent one, or at the end.
        if body or not more or not chunk:
            await self._send({**message, "body": body})

    async def _whole(self, start, message, data):
        self._start, self._pieces = None, []
        body = storage_client.relink_saved_urls(data)
        if body != data:
            # By difference: a body that was cut short still reads as such.
            length = self._declared + len(body) - len(data)
            start = _with_length(start, length)
        await self._send(start)
        await self._send({**message, "body": body})


class SavedLinksApp:
    """ASGI middleware: ``relink_saved_urls`` on text responses and frames.

    A body sent in pieces stays a stream: only the end of a piece that may be
    the start of a URL waits for the next one. Socket frames are rewritten one
    by one, so a URL split between two frames is not found.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or not rewrites_old_links(
            storage_client.STORAGE_BACKEND
        ):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http":
            await self.app(scope, receive, _HttpSend(send))
            return

        async def send_frame(message):
            if message["type"] == "websocket.send" and message.get("text"):
                text = storage_client.relink_saved_urls(message["text"])
                message = {**message, "text": text}
            await send(message)

        await self.app(scope, receive, send_frame)
