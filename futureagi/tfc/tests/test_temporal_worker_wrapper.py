"""bin/temporal-worker hands the worker's own exit status to its supervisor.

On the prod/staging entrypoint path the container runs
``exec ./bin/temporal-worker``, so the wrapper's status is the container's:
the one a restart policy, Kubernetes or a crash alert sees. A stub ``python``
first on PATH stands in for ``python manage.py start_temporal_worker``.
"""

import os
import signal
import socket
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from tfc.tests._temporal_worker_entry import ENTRY

BACKEND = Path(__file__).resolve().parents[2]
WRAPPER = BACKEND / "bin" / "temporal-worker"


def _stub_python(directory: Path, body: str) -> dict:
    stub = directory / "python"
    stub.write_text("#!/bin/bash\n" + body + "\n")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return {**os.environ, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}


def _wrapper(env, *, stdout=subprocess.PIPE, **options) -> subprocess.Popen:
    return subprocess.Popen(
        ["bash", str(WRAPPER), "--task-queue", "tasks_s"],
        cwd=BACKEND,
        env=env,
        stdout=stdout,
        stderr=subprocess.STDOUT,
        text=True,
        **options,
    )


@pytest.mark.parametrize(
    "child,expected",
    [
        ("exit 0", 0),
        ("exit 1", 1),
        ("exit 2", 2),
        ("kill -KILL $$", 128 + signal.SIGKILL),
        ("kill -SEGV $$", 128 + signal.SIGSEGV),
    ],
    ids=["clean", "fatal", "exit-2", "killed", "segfault"],
)
def test_wrapper_exits_with_the_worker_status(tmp_path, child, expected):
    proc = _wrapper(_stub_python(tmp_path, "sleep 0.2\n" + child))
    output, _ = proc.communicate(timeout=60)
    assert proc.returncode == expected, output


@pytest.mark.parametrize(
    "on_term,expected",
    [
        ("trap 'exit 0' TERM", 0),
        ("", 0),
        ("trap 'exit 3' TERM", 3),
        ("trap 'exit 0' TERM\nsleep 120 &", 0),
    ],
    ids=[
        "graceful",
        "stops-on-the-signal",
        "fails-while-stopping",
        "descendant-inherits-stdout",
    ],
)
def test_relayed_shutdown_reports_how_the_worker_stopped(tmp_path, on_term, expected):
    log_path = tmp_path / "wrapper.log"
    reader, writer = socket.socketpair()
    with reader, writer, log_path.open("w") as log:
        # Readiness is one byte sent after installing the trap. Output goes to
        # a file so it can be read even while a descendant still has it open.
        fd = writer.fileno()
        env = _stub_python(
            tmp_path, f"{on_term}\nprintf R >&{fd}\nwhile true; do sleep 0.1; done"
        )
        proc = _wrapper(env, stdout=log, pass_fds=(fd,), start_new_session=True)
        try:
            writer.close()
            deadline = time.monotonic() + 60
            reader.settimeout(60)
            assert reader.recv(1) == b"R", f"stub not ready:\n{log_path.read_text()}"
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except (TimeoutError, subprocess.TimeoutExpired):
            pytest.fail(f"timed out waiting for worker:\n{log_path.read_text()}")
        finally:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
    output = log_path.read_text()
    assert "Signaling worker to initiate graceful shutdown" in output, output
    assert proc.returncode == expected, output


@pytest.mark.slow
@pytest.mark.parametrize("mode,expected", [("fatal", 1), ("clean", 0)])
def test_wrapper_reports_the_real_command_status(tmp_path, mode, expected):
    # exec keeps the wrapper's worker pid on the interpreter running the real
    # command, as with `python manage.py start_temporal_worker`.
    env = _stub_python(
        tmp_path,
        'if [ "$1" = manage.py ] && [ "$2" = start_temporal_worker ]; then\n'
        '  exec "$REAL_PYTHON" -c "$WORKER_ENTRY" "$WORKER_MODE"\n'
        "fi\n"
        'exec "$REAL_PYTHON" "$@"',
    )
    env.update(
        DJANGO_SETTINGS_MODULE="tfc.settings.test",
        OTEL_ENABLED="false",
        REAL_PYTHON=sys.executable,
        WORKER_ENTRY=ENTRY,
        WORKER_MODE=mode,
    )
    proc = _wrapper(env)
    output, _ = proc.communicate(timeout=600)
    assert ("worker_error" in output) == (mode == "fatal"), output[-3000:]
    assert proc.returncode == expected, output[-3000:]
