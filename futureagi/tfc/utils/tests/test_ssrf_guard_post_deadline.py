"""``guarded_post`` bounds the whole request, not only each socket read.

A per-read timeout alone lets an endpoint that sends one byte just inside
it keep the call (and the worker running it) open for as long as it likes.
As production does (public f520761f, ``model_hub.services.custom_endpoint``:
a monotonic deadline checked after every read, 60 s), the guard gives every
call one deadline: 60 s, or the caller's own ``timeout`` when that is
larger (Run Prompt and the custom-model judge pass 300 s). Past it the call
fails with GuardedRequestError("timeout"), which every caller already turns
into its generic "did not answer in time" error.

The first tests run the guard's real read loop against a fake transport and
a fake clock (``ssrf_guard.time`` only; nothing else in the process sees
it). The loopback tests at the end use real servers on 127.0.0.1 that
trickle their answer, with the default deadline shortened so they run in
seconds.
"""

import datetime as dt
import ipaddress
import socket
import ssl
import threading
import time
import types

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from django.test import override_settings

from tfc.utils import ssrf_guard
from tfc.utils.tests.guarded_post_fakes import (
    COMPLETION_BODY,
    JSON_HEADERS,
    FakeResolver,
    FakeTransport,
)
from tfc.utils.tests.loopback_endpoints import clear_proxy_env

PUBLIC_IP = "93.184.216.34"
URL = "http://public-model.example/v1/chat/completions"
PAYLOAD = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
DENY_ENV = "CUSTOM_MODEL_DENY_PRIVATE_ENDPOINTS"
# Time a real loopback call may take past its deadline (thread start-up,
# a loaded CI host); far below the seconds the trickling servers run for.
SLACK_SECONDS = 1.5


@pytest.fixture(autouse=True)
def _environment(monkeypatch):
    # guarded_post honours HTTP(S)_PROXY; each test sets the proxy itself.
    clear_proxy_env(monkeypatch)
    monkeypatch.delenv(DENY_ENV, raising=False)
    with override_settings(CLOUD_DEPLOYMENT=""):
        yield


@pytest.fixture
def resolver(monkeypatch):
    resolver = FakeResolver().install(monkeypatch)
    resolver.add("public-model.example", PUBLIC_IP)
    resolver.add("local-model.internal", "127.0.0.1")
    return resolver


@pytest.fixture
def transport(monkeypatch):
    return FakeTransport().install(monkeypatch)


