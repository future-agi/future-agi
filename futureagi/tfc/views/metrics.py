"""``GET /metrics``: the backend's Prometheus scrape endpoint.

A plain Django view, not an API view: a scraper's Bearer token is no user's
credential, and the route is not part of the public API schema.

Closed unless ``METRICS_AUTH_TOKEN`` is set, the same rule as fi-collector's
/metrics: an unset token and a wrong one both answer 401.
"""

from __future__ import annotations

import hmac
import threading
import time

import structlog
from django.conf import settings
from django.db import Error as DatabaseDriverError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from tfc.utils.api_errors import build_error_envelope
from tracer.services.eval_tasks import queue_metrics
from tracer.services.eval_tasks.queue_metrics import Gauge

logger = structlog.get_logger(__name__)

# The Prometheus text exposition format, version 0.0.4.
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# Scrapes that reach the same process inside this many seconds share one read.
_SHARED_SECONDS = 10.0
_lock = threading.Lock()
# "read_at": monotonic time of the last read; "body": what it rendered.
_shared: dict = {}


def _is_authorized(request: HttpRequest) -> bool:
    expected = (settings.METRICS_AUTH_TOKEN or "").strip()
    if not expected:
        return False
    scheme, _, provided = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return False
    # As bytes: compare_digest raises on a str with non-ASCII characters.
    return hmac.compare_digest(
        provided.strip().encode("utf-8"), expected.encode("utf-8")
    )


def _render(gauges: list[Gauge], label: str = "status") -> str:
    """``gauges`` as exposition text. Names, help texts and label values are
    constants of this codebase, so none of them needs escaping."""
    lines = []
    for gauge in gauges:
        lines.append(f"# HELP {gauge.name} {gauge.help}")
        lines.append(f"# TYPE {gauge.name} gauge")
        for value_label, value in gauge.samples.items():
            labels = "" if value_label is None else f'{{{label}="{value_label}"}}'
            lines.append(f"{gauge.name}{labels} {value}")
    return "".join(f"{line}\n" for line in lines)


def _read() -> str:
    """Every read's gauges, and which reads worked. A read that fails or runs
    out of time is left out and reported as 0: a missing number is not zero."""
    gauges: list[Gauge] = []
    worked: dict[str | None, float] = {}
    for name, read in queue_metrics.READS:
        try:
            with queue_metrics.bounded_read():
                gauges += read()
            worked[name] = 1
        except DatabaseDriverError as exc:
            # Error text can carry hosts and SQL, so only the type is kept.
            logger.warning(
                "backend_metrics_read_failed", read=name, error_type=type(exc).__name__
            )
            worked[name] = 0
    up = Gauge(
        "futureagi_metrics_read_success",
        "1 when the read behind a group of metrics worked, 0 when it failed or "
        "ran out of time and its metrics are missing.",
        worked,
    )
    return _render([up], label="read") + _render(gauges)


def _shared_body() -> str:
    with _lock:
        read_at = _shared.get("read_at")
        if read_at is None or time.monotonic() - read_at >= _SHARED_SECONDS:
            _shared["body"] = _read()
            _shared["read_at"] = time.monotonic()
        body: str = _shared["body"]
        return body


# Exempt, so an unsafe method gets the 405 and not the CSRF check's 403. The
# view changes nothing and reads no cookie, only the Bearer token.
@csrf_exempt
@require_GET
def backend_metrics(request: HttpRequest) -> HttpResponse:
    if not _is_authorized(request):
        response: HttpResponse = JsonResponse(
            build_error_envelope("Unauthorized", status_code=401), status=401
        )
        response["WWW-Authenticate"] = "Bearer"
    else:
        response = HttpResponse(_shared_body(), content_type=CONTENT_TYPE)
    response["Cache-Control"] = "no-store"
    return response
