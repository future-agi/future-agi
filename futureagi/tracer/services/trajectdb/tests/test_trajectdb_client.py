"""TrajectDB client: wire behaviour against a fake server and a real one.

The live tests start a throwaway ``trajectdb serve`` on a free port. They need
the binary: ``TRAJECTDB_TEST_BINARY``, or ``trajectdb`` on ``PATH``. Without it
they are skipped. No Django, ClickHouse or PostgreSQL is needed:

    uv run --no-project --with pytest --with urllib3 --with pyjwt \
        --with structlog --with opentelemetry-sdk \
        python -m pytest -c /dev/null --rootdir . --noconftest \
        tracer/services/trajectdb/tests/test_trajectdb_client.py
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest

from tfc.utils.sql_fingerprint import sql_fingerprint
from tfc.utils.trajectdb_auth import (
    OIDC_AUDIENCE,
    OIDC_ISSUER,
    credential_from,
    mint_project_token,
    redact_headers,
)
from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.trajectdb import client as client_module
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.deterministic_id import (
    NS_ENDUSER,
    NS_SESSION,
    deterministic_span_id,
    deterministic_trace_id,
)
from tracer.services.trajectdb.errors import (
    TrajectDbCancelledError,
    TrajectDbCircuitOpenError,
    TrajectDbConnectionError,
    TrajectDbError,
    TrajectDbPermissionError,
    TrajectDbQueryError,
    TrajectDbRateLimitError,
    TrajectDbTimeoutError,
    TrajectDbUnavailableError,
    error_from_response,
    is_read_budget_error,
    is_read_unavailable_error,
    is_transient_error,
)
from tracer.services.trajectdb.health import (
    PgMirrorHealthClient,
    TrajectDbHealthClient,
)
from tracer.services.trajectdb.params import bind_parameters
from tracer.services.trajectdb.query_service import TrajectDbQueryService

pytestmark = pytest.mark.unit

HS256_SECRET = "test-secret-0123456789abcdef0123456789"
EMPTY_RESULT = {
    "meta": [{"name": "a", "type": "Int64"}],
    "data": [[1]],
    "rows": 1,
    "statistics": {"elapsed": 0.002, "rows_read": 1, "bytes_read": 0},
}
NASTY = "it's \\ back\nnl\ttab\0nul é漢 \u2028 `\" {x:String} %(x)s -- /* '"


# -- fake server -------------------------------------------------------------


@dataclass
class Seen:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes
    client_port: int


@dataclass
class Answer:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0.0
    # Close the connection without answering.
    drop: bool = False
    # Seconds between single bytes of the body.
    trickle: float = 0.0


def compact(payload: dict | None = None) -> Answer:
    return Answer(body=json.dumps(payload or EMPTY_RESULT).encode())


class FakeServer:
    """Answers requests from ``script``; the last answer repeats."""

    def __init__(self) -> None:
        self.seen: list[Seen] = []
        self.script: list[Answer | Callable[[Seen], Answer]] = [compact()]
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args) -> None:
                pass

            def _handle(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                parts = urlsplit(self.path)
                seen = Seen(
                    self.command,
                    parts.path,
                    parse_qs(parts.query, keep_blank_values=True),
                    {key.lower(): value for key, value in self.headers.items()},
                    self.rfile.read(size),
                    self.client_address[1],
                )
                with fake._lock:
                    fake.seen.append(seen)
                    step = fake.script[0]
                    if len(fake.script) > 1:
                        fake.script.pop(0)
                answer = step(seen) if callable(step) else step
                if answer.delay:
                    time.sleep(answer.delay)
                if answer.drop:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                try:
                    self.send_response(answer.status)
                    for name, value in answer.headers.items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(answer.body)))
                    self.end_headers()
                    if not answer.trickle:
                        self.wfile.write(answer.body)
                        return
                    for byte in answer.body:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(answer.trickle)
                except OSError:
                    pass  # the client gave up, as some tests want

            do_GET = do_POST = _handle

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(
            target=self._server.serve_forever, args=(0.01,), daemon=True
        ).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def fake() -> Iterator[FakeServer]:
    server = FakeServer()
    yield server
    server.close()


@pytest.fixture(autouse=True)
def quick_backoff(monkeypatch):
    monkeypatch.setattr(client_module, "_BACKOFF_SECONDS", 0.001)


def closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


BUSY = Answer(
    503,
    b"Code: 202. DB::Exception: Too many simultaneous queries; retry shortly\n",
    {"X-ClickHouse-Exception-Code": "202", "Retry-After": "0"},
)


# -- parameters --------------------------------------------------------------


def test_small_values_go_into_the_url_and_leave_the_statement_alone():
    sql = "SELECT {s:String}, {n:UInt64}, {a:Array(String)}, {z:Nullable(String)}"
    statement, url, inlined = bind_parameters(
        sql,
        {"s": "it's\n", "n": 5, "a": ["x", "b'c"], "z": None, "unused": 1},
        url_budget=1_000,
    )
    assert (statement, inlined) == (sql, False)
    assert url == {"s": "it\\'s\\n", "n": "5", "a": "['x','b\\'c']", "z": "\\N"}


def test_only_the_largest_values_are_written_into_the_statement():
    ids = [f"id-{number}" for number in range(2_000)]
    statement, url, inlined = bind_parameters(
        "SELECT 1 WHERE id IN {ids:Array(String)} AND p = {p:String}",
        {"ids": ids, "p": "p1"},
        url_budget=500,
    )
    assert inlined
    assert url == {"p": "p1"}
    assert "'id-0','id-1'" in statement
    assert "{p:String}" in statement


def test_python_style_uses_the_python_type():
    statement, url, _ = bind_parameters(
        "SELECT %(a)s, x IN %(t)s, y IN %(l)s, %(n)s, 7 %% 4, '100%%', %(d)s",
        {
            "a": "o'x",
            "t": (1, 2),
            "l": ["p"],
            "n": None,
            "d": datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC),
        },
        url_budget=1_000,
    )
    assert url == {}
    assert statement == (
        "SELECT 'o\\'x', x IN (1,2), y IN ['p'], NULL, 7 % 4, '100%',"
        " '2026-01-02 03:04:05.000006'"
    )


def test_placeholders_in_strings_and_comments_are_not_bound():
    sql = "SELECT '{a:String}', \"%(b)s\" -- {c:String}\n /* %(d)s */"
    assert bind_parameters(sql, {}, url_budget=100) == (sql, {}, False)


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("UInt64", "1 OR 1=1"),
        ("Float64", float("nan")),
        ("Array(UInt64)", ["1", "2)"]),
        ("Identifier", "spans; DROP"),
    ],
)
def test_a_value_that_does_not_fit_its_type_is_refused(kind, value):
    with pytest.raises(ValueError):
        bind_parameters(f"SELECT {{v:{kind}}}", {"v": value}, url_budget=1_000)


def test_missing_and_unsupported_parameters_raise():
    with pytest.raises(ValueError, match="'v'"):
        bind_parameters("SELECT {v:String}", {}, url_budget=100)
    with pytest.raises(TypeError):
        bind_parameters("SELECT {v:String}", {"v": {"a": 1}}, url_budget=100)
    with pytest.raises(TypeError):
        bind_parameters("SELECT {v:Array(String)}", {"v": "abc"}, url_budget=100)


def test_datetimes_are_utc_text_of_one_width():
    ist = timezone(timedelta(hours=5, minutes=30))
    _, url, _ = bind_parameters(
        "SELECT {a:DateTime64(6)}, {b:DateTime64(6)}, {c:Date}",
        {
            "a": datetime(2026, 1, 1, 5, 30, tzinfo=ist),
            "b": datetime(2026, 1, 1),
            "c": date(2026, 1, 1),
        },
        url_budget=1_000,
    )
    assert url["a"] == url["b"] == "2026-01-01 00:00:00.000000"
    assert url["c"] == "2026-01-01"


# -- errors ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "headers", "body", "kind", "transient"),
    [
        # Replies recorded from TrajectDB 1.14.2.
        (
            400,
            {
                "X-TrajectDB-Error-Class": "deterministic_client",
                "X-ClickHouse-Exception-Code": "62",
            },
            b"Code: 62. DB::Exception: Query parse error",
            TrajectDbQueryError,
            False,
        ),
        (
            404,
            {"X-ClickHouse-Exception-Code": "60"},
            b"Code: 60. DB::Exception: Not found: table 'nope'",
            TrajectDbQueryError,
            False,
        ),
        (
            400,
            {"X-TrajectDB-Error-Class": "not_found"},
            b'{"error":"Not found: table \'nope\'"}',
            TrajectDbQueryError,
            False,
        ),
        (
            500,
            {
                "X-TrajectDB-Error-Class": "resource_exhausted",
                "X-ClickHouse-Exception-Code": "241",
            },
            b"Code: 241. DB::Exception: Resource exhausted",
            TrajectDbRateLimitError,
            False,
        ),
        (
            429,
            {"X-TrajectDB-Error-Class": "resource_exhausted", "Retry-After": "1"},
            b'{"error":"Resource exhausted"}',
            TrajectDbRateLimitError,
            False,
        ),
        (
            504,
            {
                "X-TrajectDB-Error-Class": "timeout",
                "X-ClickHouse-Exception-Code": "159",
            },
            b"Code: 159. DB::Exception: Timeout exceeded",
            TrajectDbTimeoutError,
            False,
        ),
        (BUSY.status, BUSY.headers, BUSY.body, TrajectDbUnavailableError, True),
        (
            401,
            {"X-ClickHouse-Exception-Code": "516"},
            b"Code: 516. DB::Exception: unauthorized",
            TrajectDbPermissionError,
            False,
        ),
        (
            403,
            {"X-ClickHouse-Exception-Code": "164"},
            b"Code: 164. DB::Exception: READONLY",
            TrajectDbPermissionError,
            False,
        ),
        (
            499,
            {"X-ClickHouse-Exception-Code": "394"},
            b"Code: 394. DB::Exception: Query cancelled",
            TrajectDbCancelledError,
            False,
        ),
        (414, {}, b'{"error":"request URI exceeds"}', TrajectDbQueryError, False),
        # From the server source.
        (
            409,
            {"Retry-After": "1"},
            b'{"error":"in flight"}',
            TrajectDbQueryError,
            True,
        ),
        (413, {}, b'{"error":"too large"}', TrajectDbQueryError, False),
        (503, {}, b'{"error":"draining"}', TrajectDbUnavailableError, True),
        (
            507,
            {"X-TrajectDB-Error-Class": "storage_full"},
            b"{}",
            TrajectDbUnavailableError,
            False,
        ),
        (500, {}, b"", TrajectDbUnavailableError, False),
    ],
)
def test_replies_map_to_typed_errors(status, headers, body, kind, transient):
    error = error_from_response(status, headers, body)
    assert type(error) is kind
    assert error.status == status
    assert is_transient_error(error) is transient


def test_error_text_never_carries_server_text():
    error = error_from_response(
        400,
        {"X-ClickHouse-Exception-Code": "62"},
        b"Code: 62. DB::Exception: near 'customer-secret'",
        query_id="q1",
    )
    assert "customer-secret" not in str(error) + repr(error)
    assert "customer-secret" in error.detail
    assert error.code == 62


def test_a_timeout_is_also_the_request_wall_error():
    assert issubclass(TrajectDbTimeoutError, ReadDeadlineExceeded)
    assert is_read_budget_error(TrajectDbTimeoutError())
    assert is_read_budget_error(TrajectDbRateLimitError())
    assert not is_read_budget_error(TrajectDbQueryError())
    assert is_read_unavailable_error(TrajectDbConnectionError())
    assert not is_read_unavailable_error(TrajectDbQueryError())
    assert not is_read_unavailable_error(TrajectDbPermissionError())


# -- requests ----------------------------------------------------------------


def test_a_read_is_read_only_on_both_routes(fake):
    client = TrajectDbClient(fake.url)
    client.query("SELECT 1", cancellable=False)
    fake.script = [Answer(body=b'{"columns":[],"rows":[]}')]
    client.atql("SHOW TREE 'x'", cancellable=False)
    sql, atql = fake.seen
    assert sql.path == "/"
    assert sql.query["readonly"] == ["2"]
    assert sql.query["default_format"] == ["JSONCompact"]
    assert sql.headers["x-trajectdb-sql-dialect"] == "clickhouse"
    assert sql.body == b"SELECT 1"
    assert atql.path == "/api/v1/query"
    assert json.loads(atql.body) == {"query": "SHOW TREE 'x'"}
    assert sql.headers["x-trajectdb-read-only"] == "1"
    assert atql.headers["x-trajectdb-read-only"] == "1"


def test_result_types_and_large_integers(fake):
    fake.script = [
        compact(
            {
                "meta": [
                    {"name": "u", "type": "UInt64"},
                    {"name": "a", "type": "Array(Nullable(UInt64))"},
                    {"name": "s", "type": "String"},
                    {"name": "u", "type": "Nullable(Int64)"},
                    {"name": "bad", "type": "UInt64"},
                ],
                "data": [
                    [
                        "18446744073709551615",
                        ["18446744073709551615", 1],
                        "7",
                        None,
                        "x",
                    ]
                ],
                "rows": 1,
                "statistics": {"elapsed": 0.5, "rows_read": 9, "bytes_read": 0},
            }
        )
    ]
    result = TrajectDbClient(fake.url).query("SELECT 1", query_id="my-id")
    assert result.rows == [(2**64 - 1, [2**64 - 1, 1], "7", None, "x")]
    assert result.columns == ("u", "a", "s", "u", "bad")
    assert result.column_types[1] == "Array(Nullable(UInt64))"
    assert (result.row_count, result.elapsed_ms, result.rows_read) == (1, 500.0, 9)
    assert result.bytes_read is None
    assert result.query_id == "my-id"
    assert result.scalar() == 2**64 - 1
    assert result.as_dicts()[0]["u"] is None


def test_atql_rows_as_objects_or_arrays(fake):
    client = TrajectDbClient(fake.url)
    fake.script = [
        Answer(
            body=json.dumps(
                {
                    "columns": ["b", "a"],
                    "rows": [{"a": 1, "b": 2}],
                    "elapsed_ms": 1.5,
                    "text": "tree",
                    "detail": {"k": 1},
                }
            ).encode()
        ),
        Answer(body=b'{"columns":["1","1"],"rows":[[1,1]],"elapsed_ms":0}'),
    ]
    tree = client.atql("SHOW TREE 'x'")
    assert tree.rows == [(2, 1)]
    assert (tree.text, tree.detail, tree.column_types) == ("tree", {"k": 1}, ())
    assert client.atql("SELECT 1, 1").rows == [(1, 1)]


def test_a_compressed_reply_is_decoded_and_can_be_capped(fake):
    body = json.dumps({**EMPTY_RESULT, "data": [[n] for n in range(5_000)]}).encode()
    fake.script = [
        Answer(body=gzip.compress(body), headers={"Content-Encoding": "gzip"})
    ]
    client = TrajectDbClient(fake.url)
    assert client.query("SELECT 1").row_count == 5_000
    assert fake.seen[0].headers["accept-encoding"] == "gzip"
    with pytest.raises(TrajectDbQueryError) as caught:
        client.query("SELECT 1", max_response_bytes=1_000)
    assert caught.value.error_class == "payload_too_large"


def test_a_reply_in_another_format_is_an_error(fake):
    fake.script = [Answer(body=b'{"a":1}\n')]
    with pytest.raises(TrajectDbError, match="request failed"):
        TrajectDbClient(fake.url).query("SELECT 1 FORMAT JSONEachRow")


# -- credentials -------------------------------------------------------------


def test_a_request_token_replaces_the_key_and_travels_alone(fake):
    client = TrajectDbClient(fake.url, credential=credential_from("service-key"))
    client.query("SELECT 1")
    client.query("SELECT 1", auth_token="project.jwt")
    first, second = (seen.headers for seen in fake.seen)
    assert first["authorization"] == "Bearer service-key"
    assert second["authorization"] == "Bearer project.jwt"
    for headers in (first, second):
        assert not {"x-api-key", "x-clickhouse-key", "x-clickhouse-user"} & set(headers)


def test_a_workbench_client_never_runs_without_a_token(fake):
    client = TrajectDbClient(fake.url, read_only=True, require_auth_token=True)
    with pytest.raises(TrajectDbPermissionError):
        client.query("SELECT 1")
    with pytest.raises(TrajectDbPermissionError):
        client.atql("SHOW TREE 'x'")
    assert fake.seen == []
    client.query("SELECT 1", auth_token="project.jwt")
    assert len(fake.seen) == 1


def test_a_read_only_client_refuses_writes_before_sending(fake):
    client = TrajectDbClient(fake.url, read_only=True)
    for write in (
        lambda: client.command("DROP TABLE t"),
        lambda: client.insert_rows("t", [{"a": 1}]),
        lambda: client.ingest_spans([{}]),
        lambda: client.upsert_scores([{}]),
        lambda: client.ingest_otlp(b""),
    ):
        with pytest.raises(TrajectDbPermissionError):
            write()
    assert fake.seen == []


def test_a_key_file_is_read_again_for_every_request(fake, tmp_path):
    key_file = tmp_path / "key"
    key_file.write_text("first\n")
    client = TrajectDbClient(
        fake.url, credential=credential_from("static", str(key_file))
    )
    client.query("SELECT 1")
    key_file.write_text("second\n")
    client.query("SELECT 1")
    sent = [seen.headers["authorization"] for seen in fake.seen]
    assert sent == ["Bearer first", "Bearer second"]
    key_file.write_text("  ")
    with pytest.raises(ValueError, match="empty"):
        client.query("SELECT 1")
    assert credential_from("", "") is None


def test_project_tokens_are_short_lived_and_name_one_project():
    project = uuid.uuid4()
    claims = jwt.decode(
        mint_project_token(project, secret=HS256_SECRET),
        HS256_SECRET,
        algorithms=["HS256"],
        audience=OIDC_AUDIENCE,
        issuer=OIDC_ISSUER,
    )
    assert claims["project_id"] == str(project)
    assert claims["role"] == "ro_sql_workbench"
    assert claims["exp"] - claims["iat"] == 60
    for project_id, secret in ((None, HS256_SECRET), ("  ", HS256_SECRET), ("p", "x")):
        with pytest.raises(ValueError):
            mint_project_token(project_id, secret=secret)


def test_credential_headers_are_redacted():
    assert redact_headers(
        {"Authorization": "Bearer x", "X-API-Key": "k", "A": "b"}
    ) == {
        "Authorization": "***",
        "X-API-Key": "***",
        "A": "b",
    }


@pytest.mark.parametrize(
    "url", ["ftp://h", "http://", "http://u:p@h:1", "http://h?api_key=x"]
)
def test_a_url_with_credentials_or_another_scheme_is_refused(url):
    with pytest.raises(ValueError):
        TrajectDbClient(url)


# -- retries, deadline, breaker ----------------------------------------------


def test_a_busy_server_is_asked_again(fake):
    fake.script = [BUSY, BUSY, compact()]
    assert TrajectDbClient(fake.url).query("SELECT 1").scalar() == 1
    assert len(fake.seen) == 3


@pytest.mark.parametrize(
    "answer",
    [
        Answer(504, b"{}", {"X-TrajectDB-Error-Class": "timeout", "Retry-After": "0"}),
        Answer(429, b"{}", {"X-TrajectDB-Error-Class": "limit_reached"}),
        Answer(400, b"{}", {"X-TrajectDB-Error-Class": "deterministic_client"}),
        Answer(403, b"{}"),
    ],
)
def test_a_final_answer_is_not_asked_again(fake, answer):
    fake.script = [answer]
    with pytest.raises(TrajectDbError):
        TrajectDbClient(fake.url).query("SELECT 1")
    assert len(fake.seen) == 1


def test_a_dropped_connection_repeats_reads_and_keyed_writes_only(fake):
    client = TrajectDbClient(fake.url)
    fake.script = [Answer(drop=True), compact()]
    assert client.query("SELECT 1").scalar() == 1

    fake.seen.clear()
    fake.script = [Answer(drop=True), compact()]
    with pytest.raises(TrajectDbConnectionError) as caught:
        client.command("OPTIMIZE TABLE t")
    assert caught.value.request_sent
    assert len(fake.seen) == 1

    fake.seen.clear()
    fake.script = [Answer(drop=True), compact()]
    client.command("OPTIMIZE TABLE t", idempotency_key="k")
    first, second = (seen.headers["idempotency-key"] for seen in fake.seen)
    assert first == second


def test_dns_and_tls_failures_are_not_repeated(fake, monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    for url in ("http://trajectdb.invalid:4318", fake.url.replace("http:", "https:")):
        with pytest.raises(TrajectDbConnectionError) as caught:
            TrajectDbClient(url).query("SELECT 1")
        assert not caught.value.transient
        assert "invalid" not in str(caught.value) + caught.value.detail
    assert sleeps == []


@pytest.mark.parametrize(
    "answer", [Answer(delay=3.0), Answer(body=b"x" * 400, trickle=0.02)]
)
def test_the_deadline_covers_the_whole_reply(fake, answer):
    fake.script = [answer]
    started = time.monotonic()
    with pytest.raises(TrajectDbTimeoutError):
        TrajectDbClient(fake.url).query("SELECT 1", deadline=ReadDeadline.start(300))
    assert time.monotonic() - started < 1.5


def test_retries_stay_inside_the_deadline(fake):
    fake.script = [Answer(503, b"{}", {"Retry-After": "5"})]
    started = time.monotonic()
    with pytest.raises(TrajectDbUnavailableError):
        TrajectDbClient(fake.url).query("SELECT 1", timeout_seconds=1)
    assert time.monotonic() - started < 0.9
    assert len(fake.seen) == 1


def test_an_expired_deadline_sends_nothing(fake):
    deadline = ReadDeadline(total_ms=10, started=time.monotonic() - 1)
    with pytest.raises(ReadDeadlineExceeded):
        TrajectDbClient(fake.url).query("SELECT 1", deadline=deadline)
    assert fake.seen == []


def test_the_circuit_opens_after_connection_failures_and_closes_again(
    fake, monkeypatch
):
    client = TrajectDbClient(closed_port_url())
    for _ in range(5):
        with pytest.raises(TrajectDbConnectionError):
            client.query("SELECT 1")
    with pytest.raises(TrajectDbCircuitOpenError) as caught:
        client.query("SELECT 1")
    assert caught.value.retry_after_seconds > 0
    # A probe ignores the open circuit.
    with pytest.raises(TrajectDbConnectionError):
        client.select_one()

    client._base_url = fake.url
    monkeypatch.setattr(client._breaker, "_cooldown", 0.0)
    assert client.query("SELECT 1").scalar() == 1
    monkeypatch.setattr(client._breaker, "_cooldown", 60.0)
    assert client.query("SELECT 1").scalar() == 1


def test_refused_slow_and_busy_statements_do_not_open_the_circuit(fake):
    client = TrajectDbClient(fake.url)
    for answer in (Answer(400, b"{}"), BUSY, Answer(delay=0.2)):
        fake.script = [answer]
        for _ in range(6):
            with pytest.raises(TrajectDbError) as caught:
                client.query("SELECT 1", timeout_seconds=0.05)
            assert not isinstance(caught.value, TrajectDbCircuitOpenError)


def test_a_forked_child_gets_its_own_pool_and_locks(fake):
    client = TrajectDbClient(fake.url)
    client.query("SELECT 1")
    pool, breaker = client._pool, client._breaker
    client._pid = -1  # as a child sees the parent's client
    client.query("SELECT 1")
    assert client._pool is not pool
    assert client._breaker is not breaker


def test_one_connection_serves_every_kind_of_reply(fake):
    client = TrajectDbClient(fake.url)
    zipped = gzip.compress(json.dumps(EMPTY_RESULT).encode())
    fake.script = [
        compact(),
        Answer(body=zipped, headers={"Content-Encoding": "gzip"}),
        Answer(400, b"Code: 62. DB::Exception: no\n"),
        Answer(500, b""),
        BUSY,
        compact(),
        Answer(body=b"OK 1\n"),
        Answer(body=b'{"columns":[],"rows":[]}'),
        compact(),
    ]
    client.query("SELECT 1")
    client.query("SELECT 1")
    for _ in range(2):
        with pytest.raises(TrajectDbError):
            client.query("SELECT 1")
    client.query("SELECT 1")
    client.insert_rows("t", [{"a": 1}], check_columns=False)
    client.atql("SHOW TREE 'x'")
    client.ping()
    assert len(fake.seen) == 9
    assert len({seen.client_port for seen in fake.seen}) == 1


def test_threads_share_one_client(fake):
    client = TrajectDbClient(fake.url, pool_size=4)
    failures: list[BaseException] = []

    def work() -> None:
        try:
            for _ in range(10):
                assert client.query("SELECT 1").scalar() == 1
        except BaseException as exc:  # noqa: BLE001 - reported below
            failures.append(exc)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == []
    assert len(fake.seen) == 80


# -- cancellation ------------------------------------------------------------


def test_only_a_client_that_can_cancel_marks_its_statements(fake):
    key = credential_from("k")
    for client, tagged in (
        (TrajectDbClient(fake.url), True),
        (TrajectDbClient(fake.url, credential=key), False),
        (TrajectDbClient(fake.url, credential=key, admin_credential=key), True),
    ):
        fake.seen.clear()
        client.query("SELECT 1", query_id="abc")
        assert fake.seen[0].body.startswith(b"/* fagi_qid:abc */ ") is tagged


def test_a_timed_out_query_is_killed_by_the_servers_own_id(fake):
    killed = threading.Event()

    def answer(seen: Seen) -> Answer:
        if b"system.processes" in seen.body:
            return compact(
                {
                    "meta": [
                        {"name": "query_id", "type": "String"},
                        {"name": "query", "type": "String"},
                    ],
                    "data": [
                        ["q-1-7", "/* fagi_qid:other */ SELECT 2"],
                        ["q-1-8", "/* fagi_qid:slow */ SELECT 1"],
                    ],
                }
            )
        if b"KILL QUERY" in seen.body:
            killed.set()
            return Answer(
                body=b'{"columns":["query_id","status"],"rows":[["q-1-8","CANCELLED"]]}'
            )
        return Answer(delay=1.0)

    fake.script = [answer]
    client = TrajectDbClient(
        fake.url,
        credential=credential_from("app-key"),
        admin_credential=credential_from("admin-key"),
    )
    with pytest.raises(TrajectDbTimeoutError):
        client.query("SELECT 1", query_id="slow", timeout_seconds=0.1)
    assert killed.wait(3)
    kill = next(seen for seen in fake.seen if b"KILL" in seen.body)
    assert json.loads(kill.body) == {"query": "KILL QUERY WHERE query_id = 'q-1-8'"}
    assert kill.headers["authorization"] == "Bearer admin-key"
    # The server refuses KILL on a read-only request.
    assert "x-trajectdb-read-only" not in kill.headers


# -- writes ------------------------------------------------------------------


def describe_or_insert(seen: Seen) -> Answer:
    if seen.body.startswith(b"DESCRIBE"):
        return compact(
            {
                "meta": [{"name": "name", "type": "String"}],
                "data": [["id"], ["n"], ["payload"]],
            }
        )
    return Answer(body=b"OK %d\n" % len(seen.body.splitlines()))


def test_rows_are_split_under_the_limit_with_one_key_per_chunk(fake):
    fake.script = [describe_or_insert]
    client = TrajectDbClient(fake.url, max_batch_bytes=2_000)
    rows = [{"id": str(n), "payload": "x" * 300} for n in range(20)]
    assert client.insert_rows("t", iter(rows), idempotency_key="import-1") == 20
    inserts = fake.seen[1:]
    assert len(inserts) > 1
    assert all(len(seen.body) <= 2_000 for seen in inserts)
    assert inserts[0].query["query"] == ["INSERT INTO t FORMAT JSONEachRow"]
    lines = [line for seen in inserts for line in seen.body.splitlines()]
    assert [json.loads(line)["id"] for line in lines] == [row["id"] for row in rows]
    keys = [seen.headers["idempotency-key"] for seen in inserts]
    assert len(set(keys)) == len(keys)
    assert all(key.startswith("import-1:") and len(key) <= 256 for key in keys)

    # The same call sends the same keys, so the server can skip its chunks.
    fake.seen.clear()
    client.insert_rows("t", rows, idempotency_key="import-1")
    assert [seen.headers["idempotency-key"] for seen in fake.seen] == keys
    # Other rows under the same key do not reuse them.
    fake.seen.clear()
    client.insert_rows("t", [{"id": "other"}], idempotency_key="import-1")
    assert fake.seen[0].headers["idempotency-key"] not in keys


def test_an_unknown_field_is_refused_and_a_new_column_is_noticed(fake):
    fake.script = [describe_or_insert]
    client = TrajectDbClient(fake.url)
    with pytest.raises(TrajectDbQueryError) as caught:
        client.insert_rows("t", [{"id": "1", "nope": 2}])
    assert "nope" in caught.value.detail
    assert not any("idempotency-key" in seen.headers for seen in fake.seen)
    client._table_columns[("default", "t")] = frozenset({"id"})
    assert client.insert_rows("t", [{"id": "1", "n": 2}]) == 1


def test_a_short_count_or_an_oversized_row_is_an_error(fake):
    fake.script = [Answer(body=b"OK 1\n")]
    client = TrajectDbClient(fake.url)
    with pytest.raises(TrajectDbError) as caught:
        client.insert_rows("t", [{"a": 1}, {"a": 2}], check_columns=False)
    assert caught.value.detail == "sent 2 rows, server reported 1"
    with pytest.raises(TrajectDbQueryError):
        client.insert_rows("t", [{"a": "x" * 6_100_000}], check_columns=False)
    with pytest.raises(ValueError):
        client.insert_rows("t; DROP TABLE t", [{"a": 1}])


def test_row_values_have_one_text_form(fake):
    fake.script = [Answer(body=b"OK 1\n")]
    row = {
        "t": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        "d": date(2026, 1, 2),
        "u": uuid.UUID(int=1),
        "n": Decimal("1.10"),
        "s": "é\ud800",
    }
    client = TrajectDbClient(fake.url)
    client.insert_rows("t", [row], check_columns=False)
    assert json.loads(fake.seen[0].body) == {
        "t": "2026-01-02 03:04:05.000000",
        "d": "2026-01-02",
        "u": "00000000-0000-0000-0000-000000000001",
        "n": "1.10",
        "s": "é?",
    }
    with pytest.raises(ValueError):
        client.insert_rows("t", [{"f": float("inf")}], check_columns=False)


# -- service, health, ids ----------------------------------------------------


def test_the_service_logs_a_fingerprint_and_no_sql(fake, monkeypatch):
    from tracer.services.trajectdb import query_service

    lines: list[tuple[str, dict]] = []

    class Log:
        def debug(self, event, **fields):
            lines.append((event, fields))

        warning = debug

    monkeypatch.setattr(query_service, "logger", Log())
    service = TrajectDbQueryService(TrajectDbClient(fake.url))
    sql = "SELECT * FROM spans WHERE id = 'customer-secret'"
    service.execute(sql, timeout_ms=1_000)
    fake.script = [Answer(400, b"near 'customer-secret'")]
    with pytest.raises(TrajectDbQueryError):
        service.execute(sql)
    assert [event for event, _ in lines] == [
        "trajectdb_query_completed",
        "trajectdb_query_failed",
    ]
    for _, fields in lines:
        assert fields["query_fingerprint"] == sql_fingerprint(sql).digest
        assert fields["query_tables"] == ["spans"]
        assert "customer-secret" not in repr(fields)


def test_health_states(fake):
    health = TrajectDbHealthClient(TrajectDbClient(fake.url))
    checked = health.check()
    assert (checked.status, checked.error_type) == ("healthy", None)
    assert checked.latency_ms is not None

    draining = Answer(503, b'{"status":"draining"}')
    fake.script = [
        lambda seen: draining if seen.path == "/readyz" else compact(),
    ]
    checked = health.check()
    assert (checked.status, checked.ready, checked.query_ok) == (
        "degraded",
        False,
        True,
    )

    refused = Answer(401, b"")
    fake.script = [lambda seen: refused if seen.path == "/" else compact()]
    checked = health.check()
    assert (checked.status, checked.alive) == ("unhealthy", True)
    assert checked.error_type == "TrajectDbPermissionError"

    down = TrajectDbHealthClient(TrajectDbClient(closed_port_url())).check()
    assert (down.status, down.error_type) == ("unhealthy", "TrajectDbConnectionError")


def test_mirror_health_states(fake):
    status = {
        "ready": True,
        "snapshot_complete": True,
        "lag_alert_active": False,
        "wal_lag_bytes": 10,
        "replication_lag_ms": 5,
    }
    mirror = PgMirrorHealthClient(f"{fake.url}/status")
    fake.script = [Answer(body=json.dumps(status).encode())]
    checked = mirror.check()
    assert (checked.status, checked.wal_lag_bytes) == ("healthy", 10)
    assert fake.seen[-1].path == "/status"
    for field_name, value in (
        ("ready", False),
        ("snapshot_complete", False),
        ("lag_alert_active", True),
    ):
        fake.script = [Answer(body=json.dumps({**status, field_name: value}).encode())]
        assert mirror.check().status == "degraded"
    fake.script = [Answer(body=b"# TYPE x gauge\n")]
    assert mirror.metrics().startswith("# TYPE")
    fake.script = [Answer(500)]
    assert mirror.check().status == "unhealthy"
    assert PgMirrorHealthClient("").check().status == "disabled"


def test_id_seeds_are_frozen():
    assert str(NS_ENDUSER) == "97daafcc-ae7b-5a44-a76b-c85e63059e1c"
    assert str(NS_SESSION) == "1c4977df-2af9-5330-b34f-7969ffdabf25"
    trace_id = deterministic_trace_id("p1", "call-1")
    assert trace_id == deterministic_trace_id("p1", "call-1")
    assert trace_id != deterministic_trace_id("p2", "call-1")
    span_id = deterministic_span_id("p1", trace_id, "turn-1")
    assert (len(trace_id), len(span_id)) == (32, 16)
    int(trace_id + span_id, 16)


def test_client_calls_are_traced_without_sql_text(fake, monkeypatch):
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    telemetry = pytest.importorskip("tfc.telemetry")
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    monkeypatch.setattr("tfc.telemetry.config.OTEL_ENABLED", True)
    client = telemetry.instrument_trajectdb_client(TrajectDbClient(fake.url))

    client.query("SELECT a FROM spans WHERE id = 'customer-secret'")
    fake.script = [Answer(400, b"near 'customer-secret'", BUSY.headers)]
    with pytest.raises(TrajectDbError):
        client.query("SELECT a FROM spans WHERE id = 'customer-secret'")
    fake.script = [Answer(body=b"OK 1\n")]
    client.insert_rows("t", [{"a": "customer-secret"}], check_columns=False)

    done, failed, inserted = exporter.get_finished_spans()
    assert done.name == "trajectdb.select"
    assert done.attributes["db.system"] == "trajectdb"
    assert done.attributes["db.sql.tables"] == ("spans",)
    assert done.attributes["db.rows_returned"] == 1
    assert failed.attributes["error.code"] == 202
    assert inserted.attributes["db.rows_affected"] == 1
    for span in (done, failed, inserted):
        assert "customer-secret" not in span.to_json()


def test_trajectdb_log_events_lose_sql_and_server_text():
    pytest.importorskip("tfc.logging")
    from tfc.logging.processors import redact_trajectdb_query_sql

    sql = "SELECT * FROM spans WHERE id = 'customer-secret'"
    server_text = "Code: 62. DB::Exception: near 'customer-secret'"
    event = {"event": "trajectdb_query_failed", "query": sql, "error": server_text}
    redacted = redact_trajectdb_query_sql(None, "warning", event)
    assert redacted == {
        "event": "trajectdb_query_failed",
        "query_fingerprint": sql_fingerprint(sql).digest,
        "query_tables": ["spans"],
        "query_kind": "SELECT",
        "error_code": 62,
    }
    other = {"event": "something_else", "query": "weather in Pune", "error": "x"}
    assert redact_trajectdb_query_sql(None, "info", dict(other)) == other


# -- settings ----------------------------------------------------------------


@pytest.fixture
def trajectdb_settings(fake, monkeypatch) -> Iterator[dict]:
    """``settings.TRAJECTDB`` for the client factory, with no keys set."""
    pytest.importorskip("tfc.telemetry")
    from django.conf import settings

    if not settings.configured:
        settings.configure()
    config: dict = {
        "TRAJECTDB_URL": fake.url,
        "TRAJECTDB_DATABASE": "default",
        "TRAJECTDB_CA_CERT": "",
        "TRAJECTDB_TIMEOUT_SECONDS": 30.0,
        "TRAJECTDB_CONNECT_TIMEOUT_SECONDS": 5.0,
        "TRAJECTDB_POOL_SIZE": 2,
        "TRAJECTDB_MAX_BATCH_BYTES": 100_000,
    }
    for role in ("", "READER_", "ADMIN_"):
        config[f"TRAJECTDB_{role}API_KEY"] = ""
        config[f"TRAJECTDB_{role}API_KEY_FILE"] = ""
    monkeypatch.setattr(settings, "TRAJECTDB", config, raising=False)
    client_module.close_trajectdb_clients()
    yield config
    client_module.close_trajectdb_clients()


def test_each_role_uses_its_own_key(fake, trajectdb_settings):
    trajectdb_settings.update(
        TRAJECTDB_API_KEY="app",
        TRAJECTDB_READER_API_KEY="reader",
        TRAJECTDB_ADMIN_API_KEY="admin",
    )
    get = client_module.get_trajectdb_client
    for role in ("app", "reader", "admin"):
        get(role).query("SELECT 1")
        assert fake.seen[-1].headers["authorization"] == f"Bearer {role}"
        assert get(role) is get(role)
    assert get("reader").read_only and not get("app").read_only
    # User SQL never runs under a service key.
    with pytest.raises(TrajectDbPermissionError):
        get("sql_workbench").query("SELECT 1")
    with pytest.raises(ValueError):
        get("superuser")


def test_one_key_or_none_is_enough(fake, trajectdb_settings):
    get = client_module.get_trajectdb_client
    get("sql_workbench").query("SELECT 1")
    assert "authorization" not in fake.seen[-1].headers
    client_module.close_trajectdb_clients()
    trajectdb_settings["TRAJECTDB_API_KEY"] = "only"
    for role in ("reader", "admin"):
        get(role).query("SELECT 1")
        assert fake.seen[-1].headers["authorization"] == "Bearer only"
    with pytest.raises(TrajectDbPermissionError):
        get("sql_workbench").query("SELECT 1")


def test_an_xdist_worker_gets_its_own_server_from_the_template():
    from tfc.settings.xdist_isolation import isolate_xdist_worker

    environ = {
        "PYTEST_XDIST_WORKER": "gw3",
        "TRAJECTDB_URL": "http://localhost:14318",
        "TRAJECTDB_DATABASE": "default",
    }
    isolate_xdist_worker(shared := dict(environ))
    assert shared["TRAJECTDB_URL"] == "http://localhost:14318"
    environ["FI_XDIST_TRAJECTDB_URL_TEMPLATE"] = "http://localhost:144{index:02}"
    isolate_xdist_worker(environ)
    assert environ["TRAJECTDB_URL"] == "http://localhost:14403"
    assert environ["TRAJECTDB_DATABASE"] == "default"


# -- live server -------------------------------------------------------------


@dataclass
class LiveServer:
    url: str
    process: subprocess.Popen


def _binary() -> str | None:
    configured = os.environ.get("TRAJECTDB_TEST_BINARY")
    return configured if configured else shutil.which("trajectdb")


def _start(
    directory: Path, *args: str, env: dict[str, str] | None = None
) -> LiveServer:
    url = closed_port_url()
    # The server also reads TRAJECTDB_* variables; keep the caller's out.
    clean = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    log = (directory / "server.log").open("wb")
    process = subprocess.Popen(
        [
            str(_binary()),
            "serve",
            "--data",
            str(directory / "data"),
            "--bind",
            url.removeprefix("http://"),
            *("--drain-secs", "0"),
            *args,
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        env={**clean, **(env or {}), "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
    )
    log.close()
    client = TrajectDbClient(url)
    for _ in range(150):
        try:
            client.readyz(timeout_seconds=1)
            return LiveServer(url, process)
        except TrajectDbError:
            time.sleep(0.1)
    _stop(process)
    raise RuntimeError((directory / "server.log").read_text()[-2_000:])


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@pytest.fixture(scope="module")
def live(tmp_path_factory) -> Iterator[TrajectDbClient]:
    if not _binary():
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    server = _start(tmp_path_factory.mktemp("tdb"))
    client = TrajectDbClient(server.url)
    yield client
    client.close()
    _stop(server.process)


SUPERUSER_KEY = "test-superuser-key-0001"


@pytest.fixture(scope="module")
def live_auth(tmp_path_factory) -> Iterator[str]:
    """URL of a server with keys, OIDC project tokens and a small memory limit."""
    if not _binary():
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    directory = tmp_path_factory.mktemp("tdb_auth")
    keys = directory / "keys"
    keys.write_text(f"{SUPERUSER_KEY}\nsvc_reader:test-reader-key-0001\n")
    server = _start(
        directory,
        *("--api-keys-file", str(keys)),
        *("--oidc-issuer", OIDC_ISSUER, "--oidc-audience", OIDC_AUDIENCE),
        *("--oidc-allowed-algs", "HS256", "--oidc-role-claim", "role"),
        *("--oidc-tenant-claim", "project_id", "--oidc-tenant-column", "project_id"),
        *("--max-query-memory-mb", "1"),
        env={"TRAJECTDB_OIDC_HS256_SECRET": HS256_SECRET},
    )
    admin = TrajectDbClient(server.url, credential=credential_from(SUPERUSER_KEY))
    admin.command(
        "CREATE TABLE tenant_rows (id String, project_id String)"
        " ENGINE = MergeTree ORDER BY id"
    )
    admin.insert_rows(
        "tenant_rows",
        [{"id": "1", "project_id": "p1"}, {"id": "2", "project_id": "p2"}],
    )
    admin.command("CREATE ROLE ro_sql_workbench")
    admin.command("GRANT SELECT ON tenant_rows TO ro_sql_workbench")
    yield server.url
    _stop(server.process)


def test_live_values_survive_both_parameter_paths(live, monkeypatch):
    sql = (
        "SELECT {s:String} AS s, {a:Array(String)} AS a, {n:Nullable(String)} AS n,"
        " {i:Int64} AS i, {f:Float64} AS f, {b:Bool} AS b, 'x' IN {a:Array(String)} AS c"
    )
    params = {"s": NASTY, "a": [NASTY, "x"], "n": None, "i": -5, "f": 1.5, "b": True}
    by_url = live.query(sql, params)
    monkeypatch.setattr(client_module, "_MAX_TARGET_BYTES", 0)
    inline = live.query(sql, params)
    expected = [(NASTY, [NASTY, "x"], None, -5, 1.5, True, True)]
    assert by_url.rows == expected
    assert inline.rows == expected
    python_style = live.query(
        "SELECT %(s)s AS s, 'x' IN %(t)s AS c", {"s": NASTY, "t": ("x",)}
    )
    assert python_style.rows == [(NASTY, True)]


def test_live_ten_thousand_ids_bind_in_one_statement(live):
    ids = [uuid.UUID(int=number).hex for number in range(10_000)]
    result = live.query(
        "SELECT length({ids:Array(String)}) AS n, {last:String} IN {ids:Array(String)} AS f",
        {"ids": ids, "last": ids[-1]},
    )
    assert result.rows == [(10_000, True)]


def test_live_types_without_rows_and_unknown_columns(live):
    empty = live.query("SELECT trace_id, latency_ms FROM spans LIMIT 0")
    assert empty.rows == []
    assert empty.column_types == ("String", "Float64")
    # Documented in the client: the server does not refuse this.
    assert live.query("SELECT no_such_column FROM spans").rows == []


def test_live_insert_chunks_replay_and_read_back(live):
    live.command(
        "CREATE TABLE IF NOT EXISTS chunked (id String, n UInt64, t DateTime64(6),"
        " tags Array(String)) ENGINE = MergeTree ORDER BY id"
    )
    small = TrajectDbClient(live._base_url, max_batch_bytes=4_000)
    when = datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC)
    rows = [
        {"id": f"{n:04}", "n": 2**64 - 1 if n == 0 else n, "t": when, "tags": [NASTY]}
        for n in range(200)
    ]
    assert small.insert_rows("chunked", rows, idempotency_key="load") == 200
    # A repeated call is answered from the receipts and stores nothing new.
    assert small.insert_rows("chunked", rows, idempotency_key="load") == 200
    stored = live.query("SELECT id, n, t, tags FROM chunked ORDER BY id LIMIT 1")
    assert stored.rows == [("0000", 2**64 - 1, "2026-01-02 03:04:05.000006", [NASTY])]
    assert live.query("SELECT count() FROM chunked").scalar() == 200
    found = live.query(
        "SELECT count() FROM chunked WHERE t >= {t:DateTime64(6)}", {"t": when}
    )
    assert found.scalar() == 200
    with pytest.raises(TrajectDbQueryError):
        small.insert_rows("chunked", [{"id": "x", "nope": 1}])


def test_live_a_keyed_command_runs_once(live):
    live.command(
        "CREATE TABLE IF NOT EXISTS keyed (id String) ENGINE = MergeTree ORDER BY id"
    )
    insert = "INSERT INTO keyed VALUES ('a')"
    for _ in range(2):
        live.command(insert, idempotency_key="once")
    assert live.query("SELECT count() FROM keyed").scalar() == 1
    live.command(insert, idempotency_key="again")
    live.command(insert)
    assert live.query("SELECT count() FROM keyed").scalar() == 3


def test_live_reads_cannot_write(live):
    for write in ("CREATE TABLE ro (id String) ENGINE = MergeTree ORDER BY id",):
        with pytest.raises(TrajectDbPermissionError):
            live.query(write)
        with pytest.raises(TrajectDbPermissionError):
            live.atql(write)


def test_live_errors_are_typed(live):
    for sql, code in (
        ("SELECT 1 +", 62),
        ("SELECT * FROM nope", 60),
        ("SELECT nofn(1)", 36),
    ):
        with pytest.raises(TrajectDbQueryError) as caught:
            live.query(sql)
        assert caught.value.code == code
    # A first word the server does not know counts as a write, not a typo.
    with pytest.raises(TrajectDbPermissionError):
        live.query("SELEC 1")


def test_live_spans_scores_otlp_and_atql(live):
    trace_id = deterministic_trace_id("p1", "live-1")
    span = {
        "trace_id": trace_id,
        "span_id": deterministic_span_id("p1", trace_id, "root"),
        "name": "root",
        "start_ns": 1_767_323_045_000_000_000,
        "end_ns": 1_767_323_046_000_000_000,
        "project_id": "p1",
    }
    assert live.ingest_spans([span]) == 1
    assert live.upsert_scores([{"trace_id": trace_id, "name": "q", "value": 0.5}]) == 1
    live.ingest_otlp(b'{"resourceSpans":[]}', content_type="application/json")
    tree = live.atql(f"SHOW TREE '{trace_id}'")
    assert "root" in tree.text
    assert tree.detail["span_count"] == 1
    assert live.atql("SELECT 1, 1").rows == [(1, 1)]
    assert "trace_id" in [c["name"] for c in live.autocomplete("trace")["columns"]]
    count = live.query(
        "SELECT count() FROM spans WHERE project_id = {p:String}", {"p": "p1"}
    )
    assert count.scalar() == 1


def test_live_a_timed_out_query_stops_on_the_server(live):
    live.command(
        "CREATE TABLE IF NOT EXISTS slow (id UInt64) ENGINE = MergeTree ORDER BY id"
    )
    live.insert_rows("slow", ({"id": n} for n in range(20_000)))
    sql = "SELECT sum(length(arrayFilter(x -> x % 7 = 3, range(20000)))) FROM slow"

    def running() -> list[str]:
        processes = live.query("SELECT query FROM system.processes", cancellable=False)
        return [text for (text,) in processes.rows if "arrayFilter" in text]

    started = time.monotonic()
    with pytest.raises(TrajectDbTimeoutError):
        live.query(sql, deadline=ReadDeadline.start(500))
    assert time.monotonic() - started < 1.5
    waited = time.monotonic()
    while running() and time.monotonic() - waited < 5:
        time.sleep(0.05)
    assert running() == []

    outcome: dict[str, BaseException] = {}

    def run() -> None:
        try:
            live.query(sql, query_id="to-kill")
        except TrajectDbError as error:
            outcome["error"] = error

    thread = threading.Thread(target=run)
    thread.start()
    while not running():
        time.sleep(0.02)
    assert live.kill_query("to-kill") is True
    thread.join(10)
    assert isinstance(outcome["error"], TrajectDbCancelledError)
    assert live.kill_query("to-kill") is False


def test_live_a_project_token_limits_rows_and_replaces_the_service_key(live_auth):
    client = TrajectDbClient(live_auth, credential=credential_from(SUPERUSER_KEY))
    everything = client.query("SELECT id FROM tenant_rows ORDER BY id")
    assert everything.rows == [("1",), ("2",)]
    for project, expected in (("p1", [("1",)]), ("p2", [("2",)]), ("p3", [])):
        token = mint_project_token(project, secret=HS256_SECRET)
        scoped = client.query("SELECT id FROM tenant_rows", auth_token=token)
        assert scoped.rows == expected
    wrong = mint_project_token("p1", secret="another-secret-0123456789abcdef0123")
    with pytest.raises(TrajectDbPermissionError):
        client.query("SELECT id FROM tenant_rows", auth_token=wrong)
    with pytest.raises(TrajectDbPermissionError):
        TrajectDbClient(live_auth).query("SELECT 1")


def test_live_memory_limit_and_a_key_that_cannot_kill(live_auth):
    admin = TrajectDbClient(live_auth, credential=credential_from(SUPERUSER_KEY))
    admin.command(
        "CREATE TABLE IF NOT EXISTS wide (s String) ENGINE = MergeTree ORDER BY s"
    )
    admin.insert_rows("wide", ({"s": f"{n}" * 20} for n in range(20_000)))
    with pytest.raises(TrajectDbRateLimitError) as caught:
        admin.query("SELECT s, count() AS c FROM wide GROUP BY s ORDER BY s")
    assert caught.value.error_class == "resource_exhausted"
    assert is_read_budget_error(caught.value)

    reader_key = credential_from("test-reader-key-0001")
    reader = TrajectDbClient(live_auth, credential=reader_key, read_only=True)
    assert not reader._can_kill()
    assert reader.query("SELECT count() FROM tenant_rows").scalar() == 2


def test_live_deployment_counts(live, monkeypatch):
    from tfc.deployment_telemetry import ch_counts

    monkeypatch.setattr(
        ch_counts, "TrajectDbQueryService", lambda: TrajectDbQueryService(live)
    )
    start = datetime(2025, 5, 1, 10, tzinfo=UTC)
    end = start + timedelta(hours=1)

    def span(trace: str, name: str, moment: datetime, project: str) -> dict:
        trace_id = deterministic_trace_id("counts", trace)
        start_ns = int(moment.timestamp()) * 10**9 + moment.microsecond * 1000
        return {
            "trace_id": trace_id,
            "span_id": deterministic_span_id("counts", trace_id, name),
            "name": name,
            "start_ns": start_ns,
            "end_ns": start_ns + 1,
            "project_id": project,
        }

    inside = start + timedelta(minutes=5)
    live.ingest_spans(
        [
            span("a", "root", start, "count-1"),
            span("a", "child", inside, "count-1"),
            span("b", "root", inside, "count-2"),
            span("b", "root", inside, "count-2"),  # written twice: one span
            span("gone", "root", inside, "count-3"),
            span("late", "root", end, "count-4"),
            span("early", "root", start - timedelta(microseconds=1), "count-4"),
        ]
    )
    live.command(f"PURGE TRACE '{deterministic_trace_id('counts', 'gone')}'")
    assert ch_counts.count_spans(start, end) == 3
    assert ch_counts.count_traces(start, end) == 2
    assert sorted(ch_counts.ingesting_project_ids(start, end)) == ["count-1", "count-2"]
    assert ch_counts.count_spans(end + timedelta(days=9), end + timedelta(days=10)) == 0
    with pytest.raises(ValueError):
        ch_counts.count_spans(datetime(2025, 5, 1), end)


def test_live_health(live):
    assert TrajectDbHealthClient(live).check().status == "healthy"
    live.ping()
    assert "trajectdb_spans_total" in live.metrics()