class FakeClock:
    """Stands in for the ``time`` module inside ``ssrf_guard`` only."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = FakeClock()
    fake_time = types.SimpleNamespace(
        **{name: getattr(time, name) for name in dir(time) if not name.startswith("_")}
    )
    fake_time.monotonic = clock.monotonic
    monkeypatch.setattr(ssrf_guard, "time", fake_time)
    return clock


class SlowResponse:
    """A 200 whose body arrives one small piece per read, each read taking
    ``seconds_per_read`` on the fake clock: what a trickling server looks
    like to the read loop. Serves ``read1`` and ``stream`` alike."""

    def __init__(self, clock, pieces, seconds_per_read):
        self.status = 200
        self.headers = ssrf_guard.urllib3.HTTPHeaderDict(JSON_HEADERS)
        self._clock = clock
        self._pieces = list(pieces)
        self._seconds = seconds_per_read
        self.reads = 0

    def read1(self, amt=None, decode_content=None):
        self._clock.advance(self._seconds)
        if not self._pieces:
            return b""
        self.reads += 1
        return self._pieces.pop(0)

    def stream(self, amt=65536, decode_content=None):
        while True:
            chunk = self.read1(amt)
            if not chunk:
                return
            yield chunk

    def release_conn(self):
        pass

    def drain_conn(self):
        pass


def _pieces(count):
    return [b"x"] * count


# --- the deadline, on the fake clock -------------------------------------


def test_a_trickled_body_past_the_default_total_times_out(resolver, transport, clock):
    # model_hub's validation call passes timeout=30: each read is well
    # inside it, but the body takes 100 s in all.
    response = SlowResponse(clock, _pieces(10), seconds_per_read=10)
    transport.respond(response)
    start = clock.now
    with pytest.raises(ssrf_guard.GuardedRequestError) as excinfo:
        ssrf_guard.guarded_post(URL, json=PAYLOAD, timeout=30)
    assert excinfo.value.category == "timeout"
    assert str(excinfo.value) == ssrf_guard.ENDPOINT_ERROR_MESSAGES["timeout"]
    # Stopped at the first read that ended past 60 s, not at the end.
    assert clock.now - start <= 60 + 10
    assert response.reads < 10


def test_the_default_total_is_productions_60_seconds(resolver, transport, clock):
    # Four pieces and the end of the body, 10 s each: 50 s in all, more
    # than a 30 s caller's per-read timeout and inside 60 s.
    response = SlowResponse(clock, _pieces(4), seconds_per_read=10)
    transport.respond(response)
    result = ssrf_guard.guarded_post(URL, json=PAYLOAD, timeout=30)
    assert result.status_code == 200
    assert result.content == b"xxxx"

    transport.respond(SlowResponse(clock, _pieces(7), seconds_per_read=10))
    with pytest.raises(ssrf_guard.GuardedRequestError) as excinfo:
        ssrf_guard.guarded_post(URL, json=PAYLOAD, timeout=30)
    assert excinfo.value.category == "timeout"


def test_a_larger_caller_timeout_is_kept_as_the_total(resolver, transport, clock):
    # Run Prompt and the custom-model judge pass 300 s.
    response = SlowResponse(clock, _pieces(25), seconds_per_read=10)
    transport.respond(response)
    result = ssrf_guard.guarded_post(URL, json=PAYLOAD, timeout=300)
    assert result.status_code == 200
    assert len(result.content) == 25

    transport.respond(SlowResponse(clock, _pieces(40), seconds_per_read=10))
    start = clock.now
    with pytest.raises(ssrf_guard.GuardedRequestError) as excinfo:
        ssrf_guard.guarded_post(URL, json=PAYLOAD, timeout=300)
    assert excinfo.value.category == "timeout"
    assert 300 <= clock.now - start <= 300 + 10


def test_the_connection_is_opened_with_the_total_deadline(resolver, transport, clock):
    ssrf_guard.guarded_post(URL, json=PAYLOAD, timeout=30)
    (pool,) = transport.pools
    pool_timeout = pool["timeout"]
    # No single wait outlasts the deadline, and connecting keeps the
    # existing connect cap.
    assert pool_timeout.total == pytest.approx(60)
    assert pool_timeout.connect_timeout <= 30


def test_a_fast_answer_is_unchanged(resolver, transport, clock):
    result = ssrf_guard.guarded_post(URL, json=PAYLOAD, timeout=30)
    assert result.status_code == 200
    assert result.content == COMPLETION_BODY


def test_the_body_cap_still_applies_within_the_deadline(resolver, transport, clock):
    transport.respond(SlowResponse(clock, [b"x" * 64] * 4, seconds_per_read=1))
    with pytest.raises(ssrf_guard.GuardedRequestError) as excinfo:
        ssrf_guard.guarded_post(URL, json=PAYLOAD, timeout=30, max_bytes=100)
    assert excinfo.value.category == "too_large"


# --- real trickling servers on 127.0.0.1 ---------------------------------


class TrickleServer:
    """A raw HTTP server on 127.0.0.1: reads one request, sends ``head``,
    then each piece of ``pieces`` ``gap`` seconds apart (a server that is
    never silent long enough for a per-read timeout to fire). ``tls`` (a
    server SSLContext) makes it an https server."""

    def __init__(self, head, pieces, gap, tls=None):
        self.tls = tls
        self.head = head
        self.pieces = list(pieces)
        self.gap = gap
        self.requests = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (TimeoutError, OSError):
                continue
            if self.tls is not None:
                conn.settimeout(5)
                try:
                    conn = self.tls.wrap_socket(conn, server_side=True)
                except (ssl.SSLError, OSError):
                    conn.close()
                    continue
            with conn:
                self._answer(conn)

    def _answer(self, conn):
        conn.settimeout(5)
        data = b""
        try:
            while b"\r\n\r\n" not in data:
                more = conn.recv(65536)
                if not more:
                    return
                data += more
            self.requests.append(data.split(b"\r\n", 1)[0])
            conn.sendall(self.head)
            for piece in self.pieces:
                if self._stop.wait(self.gap):
                    return
                conn.sendall(piece)
        except OSError:
            # The guard hung up: what a timed-out call should do.
            return

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)
        self._sock.close()


def _length_delimited(count):
    head = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        b"Content-Length: " + str(count).encode() + b"\r\nConnection: close\r\n\r\n"
    )
    return head, [b"x"] * count


def _chunked(count):
    # Each chunk's size line and data arrive a byte at a time, so a single
    # read of the decoded body spans several socket reads.
    head = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
    )
    pieces = []
    for _ in range(count):
        pieces.extend([b"1", b"\r", b"\n", b"x", b"\r", b"\n"])
    pieces.extend([b"0\r\n\r\n"])
    return head, pieces


@pytest.fixture
def short_total(monkeypatch):
    """Shorten the default total (60 s) so a trickle outlasts it quickly;
    the callers' ``timeout`` stays below it so the default applies."""
    monkeypatch.setattr(ssrf_guard, "_MODEL_ENDPOINT_TOTAL_TIMEOUT", 1.0, raising=False)
    return 1.0


