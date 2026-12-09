"""Limit multipart requests before Django writes them to its body spool."""

import json

from django.core.handlers.asgi import get_script_prefix

from tfc.utils.api_errors import build_error_envelope


def http_path(scope):
    """The path Django routes for ``scope``: its script prefix removed from
    ``path`` exactly as Django's ASGI request removes it, so a guard and the
    URL resolver always see the same route."""
    if scope["type"] != "http":
        return ""
    path = scope.get("path", "")
    prefix = get_script_prefix(scope)
    return path.removeprefix(prefix) if prefix else path


async def _send_too_large(send, message):
    body = json.dumps(
        build_error_envelope(message, status_code=413, code="payload_too_large")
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


async def serve_bounded_upload(app, scope, receive, send, *, limit, message):
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-length":
            try:
                length = int(value)
            except ValueError:
                continue  # Count the actual body even without a usable length.
            if length > limit:
                await _send_too_large(send, message)
                return
    received = 0
    rejected = False
    complete = False

    async def bounded_receive():
        nonlocal received, rejected, complete
        if rejected:
            return {"type": "http.disconnect"}
        event = await receive()
        if event["type"] == "http.request" and not complete:
            received += len(event.get("body", b""))
            if received > limit:
                rejected = True
                # Django closes the partial spool on disconnect without dispatch.
                return {"type": "http.disconnect"}
            complete = not event.get("more_body", False)
        return event

    await app(scope, bounded_receive, send)
    if rejected:
        await _send_too_large(send, message)
