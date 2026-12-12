import threading
import time
from types import SimpleNamespace

import pytest

from simulate.services.hosted_harness_gateway import HostedHarnessGateway

# Longer than the window below, so only the deadline can end a stalled read early.
PROVIDER_TIMEOUT = 20.0


def _gateway(download):
    def packed(*_args, **_kwargs):
        return SimpleNamespace(exit_code=0)

    sandbox = SimpleNamespace(
        process=SimpleNamespace(exec=packed),
        fs=SimpleNamespace(download_file_stream=download),
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = SimpleNamespace(get=lambda *_args, **_kwargs: sandbox)
    return gateway


def test_a_read_that_stalls_between_chunks_ends_at_the_window():
    release = threading.Event()
    closed = threading.Event()

    def download(_path, timeout=None):
        try:
            # A gzip header, then the provider's read stalls until its own timeout.
            yield b"\x1f\x8b"
            release.wait(PROVIDER_TIMEOUT)
        finally:
            closed.set()

    attempt = SimpleNamespace(
        provider_ref="sandbox-1", job=SimpleNamespace(max_artifact_bytes=1024)
    )
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="recovery window ended"):
            _gateway(download)._recover_offline_delivery(attempt, within=2)
        elapsed = time.monotonic() - started
    finally:
        release.set()

    assert elapsed < PROVIDER_TIMEOUT / 2
    # The abandoned stream is closed by the thread that was running it.
    assert closed.wait(5)
