"""Unit tests for the fi-collector subprocess supervisor.

We test the supervisor against a stub binary (a shell script that
sleeps for a configurable duration) so the tests are hermetic — no
network, no real CH, no real fi-collector binary required.
"""

from __future__ import annotations

import os
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

from tracer.utils import fi_collector_supervisor as sup

# Upper bound for a loaded CI worker; every wait returns as soon as it can.
_WAIT_TIMEOUT_SEC = 30.0
_POLL_INTERVAL_SEC = 0.01


def _supervisor_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "fi-collector-supervisor"]


def _describe_supervisor() -> str:
    with sup._lock:
        proc = sup._proc
    returncode = None if proc is None else proc.poll()
    return (
        f"running={sup.is_running()} stop_requested={sup._stop.is_set()} "
        f"supervisor_threads={len(_supervisor_threads())} "
        f"_proc={proc!r} returncode={returncode}"
    )


def _wait_until(
    condition: Callable[[], bool],
    description: str,
    timeout: float = _WAIT_TIMEOUT_SEC,
) -> None:
    """Poll ``condition`` until it holds, or fail with the supervisor state."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"timed out after {timeout}s waiting for {description}: "
                f"{_describe_supervisor()}"
            )
        time.sleep(_POLL_INTERVAL_SEC)


def _stop_and_drain() -> None:
    """Stop the supervisor and wait for its thread to exit.

    A thread that outlives its test would resume once ``_stop`` is cleared.
    ``stop()`` is repeated because it cannot signal a child that is still
    being launched.
    """

    def drained() -> bool:
        sup.stop()
        return not _supervisor_threads()

    _wait_until(drained, "the supervisor thread to exit")


@pytest.fixture
def stub_binary(tmp_path):
    """Write a tiny shell script that sleeps and exits cleanly. Used to
    stand in for the real fi-collector during tests.

    ``exec`` keeps the stub a single process, so a signal ends it and closes
    its output pipe instead of leaving an orphaned ``sleep`` holding it open.
    """
    binary = tmp_path / "fake-collector"
    binary.write_text(
        "#!/bin/sh\n"
        "echo 'fake-collector starting' >&2\n"
        "# Exit after the FAKE_DURATION env (default 5s)\n"
        "exec sleep ${FAKE_DURATION:-5}\n"
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP)
    return str(binary)


@pytest.fixture(autouse=True)
def reset_supervisor():
    """Each test gets a clean module state."""
    _stop_and_drain()
    sup._stop.clear()
    with sup._lock:
        sup._proc = None
    yield
    _stop_and_drain()


def test_start_launches_subprocess(stub_binary, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_DURATION", "60")
    sup.start(
        binary_path=stub_binary,
        ch_url="http://nowhere",
        grpc_addr="127.0.0.1:14317",
        dead_letter_dir=str(tmp_path),
    )
    _wait_until(sup.is_running, "the child to be marked as running")
    assert sup.is_running(), "supervisor never marked the child as running"
    assert len(_supervisor_threads()) == 1


def test_stop_is_idempotent(stub_binary, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_DURATION", "60")
    sup.start(
        binary_path=stub_binary,
        ch_url="http://nowhere",
        dead_letter_dir=str(tmp_path),
    )
    _wait_until(sup.is_running, "the child to be marked as running")

    sup.stop()
    sup.stop()  # second call must be a no-op, no exception
    _wait_until(lambda: not sup.is_running(), "the child to stop")
    assert not sup.is_running()


def test_child_receives_only_the_id_redaction_key(tmp_path, monkeypatch):
    attempted = threading.Event()
    observed = []

    def launch(*args, env, **kwargs):
        observed.append(("SECRET_KEY" in env, env.get("ID_TOKEN_SECRET")))
        attempted.set()
        raise FileNotFoundError

    monkeypatch.setenv("SECRET_KEY", "synthetic-django")
    monkeypatch.setenv("ID_TOKEN_SECRET", "synthetic-redaction")
    monkeypatch.setattr(sup.subprocess, "Popen", launch)
    sup.start(binary_path="collector", ch_url="", dead_letter_dir=str(tmp_path))
    assert attempted.wait(_WAIT_TIMEOUT_SEC), _describe_supervisor()
    assert observed == [(False, "synthetic-redaction")]
    assert os.environ["SECRET_KEY"] == "synthetic-django"


def test_missing_binary_does_not_loop(tmp_path):
    """Sanity check: pointing at a path that doesn't exist must NOT cause
    an infinite restart loop. _supervise returns on FileNotFoundError.
    """
    sup.start(
        binary_path=str(tmp_path / "does-not-exist"),
        ch_url="http://nowhere",
        dead_letter_dir=str(tmp_path),
    )
    # start() has already launched the thread, which exits only by giving up.
    _wait_until(lambda: not _supervisor_threads(), "the supervisor to give up")
    assert not sup.is_running()


def test_restart_on_crash(stub_binary, tmp_path, monkeypatch):
    """Stub binary exits after 0.3 s; the supervisor must launch it again."""
    monkeypatch.setenv("FAKE_DURATION", "0.3")
    sup.start(
        binary_path=stub_binary,
        ch_url="http://nowhere",
        dead_letter_dir=str(tmp_path),
        restart_backoff_initial_sec=0.05,
        restart_backoff_max_sec=0.1,
    )
    # Track PIDs across restarts
    seen_pids: set[int] = set()

    def restarted() -> bool:
        with sup._lock:
            proc = sup._proc
        if proc is not None:
            seen_pids.add(proc.pid)
        return len(seen_pids) >= 2

    _wait_until(restarted, "the supervisor to launch a second child")
    assert len(seen_pids) >= 2, (
        f"supervisor should have spawned the child more than once after "
        f"a crash; saw only PIDs: {seen_pids}"
    )


def test_wait_tolerates_delayed_startup_and_restart(stub_binary, tmp_path, monkeypatch):
    """Each launch is held until a poll has seen the supervisor not running."""
    launch_gate = threading.Semaphore(0)
    launched: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def delayed_launch(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        launch_gate.acquire(timeout=_WAIT_TIMEOUT_SEC)
        proc: subprocess.Popen[bytes] = real_popen(*args, **kwargs)
        launched.append(proc)
        return proc

    def wait_through_delay(description: str) -> None:
        polls: list[bool] = []

        def running() -> bool:
            polls.append(sup.is_running())
            if len(polls) == 1:
                launch_gate.release()
            return polls[-1]

        _wait_until(running, description)
        assert polls[0] is False, "the launch was not delayed"

    monkeypatch.setenv("FAKE_DURATION", "60")
    monkeypatch.setattr(sup.subprocess, "Popen", delayed_launch)
    sup.start(
        binary_path=stub_binary,
        ch_url="http://nowhere",
        dead_letter_dir=str(tmp_path),
        restart_backoff_initial_sec=0.05,
        restart_backoff_max_sec=0.1,
    )
    try:
        wait_through_delay("the delayed first launch")
        assert len(launched) == 1

        launched[0].kill()
        _wait_until(lambda: not sup.is_running(), "the killed child to exit")
        wait_through_delay("the delayed restart")
        assert len(launched) == 2
        assert sup._proc is launched[1]
    finally:
        # Free a held launch so teardown can drain the thread.
        launch_gate.release()


@dataclass
class _ExitedProcess:
    pid: int
    returncode: int

    def poll(self) -> int:
        return self.returncode


def test_wait_timeout_reports_supervisor_state(monkeypatch):
    monkeypatch.setattr(sup, "_proc", _ExitedProcess(pid=4321, returncode=7))

    with pytest.raises(AssertionError) as failure:
        _wait_until(sup.is_running, "the child to start", timeout=0.0)

    message = str(failure.value)
    assert "timed out after 0.0s waiting for the child to start" in message
    assert "running=False stop_requested=False supervisor_threads=0" in message
    assert "_proc=_ExitedProcess(pid=4321, returncode=7) returncode=7" in message
