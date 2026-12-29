"""Unit tests for admin_tokens projection directory signal cleanup and stale sweep."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

from deploy.update.admin_tokens import (
    DIRECTORY,
    PROJECTION_DIR_PREFIX,
    admin_environment,
    sweep_stale_projections,
)


def test_sweep_stale_projections_removes_dead_pid_dirs_only(tmp_path):
    dead_dir = tmp_path / f"{PROJECTION_DIR_PREFIX}999991-dead"
    live_dir = tmp_path / f"{PROJECTION_DIR_PREFIX}999992-live"
    own_dir = tmp_path / f"{PROJECTION_DIR_PREFIX}{os.getpid()}-self"
    other_dir = tmp_path / "unrelated-temp-dir"
    for d in (dead_dir, live_dir, own_dir, other_dir):
        d.mkdir(mode=0o700)
        (d / "backend.env").write_text("AGENTCC_ADMIN_TOKEN=tok\n", encoding="utf-8")

    removed = sweep_stale_projections(
        tmp_path, is_pid_alive=lambda pid: pid == 999992
    )

    assert removed == [dead_dir]
    assert not dead_dir.exists()
    assert live_dir.exists()
    assert own_dir.exists()
    assert other_dir.exists()


def test_admin_environment_projection_is_owner_only(tmp_path):
    env_file = tmp_path / ".env.production"
    env_file.write_text("AGENTCC_ADMIN_TOKEN=test-token\n", encoding="utf-8")
    env_file.chmod(0o600)

    previous_umask = os.umask(0)
    try:
        with admin_environment(env_file, {}, installed=True) as env:
            projected = Path(env[DIRECTORY])
            assert stat.S_IMODE(projected.stat().st_mode) == 0o700
            modes = {
                path.name: stat.S_IMODE(path.stat().st_mode)
                for path in projected.iterdir()
            }
    finally:
        os.umask(previous_umask)

    assert modes == {"backend.env": 0o600, "gateway.env": 0o600}


def test_admin_environment_restores_previous_signal_handlers(tmp_path):
    env_file = tmp_path / ".env.production"
    env_file.write_text("AGENTCC_ADMIN_TOKEN=test-token\n", encoding="utf-8")
    env_file.chmod(0o600)

    def _custom_handler(_signum, _frame):
        return None

    original = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _custom_handler)
    try:
        with admin_environment(env_file, {}, installed=True) as env:
            projected = Path(env[DIRECTORY])
            assert projected.name.startswith(f"{PROJECTION_DIR_PREFIX}{os.getpid()}-")
            assert projected.is_dir()
        assert not projected.exists()
        assert signal.getsignal(signal.SIGTERM) is _custom_handler
    finally:
        signal.signal(signal.SIGTERM, original)


def test_admin_environment_removes_projection_dir_on_sigterm(tmp_path):
    env_file = tmp_path / ".env.production"
    env_file.write_text("AGENTCC_ADMIN_TOKEN=test-token\n", encoding="utf-8")
    env_file.chmod(0o600)

    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from deploy.update.admin_tokens import DIRECTORY, admin_environment\n"
        "with admin_environment(Path(sys.argv[1]), {}, installed=True) as env:\n"
        "    print(env[DIRECTORY], flush=True)\n"
        "    time.sleep(30)\n"
    )
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(env_file)],
        cwd=str(repo_root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        projected_line = proc.stdout.readline().strip()
        assert projected_line
        projected = Path(projected_line)
        assert projected.is_dir()

        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10)
        assert rc == -signal.SIGTERM
        for _ in range(20):
            if not projected.exists():
                break
            time.sleep(0.05)
        assert not projected.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
