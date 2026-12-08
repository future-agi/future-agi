"""Bounded reads of files the code in a hosted sandbox can write."""

from __future__ import annotations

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
    read_file_head,
    read_file_tail,
    read_last_line_with,
)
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

    assert {(read.kind, read.count) for read in reads} == {("head", 1025)}
    # Logged once for the sandbox and path, and never with what the file holds.
    [over] = [one for one in logs if one["event"] == "sandbox_file_over_limit"]
    assert (over["sandbox_id"], over["path"], over["max_bytes"]) == (
        "sandbox-large",
        PATH,
        1024,
    )
    assert set(over) <= {"event", "log_level", "sandbox_id", "path", "max_bytes"}


def test_a_tail_read_returns_only_the_end_of_the_file():
    body = b"".join(f"line-{n}\n".encode() for n in range(1000))

    tail = read_file_tail(_sandbox({PATH: body}), PATH, 100, timeout=5)

    assert tail == body[-100:]


def test_the_last_matching_line_is_found_anywhere_in_the_file():
    body = b'{"type": "started", "n": 1}\n' + b'{"type": "turn"}\n' * 5000

    line = read_last_line_with(_sandbox({PATH: body}), PATH, "started", 64, timeout=5)

    assert line == b'{"type": "started", "n": 1}\n'
    absent = read_last_line_with(_sandbox({PATH: body}), PATH, "missing", 64, timeout=5)
    assert absent == b""
