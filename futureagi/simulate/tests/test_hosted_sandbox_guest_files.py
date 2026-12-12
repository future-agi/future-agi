"""Bounded reads of files the code in a hosted sandbox can write."""

from __future__ import annotations

import io
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from simulate.services.hosted_sandbox import (
    SandboxFileNotFoundError,
    SandboxFileTooLargeError,
    SandboxNotFoundError,
    SandboxProviderError,
    guest_files,
    read_event_window,
    read_file_head,
)
from simulate.services.hosted_sandbox.event_window import event_window
from simulate.tests.e2b_commands import E2BBackedSandbox
from simulate.tests.sandbox_reads import Oversized, reading_exec

PATH = "/work/usage.json"


def _sandbox(files, *, sandbox_id="sandbox-1", reads=None):
    """A sandbox whose shell runs through the real E2B adapter."""
    fake = SimpleNamespace(
        id=sandbox_id,
        fs=SimpleNamespace(),
        process=SimpleNamespace(exec=reading_exec(files, reads=reads)),
    )
    return E2BBackedSandbox(fake)


def test_a_file_comes_back_byte_for_byte():
    # Line breaks of every kind survive the trip through the text of an exec result.
    note = "one" + chr(0x2028) + "two"
    body = ('{"note": "' + note + '"}\r\n\n').encode()

    assert read_file_head(_sandbox({PATH: body}), PATH, 1024, timeout=5) == body


def test_a_file_at_the_limit_is_read_whole():
    body = b"x" * 64

    assert read_file_head(_sandbox({PATH: body}), PATH, 64, timeout=5) == body


def test_a_missing_file_is_not_a_missing_sandbox():
    with pytest.raises(SandboxFileNotFoundError) as missing:
        read_file_head(_sandbox({}), PATH, 1024, timeout=5)

    assert not isinstance(missing.value, SandboxNotFoundError)


def test_a_path_that_is_not_a_readable_file_is_unreadable():
    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=lambda command, **kwargs: SimpleNamespace(exit_code=45, result="")
        )
    )

    with pytest.raises(SandboxProviderError) as unreadable:
        read_file_head(sandbox, PATH, 1024, timeout=5)

    assert not isinstance(unreadable.value, SandboxFileNotFoundError)


def test_a_larger_file_is_refused_after_one_byte_past_the_limit(monkeypatch):
    monkeypatch.setattr(guest_files, "_reported", OrderedDict())
    reads = []
    sandbox = _sandbox(
        {PATH: Oversized(200 * 1024 * 1024)}, sandbox_id="sandbox-large", reads=reads
    )

    with capture_logs() as logs:
        for _ in range(3):
            with pytest.raises(SandboxFileTooLargeError):
                read_file_head(sandbox, PATH, 1024, timeout=5)

    assert [(read.kind, read.path, read.count) for read in reads] == [
        ("head", PATH, 1025)
    ] * 3
    # Logged once for the sandbox and path, and never with what the file holds.
    [over] = [one for one in logs if one["event"] == "sandbox_file_over_limit"]
    assert (over["sandbox_id"], over["path"], over["max_bytes"]) == (
        "sandbox-large",
        PATH,
        1024,
    )
    assert set(over) <= {"event", "log_level", "sandbox_id", "path", "max_bytes"}


@pytest.mark.parametrize("limit", [8, 9, 16])
def test_one_event_scan_returns_the_last_stage_and_whole_trailing_lines(limit):
    stage = b'{"type":"harness.stage.started"}'
    body = stage + b"\n" + b"x" * 4096 + b"\n" + b"1234567\n" * 2
    expected = stage, b"1234567\n" * (limit // 8)

    assert event_window(io.BytesIO(body), limit, 64) == expected
    reads = []
    assert (
        read_event_window(
            _sandbox({PATH: body}, reads=reads), PATH, limit, 64, timeout=5
        )
        == expected
    )
    assert [(r.kind, r.path, r.count) for r in reads] == [("events", PATH, limit)]


def test_an_archive_stops_and_closes_at_the_first_chunk_over_budget():
    closed = []

    def chunks(path, timeout):
        assert (path, timeout) == (PATH, 5)
        try:
            yield b"1234"
            yield b"5"
            pytest.fail("read past the archive limit")
        finally:
            closed.append(True)

    sandbox = SimpleNamespace(fs=SimpleNamespace(download_file_stream=chunks))
    with pytest.raises(SandboxFileTooLargeError):
        guest_files.read_archive_bytes(sandbox, PATH, 4, timeout=5)
    assert closed == [True]
