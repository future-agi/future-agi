"""What an error-feed endpoint answers when its read failed."""

from __future__ import annotations

from typing import Any

from rest_framework import status

from tracer.services.trajectdb.errors import is_read_unavailable_error

UNAVAILABLE_MESSAGE = "Issue data is temporarily unavailable. Please retry."


def store_unavailable(exc: BaseException) -> bool:
    """Whether ``exc``, or what it was raised from, is TrajectDB being down,
    busy or out of time."""
    seen: BaseException | None = exc
    while seen is not None:
        if is_read_unavailable_error(seen):
            return True
        seen = seen.__cause__
    return False


def failed_response(
    gm: Any, logger: Any, exc: Exception, event: str, message: str, **context: Any
):
    """A 503 the page can retry while TrajectDB is unavailable: the request was
    right. Any other failure keeps the 400 it always had. Call it from the
    ``except`` block, whose traceback the view's ``logger`` records."""
    if store_unavailable(exc):
        logger.warning(f"{event}_unavailable", error_type=type(exc).__name__, **context)
        return gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            UNAVAILABLE_MESSAGE,
            code="service_unavailable",
        )
    logger.exception(event, **context)
    return gm.bad_request(message)
