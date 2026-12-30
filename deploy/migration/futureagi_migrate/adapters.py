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
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .journal import require_private_file

MAX_BATCH_BYTES = 3_500_000
RETRYABLE_HTTP = frozenset({408, 429, 500, 502, 503, 504})


class AdapterError(RuntimeError):
    """A request that failed for good. Never holds a credential or a row."""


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

    def open(
        self, path: str, body: bytes | None = None, headers: Mapping[str, str] | None = None
    ) -> Any:
        """The response, after retries of what may succeed later: a connection
        that failed and a server that is busy. A refused statement never is."""
        for attempt in range(self._retries + 1):
            request = urllib.request.Request(
                self.url + path,
                data=body,
                headers={**self._headers, **(headers or {})},
                method="GET" if body is None else "POST",
            )
            try:
                return urllib.request.urlopen(request, timeout=self._timeout, context=self._tls)
            except urllib.error.HTTPError as exc:
                text = exc.read(2000).decode("utf-8", "replace").strip().splitlines()
                detail = text[0][:300] if text else ""
                if exc.code not in RETRYABLE_HTTP or attempt == self._retries:
                    raise AdapterError(f"{self.what}: HTTP {exc.code}: {detail}") from None
            except (OSError, http.client.HTTPException) as exc:
                if attempt == self._retries:
                    reason = getattr(exc, "reason", exc)
                    raise AdapterError(
                        f"{self.what} is not reachable at {self.url}: {reason}"
                    ) from None
            self._sleep(min(0.25 * 2**attempt, 10.0))
        raise AssertionError("unreachable")

    def rows(self, sql: str, path: str) -> Iterator[dict[str, Any]]:
        with self.open(path, f"{sql} FORMAT JSONEachRow".encode()) as response:
            try:
                for line in response:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        # ClickHouse reports a failure after the first bytes of
                        # a 200 answer inside its body.
                        text = line.decode("utf-8", "replace").strip()
                        known = text[:300] if "Exception" in text else "a line that is not JSON"
                        raise AdapterError(f"{self.what} broke off its answer: {known}") from None
                    if not isinstance(row, dict) or set(row) == {"exception"}:
                        raise AdapterError(f"{self.what} broke off its answer")
                    yield row
            except (OSError, http.client.HTTPException) as exc:
                raise AdapterError(
                    f"{self.what} broke off its answer: {type(exc).__name__}"
                ) from None


class ClickHouseSource(_Http):
    """The legacy store. Every request is sent with ``readonly=2``."""

    # 64-bit integers as numbers: the JSON type would otherwise turn an integer
    # inside a sender's metadata into text.
    SETTINGS = {
        "readonly": "2",
        "output_format_json_quote_64bit_integers": "0",
        "output_format_json_quote_denormals": "0",
        "date_time_output_format": "simple",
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

    def query(self, sql: str) -> Iterator[dict[str, Any]]:
        settings = urllib.parse.urlencode({**self.SETTINGS, "database": self.database})
        return self.rows(sql, f"/?{settings}")

    def one(self, sql: str) -> dict[str, Any]:
        found = list(self.query(sql))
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
        # One run may have to write a body again that an earlier one wrote, for
        # instance after the row was lost: the server would answer the same
        # Idempotency-Key from memory and store nothing.
        self._run, self._sent = uuid.uuid4().hex, 0

    def query(self, sql: str) -> Iterator[dict[str, Any]]:
        return self.rows(sql, "/")

    def one(self, sql: str) -> dict[str, Any]:
        found = list(self.query(sql))
        if len(found) != 1:
            raise AdapterError(f"target TrajectDB gave {len(found)} rows where one was expected")
        return found[0]

    def execute(self, sql: str) -> str:
        with self.open("/", sql.encode()) as response:
            return response.read().decode("utf-8", "replace")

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
        self._sent += 1
        body = f"INSERT INTO {sql_name(table)} FORMAT JSONEachRow\n".encode() + b"".join(lines)
        key = hashlib.sha256(f"{self._run}:{self._sent}:".encode() + body).hexdigest()
        with self.open("/", body, {"Idempotency-Key": key}) as response:
            answer = response.read(1000).decode("utf-8", "replace").strip()
        if answer != f"OK {len(lines)}":
            raise AdapterError(
                f"target TrajectDB answered {answer[:80]!r} to {len(lines)} rows for {table}"
            )
        return len(lines)


def encoded(row: Mapping[str, Any]) -> bytes:
    return (json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode()


class Loader:
    """Collects rows of one table and stores them in bounded batches."""

    def __init__(self, target: TrajectDBTarget, table: str, max_rows: int, max_bytes: int = MAX_BATCH_BYTES):
        if max_rows < 1 or not 1 <= max_bytes <= MAX_BATCH_BYTES:
            raise ValueError("batch bounds are out of range")
        self._target, self._table = target, table
        self._max_rows, self._max_bytes = max_rows, max_bytes
        self._lines: list[bytes] = []
        self._size = 0
        self.stored = 0

    def add(self, row: Mapping[str, Any]) -> None:
        line = encoded(row)
        if self._lines and (
            len(self._lines) >= self._max_rows or self._size + len(line) > self._max_bytes
        ):
            self.flush()
        self._lines.append(line)
        self._size += len(line)

    def flush(self) -> None:
        self.stored += self._target.insert(self._table, self._lines)
        self._lines, self._size = [], 0


def batches(rows: Iterable[Any], size: int) -> Iterator[list[Any]]:
    batch: list[Any] = []
    for row in rows:
        batch.append(row)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch
