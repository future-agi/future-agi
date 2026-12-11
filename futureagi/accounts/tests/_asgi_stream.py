"""Send a streamed response through Django's ASGI handler, as production does."""

from asgiref.sync import async_to_sync, sync_to_async
from django.core.handlers.asgi import ASGIHandler


def asgi_bodies(response, after_first_body):
    """The non-empty body messages the ASGI handler sends for ``response``.

    ``after_first_body`` runs once the first of them has been sent. It runs on
    the test's own thread, where its database transaction is, as do the
    response's own reads.
    """
    bodies = []
    after_first = sync_to_async(after_first_body)

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            bodies.append(message["body"])
            if len(bodies) == 1:
                await after_first()

    async_to_sync(ASGIHandler().send_response)(response, send)
    return bodies
