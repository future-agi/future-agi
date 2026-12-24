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


def test_capped_file_head_pins_system_path_and_gates_base64_on_limit():
    seen = []

    def fake_exec(command, **kwargs):
        seen.append(command)
        return SimpleNamespace(exit_code=0, result="65\n")

    sandbox = SimpleNamespace(process=SimpleNamespace(exec=fake_exec))
    assert guest_files.capped_file_head(sandbox, PATH, timeout=5, limit=64) is None
    assert len(seen) == 1
    assert seen[0].startswith(guest_files._SYSTEM_PATH + "; ")
    assert 'if [ "$n" -le 64 ]; then base64 <"$t";' in seen[0]


def test_read_event_window_pins_system_path():
    seen = []
    payload = b'{"type":"harness.stage.started"}\nline\n'
    import base64 as _b64

    def fake_exec(command, **kwargs):
        seen.append(command)
        return SimpleNamespace(exit_code=0, result=_b64.b64encode(payload).decode())

    sandbox = SimpleNamespace(process=SimpleNamespace(exec=fake_exec))
    stage, tail = read_event_window(sandbox, PATH, 64, 64, timeout=5)
    assert stage == b'{"type":"harness.stage.started"}'
    assert tail == b"line\n"
    assert seen[0].startswith(guest_files._SYSTEM_PATH + "; ")


def test_read_archive_to_spool_spills_to_disk_and_closes_on_limit():
    closed = []

    def chunks(path, timeout):
        try:
            yield b"abcd"
            yield b"efgh"
        finally:
            closed.append(True)

    sandbox = SimpleNamespace(fs=SimpleNamespace(download_file_stream=chunks))
    with guest_files.read_archive_to_spool(
        sandbox, PATH, limit=16, timeout=5, max_memory=4
    ) as spool:
        assert getattr(spool, "_rolled", False) is True
        assert spool.read() == b"abcdefgh"
    assert closed == [True]

    closed.clear()
    with pytest.raises(SandboxFileTooLargeError):
        with guest_files.read_archive_to_spool(
            sandbox, PATH, limit=6, timeout=5, max_memory=4
        ):
            pass
    assert closed == [True]


def test_daytona_download_file_stream_fallback_enforces_byte_cap():
    from simulate.services.hosted_sandbox.daytona import DaytonaSandbox

    def fake_download_file(path, *, local_path=None, timeout=None):
        assert path == PATH
        assert local_path is not None
        with open(local_path, "wb") as handle:
            handle.write(b"x" * (128 * 1024))

    raw = SimpleNamespace(
        id="daytona-1",
        fs=SimpleNamespace(download_file=fake_download_file),
        process=SimpleNamespace(),
    )
    sandbox = DaytonaSandbox(raw)
    with pytest.raises(SandboxFileTooLargeError):
        guest_files.read_archive_bytes(sandbox, PATH, limit=64 * 1024, timeout=5)
    assert guest_files.read_archive_bytes(
        sandbox, PATH, limit=128 * 1024, timeout=5
    ) == (b"x" * (128 * 1024))


def test_read_confined_file_head_blocks_leaf_and_intermediate_symlinks(tmp_path):
    import subprocess
    import sys

    from simulate.services.hosted_sandbox import (
        SandboxFileNotFoundError,
        SandboxFileTooLargeError,
        SandboxUnsafePathError,
        read_confined_file_head,
    )
    from simulate.services.hosted_sandbox.confined_file_read import (
        UnsafeConfinedPathError,
        read_confined_bytes,
    )

    root = tmp_path / "authoring"
    (root / "scenarios" / "s1" / "media").mkdir(parents=True)
    (root / "private" / "ground_truth").mkdir(parents=True)
    secret = root / "private" / "ground_truth" / "s1.json"
    secret.write_bytes(b'{"secret": 42}')
    good = root / "scenarios" / "s1" / "media" / "doc.png"
    good.write_bytes(b"\x89PNG\r\n\x1a\nPAYLOAD")

    # Direct unit tests against real POSIX O_NOFOLLOW filesystem symlinks.
    assert read_confined_bytes(str(root), "scenarios/s1/media/doc.png", 1024) == good.read_bytes()
    assert read_confined_bytes(str(root), "scenarios/s1/media/doc.png", 4) is None

    # Leaf symlink -> private ground truth rejected.
    leaf_link = root / "scenarios" / "s1" / "media" / "leaf.png"
    leaf_link.symlink_to(secret)
    with pytest.raises(UnsafeConfinedPathError):
        read_confined_bytes(str(root), "scenarios/s1/media/leaf.png", 1024)

    # Intermediate directory symlink -> private directory rejected.
    (root / "scenarios" / "s2").symlink_to(root / "private" / "ground_truth")
    with pytest.raises(UnsafeConfinedPathError):
        read_confined_bytes(str(root), "scenarios/s2/s1.json", 1024)

    # Symlinked root rejected.
    sym_root = tmp_path / "authoring_link"
    sym_root.symlink_to(root)
    with pytest.raises(UnsafeConfinedPathError):
        read_confined_bytes(str(sym_root), "scenarios/s1/media/doc.png", 1024)

    # Execute the actual guest shell command locally via subprocess to verify wire protocol.
    def _local_exec(command: str, **_kwargs):
        proc = subprocess.run(
            command.replace("python -I -S -c", f"{sys.executable} -I -S -c"),
            shell=True,
            capture_output=True,
            text=True,
            check=False,
        )
        return SimpleNamespace(exit_code=proc.returncode, result=proc.stdout)

    local_sandbox = SimpleNamespace(process=SimpleNamespace(exec=_local_exec))
    assert (
        read_confined_file_head(
            local_sandbox, str(root), "scenarios/s1/media/doc.png", 1024, timeout=5
        )
        == good.read_bytes()
    )
    with pytest.raises(SandboxUnsafePathError):
        read_confined_file_head(
            local_sandbox, str(root), "scenarios/s1/media/leaf.png", 1024, timeout=5
        )
    with pytest.raises(SandboxUnsafePathError):
        read_confined_file_head(
            local_sandbox, str(root), "scenarios/s2/s1.json", 1024, timeout=5
        )
    with pytest.raises(SandboxFileNotFoundError):
        read_confined_file_head(
            local_sandbox, str(root), "scenarios/s1/media/missing.png", 1024, timeout=5
        )
    with pytest.raises(SandboxFileTooLargeError):
        read_confined_file_head(
            local_sandbox, str(root), "scenarios/s1/media/doc.png", 4, timeout=5
        )
