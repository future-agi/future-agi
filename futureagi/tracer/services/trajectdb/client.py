"""Pooled HTTP client for TrajectDB.

One listener, two query routes:

``POST /``
    SQL. Bound parameters, column types even for an empty result, positional
    rows. ``query``, ``command`` and ``insert_rows`` use it.
``POST /api/v1/query``
    ATQL commands such as ``SHOW TREE``, which also return ``text`` and
    ``detail``. No parameters and no column types. ``atql`` uses it.

What TrajectDB 1.14.2 does without raising, so callers must know it:

* A SELECT of an unknown column returns NULLs or no rows, not an error.
* An insert drops unknown fields and stores text in a number column.
  ``insert_rows`` checks the field names itself.
* ``now()`` and ``toDateTime*()`` return integer nanoseconds. A stored
  ``DateTime64`` comes back as the text it was written with.
* The ``query_id`` it is given is echoed but is not the one ``KILL QUERY``
  knows. ``kill_query`` finds the query by a comment at its start.
* ``spans`` and the other built-in tables exist only in database ``default``.

No Django import here except inside ``get_trajectdb_client``.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

import structlog
import urllib3
from urllib3 import exceptions as urllib3_errors

from tfc.utils.redaction import http_client_span_url_scope
from tfc.utils.trajectdb_auth import (
    Credential,
    authorization_header,
    credential_from,
)
from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.errors import (
    TrajectDbCircuitOpenError,
    TrajectDbConnectionError,
    TrajectDbError,
    TrajectDbPermissionError,
    TrajectDbQueryError,
    TrajectDbTimeoutError,
    TrajectDbUnavailableError,
    error_from_response,
    is_transient_error,
)
from tracer.services.trajectdb.params import (
    bind_parameters,
    datetime_text,
    identifier,
)

logger = structlog.get_logger(__name__)

Dialect = Literal["clickhouse", "standard"]
Role = Literal["app", "reader", "sql_workbench", "admin"]

DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_POOL_SIZE = 16
# Every Multi-Raft write command is capped at 8 MiB after base64, so a chunk
# stays far below it and one oversized row may still go alone.
DEFAULT_MAX_BATCH_BYTES = 3_670_016
MAX_ROW_BYTES = 6_000_000
MAX_SPANS_PER_BATCH = 10_000

_MAX_ATTEMPTS = 3
_BACKOFF_SECONDS = 0.1
_MAX_BACKOFF_SECONDS = 5.0
_PROBE_TIMEOUT_SECONDS = 3.0
_KILL_TIMEOUT_SECONDS = 3.0
_MAX_CONCURRENT_KILLS = 4
_KILL_REFUSED_SECONDS = 300.0
_READ_CHUNK_BYTES = 65_536
# The server refuses a request line over 8,192 bytes with 414.
_MAX_TARGET_BYTES = 7_500
_QUERY_ID = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
_SERVER_QUERY_ID = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")
_INSERTED = re.compile(rb"\AOK (\d+)")
_INTEGER_TYPE = re.compile(r"\AU?Int(?:8|16|32|64|128|256)\Z")
_INTEGER = re.compile(r"\A-?[0-9]+\Z")
# Fields a span insert takes that ``DESCRIBE TABLE spans`` does not list: the
# server puts their values into ``attributes``.
_SPAN_ATTRIBUTE_FIELDS = frozenset({"attrs_string", "attrs_number", "attrs_bool"})
_BREAKER_FAILURES = 5
_BREAKER_COOLDOWN_SECONDS = 10.0


@dataclass(frozen=True)
class TrajectDbQueryResult:
    """One statement's result. ``rows`` are positional.

    ``column_types`` is empty on the ATQL route, which reports none.
    ``rows_read`` is what the server reports; 1.14.2 reports result rows, not
    scanned rows, so it says nothing about cost. ``bytes_read`` is ``None``
    when the server reports 0, which 1.14.2 always does.
    """

    columns: tuple[str, ...]
    column_types: tuple[str, ...]
    rows: list[tuple[Any, ...]]
    row_count: int
    elapsed_ms: float
    rows_read: int | None
    bytes_read: int | None
    query_id: str
    text: str | None = None
    detail: Any = None

    def as_dicts(self) -> list[dict[str, Any]]:
        """Rows keyed by column. Of columns with one name, the last one wins."""
        return [dict(zip(self.columns, row, strict=True)) for row in self.rows]

    def scalar(self, default: Any = None) -> Any:
        """The first cell, or ``default`` without a row or with a NULL cell."""
        if not self.rows or not self.rows[0] or self.rows[0][0] is None:
            return default
        return self.rows[0][0]


@dataclass(frozen=True)
class _Reply:
    status: int
    headers: Mapping[str, str]
    body: bytes


class _CircuitBreaker:
    """Stops sending for a while after consecutive availability failures.

    A slow, refused or over-limit statement is not a failure: the server
    answered. After the cooldown one request at a time tries again.
    """

    def __init__(self, failures: int, cooldown_seconds: float) -> None:
        self._limit = failures
        self._cooldown = cooldown_seconds
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._probing = False

    def before_request(self) -> None:
        with self._lock:
            if self._opened_at is None:
                return
            waited = time.monotonic() - self._opened_at
            if waited >= self._cooldown and not self._probing:
                self._probing = True
                return
            retry_after = max(0.0, self._cooldown - waited)
        raise TrajectDbCircuitOpenError(retry_after_seconds=retry_after)

    def after_request(self, error: BaseException | None) -> None:
        answered = error is None or (
            isinstance(error, TrajectDbError) and error.status is not None
        )
        failed = isinstance(error, TrajectDbConnectionError) or (
            # With Retry-After the server is alive and only busy.
            isinstance(error, TrajectDbUnavailableError)
            and error.retry_after_seconds is None
        )
        with self._lock:
            probing, self._probing = self._probing, False
            if failed:
                self._failures += 1
                if probing or self._failures >= self._limit:
                    self._opened_at = time.monotonic()
            elif answered:
                self._failures = 0
                self._opened_at = None
            elif probing:
                # The trial request timed out: no proof the server is back.
                self._opened_at = time.monotonic()


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return datetime_text(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (UUID, Decimal)):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return list(value)
    raise TypeError(f"cannot store a {type(value).__name__} in TrajectDB")


def _json_bytes(value: Any) -> bytes:
    # "replace" because model output can hold a lone surrogate, which has no
    # UTF-8 form. NaN and Infinity have no JSON form and raise ValueError.
    return json.dumps(
        value,
        default=_json_default,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8", "replace")


def _decode_integer(value: Any) -> Any:
    # The server also stores text in an integer column; leave that as it is.
    if isinstance(value, str) and _INTEGER.match(value):
        return int(value)
    return value


def _integer_decoder(ch_type: str) -> Callable[[Any], Any] | None:
    """Undo the server's quoting of integers above int64, by column type."""
    for wrapper in ("Nullable(", "LowCardinality("):
        if ch_type.startswith(wrapper):
            return _integer_decoder(ch_type[len(wrapper) : -1])
    if _INTEGER_TYPE.match(ch_type):
        return _decode_integer
    if ch_type.startswith("Array(") and (item := _integer_decoder(ch_type[6:-1])):
        return lambda value: (
            [item(entry) for entry in value] if isinstance(value, list) else value
        )
    return None


