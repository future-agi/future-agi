"""relay_buffered stops reading an oversized sandbox answer at the size limit."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from simulate.services import rl_sessions
from simulate.services.hosted_harness import HostedHarnessError

LIMIT = 100
CHUNK = b"x" * 40


class _Upstream:
    def __init__(self, chunks, headers=None):
        self.status_code = 200
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self._chunks = chunks
        self.yielded = 0
        self.closed = False

    def iter_content(self, chunk_size=None):
        for chunk in self._chunks:
            self.yielded += 1
            yield chunk

    def close(self):
        self.closed = True


def _endless():
    while True:
        yield CHUNK


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.setattr(rl_sessions, "MAX_RESPONSE_BYTES", LIMIT)

    def install(upstream):
        monkeypatch.setattr(
            rl_sessions, "_send_upstream", lambda *a, **k: (upstream, b"", False)
        )

    return install


def _call():
    return rl_sessions.relay_buffered(SimpleNamespace(), "POST", "rl/x", b"{}")


def test_an_endless_answer_is_cut_just_past_the_limit(serve):
    upstream = _Upstream(_endless())
    serve(upstream)

    with pytest.raises(HostedHarnessError) as raised:
        _call()

    assert raised.value.code == "response_too_large"
    # 40-byte chunks: the third one passes 100 bytes, and nothing is read after it.
    assert upstream.yielded == 3
    assert upstream.closed


def test_a_declared_oversized_length_is_refused_without_reading(serve):
    upstream = _Upstream(_endless(), {"Content-Length": str(LIMIT + 1)})
    serve(upstream)

    with pytest.raises(HostedHarnessError) as raised:
        _call()

    assert raised.value.code == "response_too_large"
    assert upstream.yielded == 0
    assert upstream.closed


def test_a_small_answer_is_returned_whole(serve):
    upstream = _Upstream([b'{"a":', b"1}"], {"Content-Length": "7"})
    serve(upstream)

    assert _call() == (200, b'{"a":1}', "application/json")
    assert upstream.closed


def test_an_answer_at_the_limit_is_returned(serve):
    upstream = _Upstream([b"y" * 60, b"z" * 40])
    serve(upstream)

    status, content, _ = _call()

    assert (status, len(content)) == (200, LIMIT)
    assert upstream.closed


# --- a real sandbox answer on the wire ---------------------------------------------------
# A 503/504 JSON answer without X-ORS-Server is pre-read to tell ALK's errors from the
# provider edge's; those bytes must start the relayed answer, not be lost.


def _json_body(size):
    return json.dumps({"error": "busy", "pad": "p" * size}).encode()


@pytest.fixture
def sandbox(monkeypatch):
    answer = {}

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"  # close-delimited: no Content-Length needed

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(answer["status"])
            self.send_header("Content-Type", "application/json")
            if answer["length"]:
                self.send_header("Content-Length", str(len(answer["body"])))
            self.end_headers()
            self.wfile.write(answer["body"])

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    preview = SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", headers={})
    monkeypatch.setattr(rl_sessions, "_preview", lambda ref: preview)
    monkeypatch.setattr(rl_sessions, "_sandbox_gone", lambda *a, **k: False)

    def answer_with(status, body, *, length=True):
        answer.update(status=status, body=body, length=length)

    yield answer_with
    server.shutdown()
    server.server_close()


def _session():
    return SimpleNamespace(
        id="s-1", provider_ref="ref-1", sandbox_session_id="sb-1", bearer=lambda: "t"
    )


@pytest.mark.parametrize("status", [503, 504])
def test_a_pre_read_json_error_answer_is_relayed_whole(sandbox, status):
    body = _json_body(100)
    sandbox(status, body)

    assert rl_sessions.relay_buffered(_session(), "POST", "rl/x", b"{}") == (
        status,
        body,
        "application/json",
    )


@pytest.mark.parametrize("status", [503, 504])
def test_a_json_error_answer_past_the_pre_read_cap_is_not_truncated(sandbox, status):
    # No Content-Length, so the pre-read takes 64 KiB and more before it gives up.
    body = _json_body(200 * 1024)
    sandbox(status, body, length=False)

    assert rl_sessions.relay_buffered(_session(), "POST", "rl/x", b"{}") == (
        status,
        body,
        "application/json",
    )


def test_an_oversized_pre_read_alone_is_refused(sandbox, monkeypatch):
    monkeypatch.setattr(rl_sessions, "MAX_RESPONSE_BYTES", 1024)
    sandbox(503, _json_body(4096), length=False)

    with pytest.raises(HostedHarnessError) as raised:
        rl_sessions.relay_buffered(_session(), "POST", "rl/x", b"{}")

    assert raised.value.code == "response_too_large"
