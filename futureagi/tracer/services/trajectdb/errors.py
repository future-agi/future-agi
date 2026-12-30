"""Typed errors of the TrajectDB client.

``str(error)`` never carries server text: a server message can quote the
statement and the values bound into it, and these errors reach logs and API
responses. The server's own words are in ``error.detail`` for code that
sanitizes them itself (the SQL workbench does).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

from tracer.services.read_deadlines.read_deadline import ReadDeadlineExceeded

_MAX_DETAIL_CHARS = 2_000
_CODE_IN_TEXT = re.compile(r"\ACode: (\d+)\.")


class TrajectDbError(Exception):
    """A TrajectDB request failed.

    ``status`` is the HTTP status, ``code`` the ClickHouse exception code the
    server sent (``None`` on the REST routes) and ``error_class`` its
    ``X-TrajectDB-Error-Class``.
    """

    summary = "TrajectDB request failed"

    def __init__(
        self,
        detail: str = "",
        *,
        status: int | None = None,
        code: int | None = None,
        error_class: str | None = None,
        retry_after_seconds: float | None = None,
        query_id: str | None = None,
    ) -> None:
        self.detail = detail[:_MAX_DETAIL_CHARS]
        self.status = status
        self.code = code
        self.error_class = error_class
        self.retry_after_seconds = retry_after_seconds
        self.query_id = query_id
        facts = [
            f"{name}={value}"
            for name, value in (
                ("status", status),
                ("code", code),
                ("class", error_class),
                ("query_id", query_id),
            )
            if value is not None
        ]
        super().__init__(
            f"{self.summary} ({', '.join(facts)})" if facts else self.summary
        )


class TrajectDbQueryError(TrajectDbError):
    """The statement or payload is wrong; sending it again cannot succeed."""

    summary = "TrajectDB refused the statement"


class TrajectDbPermissionError(TrajectDbError):
    """The credential is missing or invalid, or its role may not do this."""

    summary = "TrajectDB denied access"


class TrajectDbTimeoutError(TrajectDbError, ReadDeadlineExceeded):
    """The wall deadline or the server's own query limit ran out.

    Also a ``ReadDeadlineExceeded``, so the request walls that already answer
    503 for one handle it without knowing TrajectDB.
    """

    summary = "TrajectDB query timed out"


class TrajectDbCancelledError(TrajectDbError):
    """The query was cancelled on the server."""

    summary = "TrajectDB query was cancelled"


class TrajectDbRateLimitError(TrajectDbError):
    """The statement needs more than the server allows: memory, a fixed limit
    or a request rate. A narrower statement can succeed."""

    summary = "TrajectDB limit exceeded"


class TrajectDbConnectionError(TrajectDbError):
    """No usable HTTP exchange: refused, reset, DNS or TLS failure.

    ``transient`` is false for DNS and TLS failures, which repeat. A failed
    write with ``request_sent`` may still have been applied.
    """

    summary = "TrajectDB connection failed"

    def __init__(
        self,
        detail: str = "",
        *,
        transient: bool = False,
        request_sent: bool = True,
        status: int | None = None,
        code: int | None = None,
        error_class: str | None = None,
        retry_after_seconds: float | None = None,
        query_id: str | None = None,
    ) -> None:
        self.transient = transient
        self.request_sent = request_sent
        super().__init__(
            detail,
            status=status,
            code=code,
            error_class=error_class,
            retry_after_seconds=retry_after_seconds,
            query_id=query_id,
        )


class TrajectDbUnavailableError(TrajectDbError):
    """The server answered that it cannot serve now: busy, draining or faulty."""

    summary = "TrajectDB is unavailable"


class TrajectDbCircuitOpenError(TrajectDbUnavailableError):
    """Not sent: recent requests failed, so this process waits before trying."""

    summary = "TrajectDB circuit is open"


_CLASS_ERRORS: dict[str, type[TrajectDbError]] = {
    "timeout": TrajectDbTimeoutError,
    "cancelled": TrajectDbCancelledError,
    "resource_exhausted": TrajectDbRateLimitError,
    "limit_reached": TrajectDbRateLimitError,
    "permission_denied": TrajectDbPermissionError,
    "geo_residency_violation": TrajectDbPermissionError,
    "deterministic_client": TrajectDbQueryError,
    "not_found": TrajectDbQueryError,
    "payload_too_large": TrajectDbQueryError,
    "conflict": TrajectDbQueryError,
    "io": TrajectDbUnavailableError,
    "storage": TrajectDbUnavailableError,
    "storage_full": TrajectDbUnavailableError,
    "corruption": TrajectDbUnavailableError,
    "lock_poisoned": TrajectDbUnavailableError,
    "node_local": TrajectDbUnavailableError,
    "upstream_http": TrajectDbUnavailableError,
    "stale_route": TrajectDbUnavailableError,
}
# ClickHouse exception codes, used when the reply has no error class.
SERVER_BUSY_CODE = 202
_CODE_ERRORS: dict[int, type[TrajectDbError]] = {
    159: TrajectDbTimeoutError,
    SERVER_BUSY_CODE: TrajectDbUnavailableError,
    241: TrajectDbRateLimitError,
    394: TrajectDbCancelledError,
    164: TrajectDbPermissionError,
    497: TrajectDbPermissionError,
    516: TrajectDbPermissionError,
}
_STATUS_ERRORS: dict[int, type[TrajectDbError]] = {
    401: TrajectDbPermissionError,
    403: TrajectDbPermissionError,
    408: TrajectDbConnectionError,
    429: TrajectDbRateLimitError,
    499: TrajectDbCancelledError,
    504: TrajectDbTimeoutError,
}

# The same request can succeed shortly after one of these.
_TRANSIENT_STATUSES = frozenset({409, 429, 502, 503})
_TRANSIENT_CLASSES = frozenset({"storage", "upstream_http", "stale_route"})


def _parse_int(value: str | None) -> int | None:
    return int(value) if value and value.strip().isdigit() else None


def error_from_response(
    status: int,
    headers: Mapping[str, str],
    body: bytes,
    *,
    query_id: str | None = None,
) -> TrajectDbError:
    """The typed error of a non-2xx reply.

    ``headers`` must be case-insensitive. ``/`` answers with text and
    ``/api/v1/*`` with ``{"error": "..."}``; memory, unknown table and busy
    replies differ in status between the two, so the error class decides
    first, then the exception code, then the status.
    """
    text = body.decode("utf-8", "replace").strip()
    if text.startswith("{"):
        try:
            text = str(json.loads(text).get("error", text))
        except ValueError:
            pass
    error_class = (headers.get("X-TrajectDB-Error-Class") or "").strip().lower() or None
    code = _parse_int(headers.get("X-ClickHouse-Exception-Code"))
    if code is None and (match := _CODE_IN_TEXT.match(text)):
        code = int(match.group(1))
    kind = (
        _CLASS_ERRORS.get(error_class or "")
        or _CODE_ERRORS.get(code or 0)
        or _STATUS_ERRORS.get(status)
        or (TrajectDbQueryError if 400 <= status < 500 else TrajectDbUnavailableError)
    )
    return kind(
        text,
        status=status,
        code=code,
        error_class=error_class,
        retry_after_seconds=_parse_int(headers.get("Retry-After")),
        query_id=query_id,
    )


def is_transient_error(error: BaseException) -> bool:
    """Whether sending the same request again shortly can succeed.

    A busy server, a node restarting or an idempotency key still in flight:
    never a timeout, a memory limit, a refused statement or a TLS or DNS
    failure.
    """
    if isinstance(error, TrajectDbCircuitOpenError):
        return False
    if isinstance(error, TrajectDbConnectionError):
        return error.transient
    if not isinstance(error, TrajectDbError) or error.status is None:
        return False
    if error.status not in _TRANSIENT_STATUSES:
        return False
    if error.error_class is not None:
        return error.error_class in _TRANSIENT_CLASSES
    # 409 and 429 without a class are only worth repeating when the server
    # says when; 502 and 503 are the busy, draining and failover replies.
    return error.status in (502, 503) or error.retry_after_seconds is not None


def is_read_budget_error(error: BaseException) -> bool:
    """Whether a read ran out of time or of the server's limits.

    A selector may answer this by reading less. Refused statements never
    qualify: they must surface, not look like an empty result.
    """
    return isinstance(error, (ReadDeadlineExceeded, TrajectDbRateLimitError)) or (
        isinstance(error, TrajectDbError) and error.code == SERVER_BUSY_CODE
    )


def is_read_unavailable_error(error: BaseException) -> bool:
    """Whether an API read should answer with a retryable, sanitized 503."""
    return is_read_budget_error(error) or isinstance(
        error,
        (
            TrajectDbCancelledError,
            TrajectDbConnectionError,
            TrajectDbUnavailableError,
        ),
    )


__all__ = [
    "SERVER_BUSY_CODE",
    "TrajectDbCancelledError",
    "TrajectDbCircuitOpenError",
    "TrajectDbConnectionError",
    "TrajectDbError",
    "TrajectDbPermissionError",
    "TrajectDbQueryError",
    "TrajectDbRateLimitError",
    "TrajectDbTimeoutError",
    "TrajectDbUnavailableError",
    "error_from_response",
    "is_read_budget_error",
    "is_read_unavailable_error",
    "is_transient_error",
]
