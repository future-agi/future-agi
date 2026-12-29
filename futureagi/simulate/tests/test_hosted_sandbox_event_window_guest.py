"""End-to-end local shell tests for the in-guest event_window reader script."""

import json
import os
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from simulate.services.hosted_sandbox.base import (
    SandboxFileNotFoundError,
    SandboxProviderError,
)
from simulate.services.hosted_sandbox.guest_files import read_event_window


class _LocalShellSandbox:
    """Runs guest shell commands locally, swapping ``python`` for ``sys.executable``."""

    def __init__(self):
        self.process = self

    def exec(self, command: str, *, timeout: int = 10):
        local_cmd = command.replace(
            "; python -I -S -c ",
            f"; {shlex.quote(sys.executable)} -I -S -c ",
            1,
        )
        proc = subprocess.run(
            ["/bin/sh", "-c", local_cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return SimpleNamespace(
            exit_code=proc.returncode,
            result=proc.stdout,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )


def test_in_guest_event_window_preserves_older_stage_and_drops_cut_tail_line(tmp_path):
    log_path = tmp_path / "events.jsonl"
    stage_line = json.dumps({"event": "harness.stage.started", "stage": "boot"}).encode(
        "utf-8"
    )
    filler_a = b'{"event":"log","seq":1,"pad":"' + (b"a" * 80) + b'"}\n'
    filler_b = b'{"event":"log","seq":2,"pad":"' + (b"b" * 80) + b'"}\n'
    final_line = b'{"event":"done","seq":3}\n'
    log_path.write_bytes(stage_line + b"\n" + filler_a + filler_b + final_line)

    # Tail limit fits final_line cleanly, cuts into filler_b, and excludes stage_line.
    tail_limit = len(final_line) + 30
    stage, tail = read_event_window(
        _LocalShellSandbox(),
        str(log_path),
        tail_limit=tail_limit,
        stage_limit=256,
        timeout=10,
    )

    assert stage == stage_line
    assert tail == final_line
    assert b'seq":2' not in tail


def test_in_guest_event_window_handles_last_line_cut_at_byte_limit(tmp_path):
    log_path = tmp_path / "oversized_last.jsonl"
    oversized_line = b'{"event":"huge","data":"' + (b"x" * 200) + b'"}\n'
    log_path.write_bytes(oversized_line)

    stage, tail = read_event_window(
        _LocalShellSandbox(),
        str(log_path),
        tail_limit=64,
        stage_limit=256,
        timeout=10,
    )

    assert stage == b""
    assert tail == b""


def test_in_guest_event_window_refuses_fifo_as_provider_error(tmp_path):
    fifo_path = tmp_path / "events.fifo"
    os.mkfifo(fifo_path)

    with pytest.raises(SandboxProviderError):
        read_event_window(
            _LocalShellSandbox(),
            str(fifo_path),
            tail_limit=256,
            stage_limit=256,
            timeout=10,
        )


def test_in_guest_event_window_missing_path_raises_not_found(tmp_path):
    missing = tmp_path / "does-not-exist.jsonl"

    with pytest.raises(SandboxFileNotFoundError):
        read_event_window(
            _LocalShellSandbox(),
            str(missing),
            tail_limit=256,
            stage_limit=256,
            timeout=10,
        )