def _timed_post(url, **kwargs):
    started = time.monotonic()
    try:
        return (
            ssrf_guard.guarded_post(url, json=PAYLOAD, **kwargs),
            None,
            (time.monotonic() - started),
        )
    except ssrf_guard.GuardedRequestError as exc:
        return None, exc, time.monotonic() - started


@pytest.mark.parametrize(
    "shape", [_length_delimited(40), _chunked(10)], ids=["content-length", "chunked"]
)
def test_loopback_trickled_body_times_out_at_the_deadline(resolver, short_total, shape):
    head, pieces = shape
    # 40 (chunked: 61) pieces 0.1 s apart is 4 s (6 s); each read is far
    # inside the 0.5 s per-read timeout, the whole is far past the 1 s total.
    with TrickleServer(head, pieces, gap=0.1) as server:
        response, error, elapsed = _timed_post(
            f"http://local-model.internal:{server.port}/v1/chat/completions",
            timeout=0.5,
        )
    assert response is None, "a trickled body must not outlast the deadline"
    assert error.category == "timeout"
    assert elapsed < short_total + SLACK_SECONDS
    assert len(server.requests) == 1


def test_loopback_caller_timeout_larger_than_the_default_is_the_total(
    resolver, short_total
):
    head, pieces = _length_delimited(40)
    with TrickleServer(head, pieces, gap=0.1) as server:
        response, error, elapsed = _timed_post(
            f"http://local-model.internal:{server.port}/v1/chat/completions",
            timeout=2.0,
        )
    assert response is None
    assert error.category == "timeout"
    # The caller's 2 s, not the 1 s default and not the 4 s trickle.
    assert 2.0 - 0.2 <= elapsed < 2.0 + SLACK_SECONDS


def test_loopback_fast_answer_inside_the_deadline_succeeds(resolver, short_total):
    body = COMPLETION_BODY
    head = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n"
    )
    with TrickleServer(head, [body], gap=0.05) as server:
        response, error, _elapsed = _timed_post(
            f"http://local-model.internal:{server.port}/v1/chat/completions",
            timeout=0.5,
        )
    assert error is None
    assert response.status_code == 200
    assert response.content == body


def test_loopback_trickle_through_the_env_proxy_times_out(
    resolver, short_total, monkeypatch
):
    # Behind the operator's proxy the proxy answers for the endpoint; the
    # same deadline applies to what it sends back.
    head, pieces = _length_delimited(40)
    with TrickleServer(head, pieces, gap=0.1) as proxy:
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.port}")
        response, error, elapsed = _timed_post(URL, timeout=0.5)
    assert response is None
    assert error.category == "timeout"
    assert elapsed < short_total + SLACK_SECONDS
    assert proxy.requests == [
        b"POST http://public-model.example/v1/chat/completions HTTP/1.1"
    ]


# --- one wait that spans many socket reads -------------------------------
#
# Each case below is one blocking read in http.client that is fed a byte at
# a time: the status line and headers, a chunk-size line with an extension,
# chunked trailers. A check after each read cannot stop these; the deadline
# shuts the socket down under them. ``Connection: close`` matters: on such a
# response http.client lets go of the connection's socket before the body
# is read.


def _trickled(text):
    return [bytes([byte]) for byte in text]


def _head_trickle():
    # Header lines a byte at a time: one getresponse() that takes 4 s.
    lines = b"".join(b"X-Slow-%d: v\r\n" % n for n in range(5))
    return b"HTTP/1.1 200 OK\r\n", _trickled(lines + b"Content-Length: 0\r\n\r\n")