def _decode_rows(
    data: Sequence[Sequence[Any]], types: Sequence[str]
) -> list[tuple[Any, ...]]:
    decoders = [_integer_decoder(ch_type) for ch_type in types]
    if not any(decoders):
        return [tuple(row) for row in data]
    return [
        tuple(
            decode(value) if decode else value
            for decode, value in zip(decoders, row, strict=True)
        )
        for row in data
    ]


def _query_tag(query_id: str) -> str:
    return f"/* fagi_qid:{query_id} */"


def _new_query_id(query_id: str | None) -> str:
    if query_id is None:
        return uuid4().hex
    if not _QUERY_ID.match(query_id):
        raise ValueError("query_id must be 1-64 letters, digits, '_' or '-'")
    return query_id


def _chunk_key(base: str, index: int, statement: str, body: bytes) -> str:
    """Idempotency key of one chunk, bound to its content.

    The server answers a repeated key with the first response whatever the
    body says, so one key for two chunks would drop the second.
    """
    digest = hashlib.sha256(statement.encode() + b"\n" + body).hexdigest()[:32]
    return f"{base}:{index}:{digest}"


def _key_base(idempotency_key: str | None) -> str:
    base = idempotency_key if idempotency_key is not None else uuid4().hex
    if not 1 <= len(base) <= 200 or not base.isascii() or not base.isprintable():
        raise ValueError("idempotency_key must be 1-200 printable ASCII characters")
    return base


