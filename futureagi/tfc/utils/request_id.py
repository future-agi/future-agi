"""One request ID for Django request logs, traces, and API analytics."""

import re
from uuid import uuid4

from django.http import HttpRequest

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