def _chunk_extension_trickle(close):
    head = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        b"Transfer-Encoding: chunked\r\n"
        + (b"Connection: close\r\n" if close else b"")
        + b"\r\n"
    )
    return head, _trickled(b"1;ext=" + b"a" * 60 + b"\r\nx\r\n0\r\n\r\n")


def _trailer_trickle():
    head = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n1\r\nx\r\n0\r\n"
    )
    trailers = b"".join(b"X-T-%d: v\r\n" % n for n in range(9))
    return head, _trickled(trailers + b"\r\n")


@pytest.mark.parametrize(
    "shape",
    [
        _head_trickle(),
        _chunk_extension_trickle(close=True),
        _chunk_extension_trickle(close=False),
        _trailer_trickle(),
    ],
    ids=["head", "chunk-extension-close", "chunk-extension-keep-alive", "trailers"],
)
def test_loopback_one_long_read_is_cut_at_the_deadline(resolver, short_total, shape):
    head, pieces = shape
    with TrickleServer(head, pieces, gap=0.05) as server:
        response, error, elapsed = _timed_post(
            f"http://local-model.internal:{server.port}/v1/chat/completions",
            timeout=0.5,
        )
    assert response is None, "a trickled answer must not outlast the deadline"
    assert error.category == "timeout"
    assert elapsed < short_total + SLACK_SECONDS


@pytest.fixture
def endpoint_tls(tmp_path, monkeypatch):
    """A throwaway CA the guard trusts (REQUESTS_CA_BUNDLE, as for a
    self-hosted model behind a private CA) and a server context for
    ``local-model.internal`` signed by it."""
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "deadline test CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "local-model.internal")])
        )
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("local-model.internal"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_path, cert_path, key_path = (
        tmp_path / name for name in ("ca.pem", "server.pem", "server.key")
    )
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(ca_path))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context


@pytest.mark.parametrize(
    "shape",
    [_length_delimited(40), _chunk_extension_trickle(close=True)],
    ids=["content-length", "chunk-extension-close"],
)
def test_loopback_https_trickled_body_times_out_at_the_deadline(
    resolver, short_total, endpoint_tls, shape
):
    head, pieces = shape
    with TrickleServer(head, pieces, gap=0.05, tls=endpoint_tls) as server:
        response, error, elapsed = _timed_post(
            f"https://local-model.internal:{server.port}/v1/chat/completions",
            timeout=0.5,
        )
    assert response is None
    assert error.category == "timeout"
    assert elapsed < short_total + SLACK_SECONDS


def test_loopback_https_fast_answer_still_verifies_and_succeeds(
    resolver, short_total, endpoint_tls
):
    body = COMPLETION_BODY
    head = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n"
    )
    with TrickleServer(head, [body], gap=0.05, tls=endpoint_tls) as server:
        response, error, _elapsed = _timed_post(
            f"https://local-model.internal:{server.port}/v1/chat/completions",
            timeout=0.5,
        )
    assert error is None
    assert response.content == body


@pytest.mark.parametrize("proxy_scheme", ["http", "https"])
def test_loopback_trickled_proxy_connect_answer_times_out(
    resolver, short_total, endpoint_tls, monkeypatch, proxy_scheme
):
    # An https endpoint behind the operator's proxy: the proxy's answer to
    # CONNECT is read header line by header line, before the endpoint's TLS;
    # through an https:// proxy it is read through the TLS connection to the
    # proxy, as the endpoint's own TLS handshake then is.
    lines = b"".join(b"X-Proxy-%d: v\r\n" % n for n in range(6))
    with TrickleServer(
        b"HTTP/1.1 200 Connection established\r\n",
        _trickled(lines + b"\r\n"),
        gap=0.05,
        tls=endpoint_tls if proxy_scheme == "https" else None,
    ) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", f"{proxy_scheme}://127.0.0.1:{proxy.port}")
        response, error, elapsed = _timed_post(
            "https://public-model.example/v1/chat/completions", timeout=0.5
        )
    assert response is None
    assert error.category == "timeout"
    assert elapsed < short_total + SLACK_SECONDS
    assert proxy.requests == [b"CONNECT public-model.example:443 HTTP/1.1"]
