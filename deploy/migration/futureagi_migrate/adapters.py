"""HTTP access to the legacy ClickHouse (read only) and to TrajectDB.

Standard library only. ClickHouse is read through its own HTTP API with
``FORMAT JSONEachRow``. Both sides raise on anything that is not a complete,
successful answer, so a failed read can never look like an empty table.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import pathlib
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from .journal import require_private_file
from .rows import json_dumps_bytes, json_loads

MAX_BATCH_BYTES = 3_500_000
OPTIMIZE_SECONDS = 6 * 3600.0
RETRYABLE_HTTP = frozenset({408, 429, 500, 502, 503, 504})


# The answer to a statement that needs more memory than one query may use. The
# same statement would get it again; a smaller one may not.
_OVER_MEMORY = ("Code: 241", "max_query_memory")
# Mid-stream ClickHouse timeout/socket exceptions inside a 200 body that are safe to retry.
_TRANSIENT_STREAM = (
    "Code: 159", "Code: 209", "Code: 210", "DB::NetException", "SOCKET_TIMEOUT", "NETWORK_ERROR",
    "Timeout exceeded", "Connection reset", "Broken pipe",
)
# A store's word on the rows of an insert: another attempt gets the same one.
_REFUSED_ROWS = frozenset({400, 413, 422})
_NOT_THE_ROWS = (*_OVER_MEMORY, "Code: 60.", "Code: 81.", "Code: 16.")


class AdapterError(RuntimeError):
    """A request that failed for good. Never holds a credential or a row."""

    def __init__(self, message: str, *, status: int = 0, detail: str = "", transient: bool = False):
        super().__init__(message)
        self.status, self.detail, self.transient = status, detail, transient

    @property
    def too_heavy(self) -> bool:
        """Whether a smaller part of the same question may get an answer."""
        return self.status in (408, 413, 504) or any(mark in self.detail for mark in _OVER_MEMORY)

    @property
    def refuses_rows(self) -> bool:
        """Whether this is about what the rows of an insert say, and not about
        the server or about a table or database that is not there."""
        return self.status in _REFUSED_ROWS and not any(mark in self.detail for mark in _NOT_THE_ROWS)


class Undecodable(dict):
    """A row whose text is not UTF-8, with U+FFFD where it is not: enough to
    name the row, and never to be copied."""


class Refusal(ValueError):
    """Why the target does not take one row."""


def sql_text(value: Any) -> str:
    """``value`` as a SQL string literal (both engines read backslash escapes)."""
    text = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return "'" + text.replace("\n", "\\n").replace("\t", "\\t").replace("\0", "\\0") + "'"


def sql_name(name: str) -> str:
    """``name`` or ``database.name``, quoted."""
    return ".".join("`" + part.replace("`", "") + "`" for part in name.split(".", 1))


@dataclass(frozen=True)
class Credentials:
    """Read from the environment or from a mode 0600 JSON file, never from the
    command line, where every user of the host could read them."""

    source_user: str = ""
    source_password: str = field(default="", repr=False)
    target_api_key: str = field(default="", repr=False)

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None) -> Credentials:
        stored: dict[str, Any] = {}
        if path:
            stored = json.loads(pathlib.Path(require_private_file(path)).read_text())
            if unknown := set(stored) - {"source_user", "source_password", "target_api_key"}:
                raise ValueError(f"unknown keys in the credential file: {sorted(unknown)}")
        env = os.environ.get
        return cls(
            source_user=str(stored.get("source_user") or env("CLICKHOUSE_USER") or ""),
            source_password=str(stored.get("source_password") or env("CLICKHOUSE_PASSWORD") or ""),
            target_api_key=str(
                stored.get("target_api_key")
                or env("TRAJECTDB_ADMIN_API_KEY")
                or env("TRAJECTDB_API_KEY")
                or ""
            ),
        )


def base_url(url: str, what: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError(f"{what} must be an http(s) URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError(
            f"{what} must not carry credentials or a query: use the environment or --credential-file"
        )
    return url.rstrip("/")


class _Http:
    def __init__(
        self,
        url: str,
        what: str,
        headers: Mapping[str, str],
        *,
        timeout: float,
        retries: int,
        ca_cert: str = "",
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.url, self.what = base_url(url, what), what
        self._headers = dict(headers)
        self._timeout, self._retries, self._sleep = timeout, retries, sleep
        self._tls = ssl.create_default_context(cafile=ca_cert or None)
        # What a worker process needs to make its own: a TLS context and a lock
        # do not go from one process to another.
        self._made: dict[str, Any] = {"url": url, "timeout": timeout, "retries": retries, "ca_cert": ca_cert}

    @property
    def retries(self) -> int:
        return self._retries

    def __reduce__(self) -> tuple[Any, ...]:
        return _made_again, (type(self), self._made)

    def open(
        self, path: str, body: bytes | None = None, headers: Mapping[str, str] | None = None, *, once_within: float = 0
    ) -> Any:
        """The response, after retries of what may succeed later: a connection
        that failed and a server that is busy. A refused statement never is.
        With ``once_within`` there is one try, and that many seconds for it."""
        retries, timeout = (0, once_within) if once_within else (self._retries, self._timeout)
        for attempt in range(retries + 1):
            request = urllib.request.Request(
                self.url + path,
                data=body,
                headers={**self._headers, **(headers or {})},
                method="GET" if body is None else "POST",
            )
            try:
                return urllib.request.urlopen(request, timeout=timeout, context=self._tls)
            except urllib.error.HTTPError as exc:
                text = exc.read(2000).decode("utf-8", "replace").strip().splitlines()
                detail = text[0][:300] if text else ""
                over_memory = any(mark in detail for mark in _OVER_MEMORY)
                retryable = exc.code in RETRYABLE_HTTP and not over_memory
                if not retryable or attempt == retries:
                    raise AdapterError(
                        f"{self.what}: HTTP {exc.code}: {detail}",
                        status=exc.code, detail=detail, transient=retryable,
                    ) from None
            except (OSError, http.client.HTTPException) as exc:
                if attempt == retries:
                    reason = getattr(exc, "reason", exc)
                    raise AdapterError(
                        f"{self.what} is not reachable at {self.url}: {reason}",
                        transient=True,
                    ) from None
            self._sleep(min(0.25 * 2**attempt, 10.0))
        raise AssertionError("unreachable")

    def rows(self, sql: str, path: str, *, tolerant: bool = False) -> Iterator[dict[str, Any]]:
        for attempt in range(self._retries + 1):
            yielded = 0
            retry_stream = False
            with self.open(path, f"{sql} FORMAT JSONEachRow".encode()) as response:
                try:
                    for line in response:
                        if not line.strip():
                            continue
                        try:
                            row = json_loads(line)
                        except (ValueError, UnicodeDecodeError):
                            # Distinguish non-UTF-8 row text (quarantinable) from a broken stream.
                            bad_utf8 = False
                            try:
                                line.decode("utf-8")
                            except UnicodeDecodeError:
                                bad_utf8 = True
                            if bad_utf8:
                                try:
                                    row = json_loads(line.decode("utf-8", "replace"))
                                except ValueError:
                                    bad_utf8 = False
                                else:
                                    if not tolerant:
                                        raise AdapterError(f"{self.what} gave a row that is not UTF-8") from None
                                    row = Undecodable(row)
                            if not bad_utf8:
                                # ClickHouse reports a failure after the first bytes of
                                # a 200 answer inside its body, or drops mid-line on EOF.
                                text = line.decode("utf-8", "replace").strip()
                                known = text[:300] if "Exception" in text else "a line that is not JSON"
                                over_memory = any(mark in text for mark in _OVER_MEMORY)
                                transient = (
                                    not over_memory
                                    and (
                                        any(mark in text for mark in _TRANSIENT_STREAM)
                                        or (not line.endswith(b"\n") and "Exception" not in text)
                                    )
                                )
                                if transient and yielded == 0 and attempt < self._retries:
                                    retry_stream = True
                                    break
                                raise AdapterError(
                                    f"{self.what} broke off its answer: {known}",
                                    detail=known, transient=transient,
                                ) from None
                        if not isinstance(row, dict) or set(row) == {"exception"}:
                            detail = str(row.get("exception", ""))[:300] if isinstance(row, dict) else ""
                            transient = bool(detail) and not any(mark in detail for mark in _OVER_MEMORY) and any(
                                mark in detail for mark in _TRANSIENT_STREAM
                            )
                            if transient and yielded == 0 and attempt < self._retries:
                                retry_stream = True
                                break
                            raise AdapterError(f"{self.what} broke off its answer", detail=detail, transient=transient)
                        yielded += 1
                        yield row
                    if retry_stream:
                        self._sleep(min(0.25 * 2**attempt, 10.0))
                        continue
                    if getattr(response, "length", None) and response.length > 0:
                        raise http.client.IncompleteRead(b"", response.length)
                    return
                except (OSError, http.client.HTTPException) as exc:
                    if yielded == 0 and attempt < self._retries:
                        self._sleep(min(0.25 * 2**attempt, 10.0))
                        continue
                    raise AdapterError(
                        f"{self.what} broke off its answer: {type(exc).__name__}",
                        transient=True,
                    ) from None


def _made_again(kind: Callable[..., Any], arguments: Mapping[str, Any]) -> Any:
    return kind(**arguments)


class ClickHouseSource(_Http):
    """The legacy store. Every request is sent with ``readonly=2``."""

    # 64-bit integers as numbers: the JSON type would otherwise turn an integer
    # inside a sender's metadata into text. Generous stream timeouts and an
    # external-sort spill ceiling prevent 30 s send_timeout drops and sort OOMs.
    SETTINGS = {
        "readonly": "2",
        "output_format_json_quote_64bit_integers": "0",
        "output_format_json_quote_denormals": "0",
        "date_time_output_format": "simple",
        "send_timeout": "300",
        "receive_timeout": "300",
        "max_bytes_before_external_sort": "536870912",
    }

    def __init__(
        self,
        url: str,
        credentials: Credentials = Credentials(),
        *,
        database: str = "default",
        timeout: float = 600,
        retries: int = 5,
        **kwargs: Any,
    ):
        headers = {}
        if credentials.source_user or credentials.source_password:
            pair = f"{credentials.source_user or 'default'}:{credentials.source_password}"
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
        kwargs.setdefault("ca_cert", os.environ.get("CLICKHOUSE_CA_CERT", ""))
        super().__init__(url, "source ClickHouse", headers, timeout=timeout, retries=retries, **kwargs)
        self.database = database
        self._made |= {"credentials": credentials, "database": database}

    def query(self, sql: str, *, tolerant: bool = False, **settings: str) -> Iterator[dict[str, Any]]:
        """``tolerant`` gives a row that is not UTF-8 as ``Undecodable``. Only
        for a reader that looks for those; elsewhere one is an error."""
        options = urllib.parse.urlencode({**self.SETTINGS, **settings, "database": self.database})
        return self.rows(sql, f"/?{options}", tolerant=tolerant)

    def one(self, sql: str) -> dict[str, Any]:
        for attempt in range(self._retries + 1):
            try:
                found = list(self.query(sql))
                break
            except AdapterError as exc:
                if not exc.transient or attempt == self._retries:
                    raise
                self._sleep(min(0.25 * 2**attempt, 10.0))
        if len(found) != 1:
            raise AdapterError(f"source ClickHouse gave {len(found)} rows where one was expected")
        return found[0]


class TrajectDBTarget(_Http):
    def __init__(
        self,
        url: str,
        credentials: Credentials = Credentials(),
        *,
        timeout: float = 300,
        retries: int = 5,
        **kwargs: Any,
    ):
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        if credentials.target_api_key:
            headers["Authorization"] = f"Bearer {credentials.target_api_key}"
        kwargs.setdefault("ca_cert", os.environ.get("TRAJECTDB_CA_CERT", ""))
        super().__init__(url, "target TrajectDB", headers, timeout=timeout, retries=retries, **kwargs)
        self._made |= {"credentials": credentials}
        # One run may have to write a body again that an earlier one wrote, for
        # instance after the row was lost: the server would answer the same
        # Idempotency-Key from memory and store nothing.
        self._run, self._sent = uuid.uuid4().hex, 0
        self._counting = threading.Lock()

    def query(self, sql: str) -> Iterator[dict[str, Any]]:
        return self.rows(sql, "/")

    def one(self, sql: str) -> dict[str, Any]:
        for attempt in range(self._retries + 1):
            try:
                found = list(self.query(sql))
                break
            except AdapterError as exc:
                if not exc.transient or attempt == self._retries:
                    raise
                self._sleep(min(0.25 * 2**attempt, 10.0))
        if len(found) != 1:
            raise AdapterError(f"target TrajectDB gave {len(found)} rows where one was expected")
        return found[0]

    def execute(self, sql: str) -> str:
        with self.open("/", sql.encode()) as response:
            return response.read().decode("utf-8", "replace")

    def optimize(self, table: str) -> str:
        """Join the versions of each row. It takes as long as the table is large,
        11 minutes for 3 million spans, and is asked for once: a second one
        beside a first that still works would only add to the load."""
        with self.open("/", f"OPTIMIZE TABLE {table} FINAL".encode(), once_within=OPTIMIZE_SECONDS) as response:
            answer = response.read(1000).decode("utf-8", "replace").strip()
        if "OPTIMIZED" not in answer.split():
            raise AdapterError(f"OPTIMIZE TABLE {table} FINAL answered {answer[:200]!r}")
        return answer

    def get(self, path: str) -> str:
        with self.open(path) as response:
            return response.read(10_000).decode("utf-8", "replace")

    def insert(self, table: str, lines: Sequence[bytes]) -> int:
        """Store encoded rows, all of them or an error.

        A retry after a lost answer carries the same Idempotency-Key, so it
        cannot store a row twice, not even in a table without a key.
        """
        if not lines:
            return 0
        with self._counting:
            self._sent += 1
            number = self._sent
        body = f"INSERT INTO {sql_name(table)} FORMAT JSONEachRow\n".encode() + b"".join(lines)
        key = hashlib.sha256(f"{self._run}:{number}:".encode() + body).hexdigest()
        with self.open("/", body, {"Idempotency-Key": key}) as response:
            answer = response.read(1000).decode("utf-8", "replace").strip()
        if answer != f"OK {len(lines)}":
            raise AdapterError(
                f"target TrajectDB answered {answer[:80]!r} to {len(lines)} rows for {table}"
            )
        return len(lines)


def encoded(row: Mapping[str, Any]) -> bytes:
    return json_dumps_bytes(row, allow_nan=False, newline=True)


class Loader:
    """Collects rows of one table and stores them in bounded batches."""

    def __init__(
        self,
        target: TrajectDBTarget,
        table: str,
        max_rows: int,
        max_bytes: int = MAX_BATCH_BYTES,
        *,
        refused: Callable[[Any, Exception], None] | None = None,
    ):
        if max_rows < 1 or not 1 <= max_bytes <= MAX_BATCH_BYTES:
            raise ValueError("batch bounds are out of range")
        self._target, self._table = target, table
        self._max_rows, self._max_bytes = max_rows, max_bytes
        # Called with a row's origin and the reason when the target does not
        # take that row; without it such a row stops the run.
        self._refused = refused
        self._rows: list[tuple[bytes, Any]] = []
        self._size = 0
        self.stored = 0

    def add(self, row: Mapping[str, Any], origin: Any = None) -> None:
        try:
            line = encoded(row)
        except ValueError as exc:  # A number or a text that JSON does not have.
            if self._refused is None:
                raise
            self._refused(origin, exc)
            return
        self.add_encoded(line, origin)

    def add_encoded(self, line: bytes, origin: Any = None) -> None:
        if self._rows and (
            len(self._rows) >= self._max_rows or self._size + len(line) > self._max_bytes
        ):
            self.flush()
        self._rows.append((line, origin))
        self._size += len(line)

    def flush(self) -> None:
        rows, self._rows, self._size = self._rows, [], 0
        self._store(rows)

    def _store(self, rows: list[tuple[bytes, Any]]) -> None:
        """A refused batch stored nothing, so its halves are sent until the
        rows that the target does not take are alone."""
        try:
            self.stored += self._target.insert(self._table, [line for line, _ in rows])
        except AdapterError as exc:
            if self._refused is None or not exc.refuses_rows:
                raise
            if len(rows) == 1:
                self._refused(rows[0][1], Refusal(exc.detail.rpartition("DB::Exception: ")[2] or str(exc)))
                return
            half = len(rows) // 2
            self._store(rows[:half])
            self._store(rows[half:])


def in_order(run: Callable[[Any], Any], items: Iterable[Any], workers: int) -> Iterator[Any]:
    """``run`` of every item, in the order of the items, with ``workers`` of
    them at work and never more than twice as many answers waiting."""
    if workers < 2:
        yield from map(run, items)
        return
    with ThreadPoolExecutor(max_workers=workers) as pool:
        waiting: deque[Future] = deque()
        try:
            for item in items:
                waiting.append(pool.submit(run, item))
                if len(waiting) >= 2 * workers:
                    yield waiting.popleft().result()
            while waiting:
                yield waiting.popleft().result()
        finally:
            for future in waiting:
                future.cancel()


def batches(rows: Iterable[Any], size: int) -> Iterator[list[Any]]:
    batch: list[Any] = []
    for row in rows:
        batch.append(row)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch
