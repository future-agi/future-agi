"""One request ID for Django request logs, traces, and API analytics."""

import re
from collections.abc import Callable
from uuid import uuid4

from django.http import HttpRequest, HttpResponse
from structlog.contextvars import bound_contextvars

_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,128}")


def ensure_request_id(request: HttpRequest) -> str:
    value = request.META.get("HTTP_X_REQUEST_ID")
    if isinstance(value, str) and _REQUEST_ID.fullmatch(value):
        return value

    value = uuid4().hex
    # django-structlog and other inner middleware read the header themselves.
    request.META["HTTP_X_REQUEST_ID"] = value
    request.__dict__.pop("headers", None)  # HttpRequest.headers is a cached_property.
    return value


def request_id_middleware(
    get_response: Callable[[HttpRequest], HttpResponse],
) -> Callable[[HttpRequest], HttpResponse]:
    def middleware(request: HttpRequest) -> HttpResponse:
        request_id = ensure_request_id(request)
        with bound_contextvars(request_id=request_id):
            response = get_response(request)
        response["X-Request-ID"] = request_id
        return response

    return middleware
