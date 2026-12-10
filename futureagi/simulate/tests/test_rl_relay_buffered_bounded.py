"""relay_buffered stops reading an oversized sandbox answer at the size limit."""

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
        monkeypatch.setattr(rl_sessions, "_upstream", lambda *a, **k: upstream)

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