class TrajectDbClient:
    """Thread-safe, fork-safe client of one TrajectDB endpoint and role.

    ``read_only`` clients refuse writes before sending them. Every read also
    asks the server to refuse writes, because a role from the server's key
    file can write whatever its name says.

    ``admin_credential`` is only used to cancel a query that outlived its
    deadline. Without one such a query runs to its end: TrajectDB 1.14.2 does
    not stop when the caller leaves, and it ignores ``max_execution_time``.
    """

    def __init__(
        self,
        url: str,
        *,
        credential: Credential | None = None,
        admin_credential: Credential | None = None,
        database: str = "default",
        read_only: bool = False,
        require_auth_token: bool = False,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        pool_size: int = DEFAULT_POOL_SIZE,
        max_batch_bytes: int = DEFAULT_MAX_BATCH_BYTES,
        ca_cert: str | None = None,
    ) -> None:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("TRAJECTDB_URL must be an http:// or https:// URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("TRAJECTDB_URL must not carry credentials or a query")
        if timeout_seconds <= 0 or connect_timeout_seconds <= 0 or pool_size <= 0:
            raise ValueError("TrajectDB timeouts and pool size must be positive")
        if not 0 < max_batch_bytes <= MAX_ROW_BYTES:
            raise ValueError(f"max_batch_bytes must be between 1 and {MAX_ROW_BYTES}")
        self._base_url = url.rstrip("/")
        self._credential = credential
        self._admin_credential = admin_credential
        self._require_auth_token = require_auth_token
        self._connect_timeout = connect_timeout_seconds
        self._pool_size = pool_size
        self._ca_cert = ca_cert or None
        self.database = identifier(database)
        self.read_only = read_only
        self.timeout_seconds = float(timeout_seconds)
        self.max_batch_bytes = int(max_batch_bytes)
        self._reset()

    # -- connections --------------------------------------------------------

    def _reset(self) -> None:
        self._pid = os.getpid()
        self._breaker = _CircuitBreaker(_BREAKER_FAILURES, _BREAKER_COOLDOWN_SECONDS)
        self._kill_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_KILLS)
        self._kill_refused_until = 0.0
        self._table_columns: dict[tuple[str, str], frozenset[str]] = {}
        options: dict[str, Any] = {"ca_certs": self._ca_cert} if self._ca_cert else {}
        self._pool = urllib3.PoolManager(
            num_pools=2, maxsize=self._pool_size, block=False, **options
        )

    def _ensure_process(self) -> None:
        # A forked child must not share the parent's sockets or locks. The old
        # pool is dropped, not closed: closing would end the parent's TLS.
        if self._pid != os.getpid():
            self._reset()

    def close(self) -> None:
        """Close idle connections. The client stays usable."""
        self._ensure_process()
        self._pool.clear()

    # -- requests -----------------------------------------------------------

    def _budget_seconds(
        self, deadline: ReadDeadline | None, timeout_seconds: float | None
    ) -> float:
        budget = self.timeout_seconds if timeout_seconds is None else timeout_seconds
        if budget <= 0:
            raise ValueError("timeout_seconds must be positive")
        if deadline is not None:
            budget = min(budget, deadline.remaining_ms() / 1000)
        return budget

    def _auth_headers(
        self, auth_token: str | None, credential: Credential | None
    ) -> dict[str, str]:
        if auth_token is not None:
            return authorization_header(auth_token)
        if self._require_auth_token and credential is self._credential:
            raise TrajectDbPermissionError("this client needs a per-request token")
        return authorization_header(credential()) if credential else {}

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        auth_token: str | None = None,
        credential: Credential | None = None,
        budget_seconds: float,
        repeatable: bool,
        probe: bool = False,
        query_id: str | None = None,
        max_response_bytes: int | None = None,
    ) -> _Reply:
        """Send within ``budget_seconds`` and raise a typed error on failure.

        ``repeatable`` is for reads and writes with an idempotency key. Any
        other write is only sent again when it never reached the server.
        """
        self._ensure_process()
        expires = time.monotonic() + budget_seconds
        target = f"{path}?{urlencode(query)}" if query else path
        sent_headers = {
            "User-Agent": "futureagi-backend",
            "Accept-Encoding": "gzip",
            **(headers or {}),
            **self._auth_headers(auth_token, credential or self._credential),
        }

        def attempts() -> _Reply:
            return self._send_with_retries(
                lambda: self._send(
                    method,
                    target,
                    body,
                    sent_headers,
                    expires=expires,
                    query_id=query_id,
                    max_response_bytes=max_response_bytes,
                ),
                expires=expires,
                repeatable=repeatable,
                limit=1 if probe else _MAX_ATTEMPTS,
            )

        if probe:
            return attempts()
        self._breaker.before_request()
        outcome: BaseException | None = None
        try:
            return attempts()
        except BaseException as error:
            outcome = error
            raise
        finally:
            self._breaker.after_request(outcome)

    @staticmethod
    def _send_with_retries(
        send: Callable[[], _Reply], *, expires: float, repeatable: bool, limit: int
    ) -> _Reply:
        attempt = 0
        while True:
            attempt += 1
            try:
                return send()
            except TrajectDbError as error:
                never_sent = (
                    isinstance(error, TrajectDbConnectionError)
                    and not error.request_sent
                )
                if (
                    attempt >= limit
                    or not is_transient_error(error)
                    or not (repeatable or never_sent)
                ):
                    raise
                delay = min(
                    max(
                        error.retry_after_seconds or 0.0,
                        _BACKOFF_SECONDS * 2 ** (attempt - 1),
                    ),
                    _MAX_BACKOFF_SECONDS,
                ) * random.uniform(1.0, 1.25)  # noqa: S311 - jitter
                if time.monotonic() + delay >= expires:
                    raise
            time.sleep(delay)

    def _send(
        self,
        method: str,
        target: str,
        body: bytes | None,
        headers: Mapping[str, str],
        *,
        expires: float,
        query_id: str | None,
        max_response_bytes: int | None,
    ) -> _Reply:
        def remaining() -> float:
            left = expires - time.monotonic()
            if left <= 0:
                raise TrajectDbTimeoutError("deadline exceeded", query_id=query_id)
            return left

        left = remaining()
        response = None
        complete = False
        try:
            # The URL carries bound values, so spans get its shape only.
            with http_client_span_url_scope(redact_path=True):
                response = self._pool.urlopen(
                    method,
                    self._base_url + target,
                    body=body,
                    headers=dict(headers),
                    timeout=urllib3.Timeout(
                        connect=min(left, self._connect_timeout), read=left
                    ),
                    retries=False,
                    redirect=False,
                    preload_content=False,
                )
            chunks: list[bytes] = []
            size = 0
            while True:
                left = remaining()
                # urllib3 times each socket read, not the whole reply.
                sock = getattr(response.connection, "sock", None)
                if sock is not None:
                    sock.settimeout(left)
                chunk = response.read1(_READ_CHUNK_BYTES, decode_content=True)
                if not chunk:
                    break
                size += len(chunk)
                if max_response_bytes is not None and size > max_response_bytes:
                    raise TrajectDbQueryError(
                        f"reply is larger than {max_response_bytes} bytes",
                        error_class="payload_too_large",
                        query_id=query_id,
                    )
                chunks.append(chunk)
            complete = True
        except (urllib3_errors.HTTPError, OSError) as exc:
            if isinstance(exc, TrajectDbError):
                raise
            raise self._transport_error(exc, expires, query_id) from exc
        finally:
            if response is not None and not complete:
                response.close()
        if not 200 <= response.status < 300:
            raise error_from_response(
                response.status, response.headers, b"".join(chunks), query_id=query_id
            )
        return _Reply(response.status, response.headers, b"".join(chunks))

    @staticmethod
    def _transport_error(
        exc: Exception, expires: float, query_id: str | None
    ) -> TrajectDbError:
        """Type only: urllib3's text holds the host and the URL."""
        name = type(exc).__name__
        if isinstance(
            exc, (urllib3_errors.NameResolutionError, urllib3_errors.SSLError)
        ):
            return TrajectDbConnectionError(name, request_sent=False, query_id=query_id)
        connecting = isinstance(
            exc, (urllib3_errors.ConnectTimeoutError, urllib3_errors.NewConnectionError)
        )
        if isinstance(exc, (urllib3_errors.TimeoutError, TimeoutError)) and (
            not connecting or time.monotonic() >= expires
        ):
            return TrajectDbTimeoutError(name, query_id=query_id)
        return TrajectDbConnectionError(
            name,
            transient=connecting
            or isinstance(exc, (urllib3_errors.ProtocolError, OSError)),
            request_sent=not connecting,
            query_id=query_id,
        )

    # -- SQL ----------------------------------------------------------------

    def query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
        query_id: str | None = None,
        dialect: Dialect = "clickhouse",
        auth_token: str | None = None,
        database: str | None = None,
        cancellable: bool = True,
        max_response_bytes: int | None = None,
    ) -> TrajectDbQueryResult:
        """Run one read-only SQL statement.

        ``params`` bind ``{name:Type}`` or ``%(name)s`` placeholders. The call
        ends at the earlier of ``deadline`` and ``timeout_seconds`` with a
        ``TrajectDbTimeoutError``, and the query is then cancelled on the
        server in the background. ``cancellable=False`` gives that up: the
        statement is sent without its unique comment, so the server can answer
        a repeat of it from its result cache.

        ``auth_token`` replaces the client's credential for this request.
        """
        return self._run_sql(
            sql,
            params,
            read=True,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
            query_id=query_id,
            dialect=dialect,
            auth_token=auth_token,
            database=database,
            cancellable=cancellable,
            max_response_bytes=max_response_bytes,
        )

    def command(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
        idempotency_key: str | None = None,
        database: str | None = None,
    ) -> TrajectDbQueryResult:
        """Run one DDL, DELETE, PURGE or maintenance statement.

        Without ``idempotency_key`` it is not sent again after a failure that
        may have reached the server.
        """
        return self._run_sql(
            sql,
            params,
            read=False,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
            idempotency_key=idempotency_key,
            database=database,
            cancellable=False,
        )

    def _run_sql(
        self,
        sql: str,
        params: Mapping[str, Any] | None,
        *,
        read: bool,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
        query_id: str | None = None,
        dialect: Dialect = "clickhouse",
        auth_token: str | None = None,
        database: str | None = None,
        cancellable: bool = False,
        idempotency_key: str | None = None,
        max_response_bytes: int | None = None,
        credential: Credential | None = None,
        probe: bool = False,
    ) -> TrajectDbQueryResult:
        if not read:
            self._refuse_if_read_only()
        budget = self._budget_seconds(deadline, timeout_seconds)
        query_id = _new_query_id(query_id)
        url = {
            "default_format": "JSONCompact",
            "output_format_json_quote_64bit_integers": "0",
            "query_id": query_id,
        }
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "X-TrajectDB-Sql-Dialect": dialect,
        }
        if read:
            url["readonly"] = "2"
            headers["X-TrajectDB-Read-Only"] = "1"
        if (name := identifier(database or self.database)) != "default":
            url["database"] = name
        if idempotency_key is not None:
            headers["Idempotency-Key"] = _chunk_key(
                _key_base(idempotency_key), 0, sql, _json_bytes(params or {})
            )
        statement, url_params, inlined = bind_parameters(
            sql, params, url_budget=_MAX_TARGET_BYTES - len(urlencode(url))
        )
        if inlined and dialect != "clickhouse":
            raise ValueError("these parameters need the clickhouse dialect")
        url.update({f"param_{key}": text for key, text in url_params.items()})
        tagged = cancellable and self._can_kill()
        if tagged:
            statement = f"{_query_tag(query_id)} {statement}"
        try:
            reply = self._request(
                "POST",
                "/",
                query=url,
                body=statement.encode("utf-8", "replace"),
                headers=headers,
                auth_token=auth_token,
                credential=credential,
                budget_seconds=budget,
                repeatable=read or idempotency_key is not None,
                probe=probe,
                query_id=query_id,
                max_response_bytes=max_response_bytes,
            )
        except TrajectDbTimeoutError as error:
            if tagged and error.status is None:
                self._kill_in_background(query_id)
            raise
        return self._compact_result(reply, query_id)

    @staticmethod
    def _compact_result(reply: _Reply, query_id: str) -> TrajectDbQueryResult:
        try:
            payload = json.loads(reply.body)
            meta = payload["meta"]
            types = tuple(str(column["type"]) for column in meta)
            rows = _decode_rows(payload["data"], types)
            statistics = payload.get("statistics") or {}
            return TrajectDbQueryResult(
                columns=tuple(str(column["name"]) for column in meta),
                column_types=types,
                rows=rows,
                row_count=len(rows),
                elapsed_ms=float(statistics.get("elapsed") or 0.0) * 1000,
                rows_read=statistics.get("rows_read"),
                bytes_read=statistics.get("bytes_read") or None,
                query_id=query_id,
            )
        except (ValueError, KeyError, TypeError) as exc:
            # A statement that ends in its own FORMAT clause gets here too.
            raise TrajectDbError(
                "the reply is not JSONCompact", status=reply.status, query_id=query_id
            ) from exc

    def atql(
        self,
        statement: str,
        *,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
        query_id: str | None = None,
        dialect: Dialect = "standard",
        auth_token: str | None = None,
        cancellable: bool = True,
        max_response_bytes: int | None = None,
    ) -> TrajectDbQueryResult:
        """Run one read-only ATQL command and keep its ``text`` and ``detail``.

        This route binds no parameters. Values in ``statement`` must already
        be validated or quoted for ``dialect``.
        """
        return self._run_atql(
            statement,
            read=True,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
            query_id=query_id,
            dialect=dialect,
            auth_token=auth_token,
            cancellable=cancellable,
            max_response_bytes=max_response_bytes,
        )

    def _run_atql(
        self,
        statement: str,
        *,
        read: bool,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
        query_id: str | None = None,
        dialect: Dialect = "standard",
        auth_token: str | None = None,
        cancellable: bool = False,
        max_response_bytes: int | None = None,
        credential: Credential | None = None,
        probe: bool = False,
    ) -> TrajectDbQueryResult:
        budget = self._budget_seconds(deadline, timeout_seconds)
        query_id = _new_query_id(query_id)
        headers = {
            "Content-Type": "application/json",
            "X-TrajectDB-Sql-Dialect": dialect,
        }
        if read:
            headers["X-TrajectDB-Read-Only"] = "1"
        tagged = cancellable and self._can_kill()
        if tagged:
            statement = f"{_query_tag(query_id)} {statement}"
        try:
            reply = self._request(
                "POST",
                "/api/v1/query",
                body=_json_bytes({"query": statement}),
                headers=headers,
                auth_token=auth_token,
                credential=credential,
                budget_seconds=budget,
                repeatable=read,
                probe=probe,
                query_id=query_id,
                max_response_bytes=max_response_bytes,
            )
        except TrajectDbTimeoutError as error:
            if tagged and error.status is None:
                self._kill_in_background(query_id)
            raise
        payload = self._json_reply(reply, query_id)
        columns = tuple(str(name) for name in payload.get("columns") or ())
        # Rows are objects, but arrays when two columns share a name.
        rows = [
            tuple(row.get(name) for name in columns)
            if isinstance(row, dict)
            else tuple(row)
            for row in payload.get("rows") or ()
        ]
        return TrajectDbQueryResult(
            columns=columns,
            column_types=(),
            rows=rows,
            row_count=len(rows),
            elapsed_ms=float(payload.get("elapsed_ms") or 0.0),
            rows_read=None,
            bytes_read=None,
            query_id=query_id,
            text=payload.get("text"),
            detail=payload.get("detail"),
        )

    @staticmethod
    def _json_reply(reply: _Reply, query_id: str | None = None) -> dict[str, Any]:
        try:
            payload = json.loads(reply.body)
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise TrajectDbError(
                "the reply is not a JSON object", status=reply.status, query_id=query_id
            )
        return payload

    # -- cancellation -------------------------------------------------------

    def _can_kill(self) -> bool:
        """KILL QUERY needs an admin role, unless the server runs without auth."""
        if time.monotonic() < self._kill_refused_until:
            return False
        return self._admin_credential is not None or (
            self._credential is None and not self._require_auth_token
        )

    def kill_query(self, query_id: str) -> bool:
        """Ask the server to stop a query this process started as cancellable.

        Returns whether it was still running. The query stops at its next
        check, and its caller then gets a ``TrajectDbCancelledError``. Behind
        a load balancer the lookup may reach another node and find nothing.
        """
        tag = _query_tag(_new_query_id(query_id))
        running = self._run_sql(
            "SELECT query_id, query FROM system.processes",
            None,
            read=True,
            timeout_seconds=_KILL_TIMEOUT_SECONDS,
            database="default",
            credential=self._admin_credential,
            probe=True,
        )
        killed = False
        for server_id, text in running.rows:
            if not str(text).lstrip().startswith(tag):
                continue
            if not _SERVER_QUERY_ID.match(str(server_id)):
                continue
            answer = self._run_atql(
                f"KILL QUERY WHERE query_id = '{server_id}'",
                read=False,
                timeout_seconds=_KILL_TIMEOUT_SECONDS,
                credential=self._admin_credential,
                probe=True,
            )
            killed = killed or any("CANCELLED" in row for row in answer.rows)
        return killed

    def _kill_in_background(self, query_id: str) -> None:
        """Best effort, off the caller's thread: its deadline has passed."""
        slots = self._kill_slots
        if not slots.acquire(blocking=False):
            return

        def run() -> None:
            try:
                self.kill_query(query_id)
            except TrajectDbPermissionError:
                # Not asked again for a while: the comment that marks a query
                # also keeps its answer out of the server's result cache.
                self._kill_refused_until = time.monotonic() + _KILL_REFUSED_SECONDS
                logger.warning(
                    "trajectdb_kill_query_refused",
                    query_id=query_id,
                    hint="the key has no admin role: set TRAJECTDB_ADMIN_API_KEY,"
                    " or timed-out queries run to their end",
                )
            except Exception as exc:  # noqa: BLE001 - the caller already failed
                logger.warning(
                    "trajectdb_kill_query_failed",
                    query_id=query_id,
                    error_type=type(exc).__name__,
                )
            finally:
                slots.release()

        threading.Thread(target=run, name="trajectdb-kill", daemon=True).start()

    # -- writes -------------------------------------------------------------

    def _refuse_if_read_only(self) -> None:
        if self.read_only:
            raise TrajectDbPermissionError("this client is read-only")

    def _chunks(
        self, items: Iterable[Mapping[str, Any]], *, max_items: int | None = None
    ) -> Iterator[list[bytes]]:
        chunk: list[bytes] = []
        size = 0
        for item in items:
            line = _json_bytes(item)
            if len(line) > MAX_ROW_BYTES:
                raise TrajectDbQueryError(
                    f"one row is {len(line)} bytes; the limit is {MAX_ROW_BYTES}",
                    error_class="payload_too_large",
                )
            if chunk and (
                size + len(line) + 2 > self.max_batch_bytes or len(chunk) == max_items
            ):
                yield chunk
                chunk, size = [], 0
            chunk.append(line)
            size += len(line) + 1
        if chunk:
            yield chunk

    def _checked_rows(
        self, rows: Iterable[Mapping[str, Any]], table: str, database: str
    ) -> Iterator[Mapping[str, Any]]:
        known = self._table_columns.get((database, table))
        for row in rows:
            if known is None or not known.issuperset(row):
                # Not cached yet, or a column was added since.
                known = self._read_table_columns(table, database)
                if unknown := sorted(set(row) - known):
                    raise TrajectDbQueryError(
                        f"table {table} has no column {', '.join(unknown)}",
                        error_class="deterministic_client",
                    )
            yield row

    @staticmethod
    def _versioned_spans(
        rows: Iterable[Mapping[str, Any]],
    ) -> Iterator[Mapping[str, Any]]:
        """Each span row with a ``_version`` and an ``is_deleted``.

        One row with neither makes TrajectDB 1.14.2 mark the whole store
        ``lww_unreconciled``: it then removes duplicates on every read, 14 to 31
        times slower, until ``OPTIMIZE TABLE spans FINAL``. A row without a
        version gets the time it is sent, so the last one written wins, as it
        does on the server without this.
        """
        for row in rows:
            missing: dict[str, int] = {}
            if row.get("_version") is None:
                missing["_version"] = time.time_ns()
            if row.get("is_deleted") is None:
                missing["is_deleted"] = 0
            yield {**row, **missing} if missing else row

    def _read_table_columns(self, table: str, database: str) -> frozenset[str]:
        described = self._run_sql(
            f"DESCRIBE TABLE {table}", None, read=True, database=database
        )
        names = frozenset(str(row[0]) for row in described.rows)
        if table == "spans":
            names |= _SPAN_ATTRIBUTE_FIELDS
        self._table_columns[(database, table)] = names
        return names

    def insert_rows(
        self,
        table: str,
        rows: Iterable[Mapping[str, Any]],
        *,
        idempotency_key: str | None = None,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
        database: str | None = None,
        check_columns: bool = True,
    ) -> int:
        """Insert ``rows`` and return how many the server took.

        Sent in chunks of at most ``max_batch_bytes``, each with its own
        ``timeout_seconds``. If a chunk fails, earlier ones stay inserted:
        call again with the same ``idempotency_key`` and rows, and the server
        skips the chunks it already has. Without a key a new call inserts
        everything again.

        An unknown field raises. The server would drop it without a word, and
        ``check_columns=False`` accepts that. A ``spans`` row without
        ``_version`` or ``is_deleted`` gets one (``_versioned_spans``).
        """
        self._refuse_if_read_only()
        self._ensure_process()
        table = identifier(table)
        name = identifier(database or self.database)
        if check_columns:
            rows = self._checked_rows(rows, table, name)
        if table == "spans":
            rows = self._versioned_spans(rows)
        statement = f"INSERT INTO {table} FORMAT JSONEachRow"
        url = {"query": statement}
        if name != "default":
            url["database"] = name
        base = _key_base(idempotency_key)
        inserted = 0
        for index, chunk in enumerate(self._chunks(rows)):
            body = b"\n".join(chunk)
            reply = self._request(
                "POST",
                "/",
                query=url,
                body=body,
                headers={
                    "Content-Type": "application/x-ndjson",
                    "Idempotency-Key": _chunk_key(
                        base, index, f"{name}.{statement}", body
                    ),
                },
                budget_seconds=self._budget_seconds(deadline, timeout_seconds),
                repeatable=True,
            )
            match = _INSERTED.match(reply.body)
            self._require_count(int(match[1]) if match else None, len(chunk), reply)
            inserted += len(chunk)
        return inserted

    @staticmethod
    def _require_count(stored: Any, sent: int, reply: _Reply) -> None:
        if stored != sent:
            raise TrajectDbError(
                f"sent {sent} rows, server reported {stored}", status=reply.status
            )

    def _post_batches(
        self,
        path: str,
        items: Iterable[Mapping[str, Any]],
        *,
        count_field: str,
        max_items: int,
        idempotency_key: str | None,
        deadline: ReadDeadline | None,
        timeout_seconds: float | None,
    ) -> int:
        self._refuse_if_read_only()
        base = _key_base(idempotency_key)
        stored = 0
        for index, chunk in enumerate(self._chunks(items, max_items=max_items)):
            body = b"[" + b",".join(chunk) + b"]"
            reply = self._request(
                "POST",
                path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Idempotency-Key": _chunk_key(base, index, path, body),
                },
                budget_seconds=self._budget_seconds(deadline, timeout_seconds),
                repeatable=True,
            )
            count = self._json_reply(reply).get(count_field)
            self._require_count(count, len(chunk), reply)
            stored += len(chunk)
        return stored

    def ingest_spans(
        self,
        spans: Iterable[Mapping[str, Any]],
        *,
        idempotency_key: str | None = None,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
    ) -> int:
        """Write native span objects (``POST /api/v1/spans/batch``).

        A span with a stored ``(trace_id, span_id)`` replaces it. The server
        drops top-level fields it does not know; put those in ``attributes``.
        """
        return self._post_batches(
            "/api/v1/spans/batch",
            spans,
            count_field="ingested",
            max_items=MAX_SPANS_PER_BATCH,
            idempotency_key=idempotency_key,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
        )

    def upsert_scores(
        self,
        scores: Iterable[Mapping[str, Any]],
        *,
        idempotency_key: str | None = None,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
    ) -> int:
        """Write evaluation scores (``POST /api/v1/scores``)."""
        return self._post_batches(
            "/api/v1/scores",
            scores,
            count_field="upserted",
            max_items=MAX_SPANS_PER_BATCH,
            idempotency_key=idempotency_key,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
        )

    def ingest_otlp(
        self,
        payload: bytes,
        *,
        content_type: str = "application/x-protobuf",
        idempotency_key: str | None = None,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        """Forward one encoded OTLP trace export (``POST /v1/traces``)."""
        self._refuse_if_read_only()
        self._request(
            "POST",
            "/v1/traces",
            body=payload,
            headers={
                "Content-Type": content_type,
                "Idempotency-Key": _chunk_key(
                    _key_base(idempotency_key), 0, "/v1/traces", payload
                ),
            },
            budget_seconds=self._budget_seconds(deadline, timeout_seconds),
            repeatable=True,
        )

    # -- other reads --------------------------------------------------------

    def autocomplete(
        self,
        prefix: str = "",
        *,
        table: str | None = None,
        column: str | None = None,
        mode: str | None = None,
        limit: int | None = None,
        auth_token: str | None = None,
        deadline: ReadDeadline | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Table, column, attribute and value suggestions.

        ``GET``: TrajectDB has no ``POST /api/v1/autocomplete``.
        """
        fields = {
            "prefix": prefix,
            "table": table,
            "column": column,
            "mode": mode,
            "limit": None if limit is None else str(int(limit)),
        }
        reply = self._request(
            "GET",
            "/api/v1/autocomplete",
            query={key: value for key, value in fields.items() if value is not None},
            headers={"X-TrajectDB-Read-Only": "1"},
            auth_token=auth_token,
            budget_seconds=self._budget_seconds(deadline, timeout_seconds),
            repeatable=True,
        )
        return self._json_reply(reply)

    def _probe(self, path: str, timeout_seconds: float) -> bytes:
        # No credential: these routes are public, and a probe must not fail
        # because a key does.
        self._ensure_process()
        return self._send(
            "GET",
            path,
            None,
            {"User-Agent": "futureagi-backend"},
            expires=time.monotonic() + timeout_seconds,
            query_id=None,
            max_response_bytes=None,
        ).body

    def ping(self, *, timeout_seconds: float = _PROBE_TIMEOUT_SECONDS) -> None:
        """Raise unless the server answers ``/ping``."""
        self._probe("/ping", timeout_seconds)

    def healthz(self, *, timeout_seconds: float = _PROBE_TIMEOUT_SECONDS) -> None:
        """Raise unless the process is alive."""
        self._probe("/healthz", timeout_seconds)

    def readyz(self, *, timeout_seconds: float = _PROBE_TIMEOUT_SECONDS) -> None:
        """Raise unless the server accepts traffic (503 while draining)."""
        self._probe("/readyz", timeout_seconds)

    def metrics(self, *, timeout_seconds: float = _PROBE_TIMEOUT_SECONDS) -> str:
        """The server's Prometheus text."""
        return self._probe("/metrics", timeout_seconds).decode("utf-8", "replace")

    def select_one(self, *, timeout_seconds: float = _PROBE_TIMEOUT_SECONDS) -> None:
        """Raise unless a query runs with this client's credential.

        Ignores the circuit breaker, so it sees a recovered server at once.
        """
        self._run_sql(
            "SELECT 1",
            None,
            read=True,
            timeout_seconds=timeout_seconds,
            database="default",
            probe=True,
        )


# One client per role and process.
_clients: dict[str, TrajectDbClient] = {}
_clients_lock = threading.Lock()
_clients_pid = os.getpid()


def _client_from_settings(role: Role) -> TrajectDbClient:
    from django.conf import settings

    config = settings.TRAJECTDB
    app = credential_from(config["TRAJECTDB_API_KEY"], config["TRAJECTDB_API_KEY_FILE"])
    reader = credential_from(
        config["TRAJECTDB_READER_API_KEY"], config["TRAJECTDB_READER_API_KEY_FILE"]
    )
    admin = credential_from(
        config["TRAJECTDB_ADMIN_API_KEY"], config["TRAJECTDB_ADMIN_API_KEY_FILE"]
    )
    credentials: dict[str, Credential | None] = {
        "app": app,
        "reader": reader or app,
        "admin": admin or app,
        "sql_workbench": None,
    }
    return TrajectDbClient(
        config["TRAJECTDB_URL"],
        credential=credentials[role],
        # With one key for everything it is an admin key (Compose, Helm). A key
        # that is not gets a refusal, and the client stops asking for a while.
        admin_credential=admin or app,
        database=config["TRAJECTDB_DATABASE"],
        read_only=role in ("reader", "sql_workbench"),
        # Workbench statements are user text: with auth on they only run under
        # a token that limits them to one project, never under a service key.
        require_auth_token=role == "sql_workbench" and any((app, reader, admin)),
        timeout_seconds=config["TRAJECTDB_TIMEOUT_SECONDS"],
        connect_timeout_seconds=config["TRAJECTDB_CONNECT_TIMEOUT_SECONDS"],
        pool_size=config["TRAJECTDB_POOL_SIZE"],
        max_batch_bytes=config["TRAJECTDB_MAX_BATCH_BYTES"],
        ca_cert=config["TRAJECTDB_CA_CERT"],
    )


def get_trajectdb_client(role: Role = "app") -> TrajectDbClient:
    """This process's client for ``role``, built from ``settings.TRAJECTDB``.

    ``app`` reads and writes, ``reader`` only reads, ``admin`` runs DDL and
    maintenance, ``sql_workbench`` only reads and needs a project token per
    request when the deployment uses credentials.
    """
    global _clients, _clients_lock, _clients_pid
    if role not in ("app", "reader", "sql_workbench", "admin"):
        raise ValueError(f"unknown TrajectDB client role {role!r}")
    if _clients_pid != os.getpid():
        # Forked: the parent's lock may be held by a thread that is not here.
        _clients, _clients_lock, _clients_pid = {}, threading.Lock(), os.getpid()
    client = _clients.get(role)
    if client is None:
        from tfc.telemetry.instrumentation import instrument_trajectdb_client

        with _clients_lock:
            client = _clients.get(role)
            if client is None:
                client = instrument_trajectdb_client(_client_from_settings(role))
                _clients[role] = client
    return client


def close_trajectdb_clients() -> None:
    """Close and forget every client of this process."""
    while _clients:
        _role, client = _clients.popitem()
        client.close()


__all__ = [
    "DEFAULT_MAX_BATCH_BYTES",
    "MAX_ROW_BYTES",
    "TrajectDbClient",
    "TrajectDbQueryResult",
    "close_trajectdb_clients",
    "get_trajectdb_client",
]
