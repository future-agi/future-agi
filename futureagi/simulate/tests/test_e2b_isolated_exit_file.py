"""E2B isolated-mode exit-file writes never follow symlinks or chown targets."""

from __future__ import annotations

import os
import pwd
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from simulate.services.hosted_sandbox import SandboxCommandStep
from simulate.services.hosted_sandbox.e2b import E2BProcess

pytestmark = pytest.mark.unit

_EXIT_CODE_MARKER = "_futureagi_code=$?; "
_STEPS = (SandboxCommandStep("true", harness=True),)
_TARGET_SENTINEL = "original-target-content"


def _test_os_user() -> str:
    if os.geteuid() == 0:
        for candidate in ("nobody", "daemon"):
            try:
                pwd.getpwnam(candidate)
            except KeyError:
                continue
            return candidate
    return pwd.getpwuid(os.getuid()).pw_name


def _make_shim_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    shim_dir = tmp_path / "shim-bin"
    shim_dir.mkdir(exist_ok=True)
    chown_log = tmp_path / "chown.log"

    chown_shim = shim_dir / "chown"
    chown_shim.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CHOWN_LOG"\nexit 0\n')
    chown_shim.chmod(0o755)

    python_shim = shim_dir / "python3"
    if not python_shim.exists():
        python_shim.symlink_to(sys.executable)

    env = dict(os.environ)
    env["PATH"] = f"{shim_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    env["CHOWN_LOG"] = str(chown_log)
    return env, chown_log


def _isolated_exit_tail(cmd_dir: Path, exit_path: Path, os_user: str) -> str:
    process = E2BProcess(SimpleNamespace(), os_user)
    command = process._isolated_command(
        _STEPS, str(cmd_dir / "run.log"), str(exit_path)
    )
    _head, marker, tail = command.partition(_EXIT_CODE_MARKER)
    assert marker == _EXIT_CODE_MARKER
    return tail


def _run_exit_tail(
    cmd_dir: Path,
    exit_path: Path,
    exit_code: int,
    *,
    tmp_path: Path,
    os_user: str | None = None,
    extra_env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    user = os_user or _test_os_user()
    tail = _isolated_exit_tail(cmd_dir, exit_path, user)
    env, chown_log = _make_shim_env(tmp_path)
    if extra_env:
        env.update(extra_env)
    script = f"(exit {exit_code}); {_EXIT_CODE_MARKER}{tail}"
    completed = subprocess.run(
        ["/bin/sh", "-c", script],
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    chown_calls = chown_log.read_text().splitlines() if chown_log.exists() else []
    return completed, chown_calls


def test_isolated_exit_write_replaces_planted_symlink_without_touching_target(
    tmp_path: Path,
):
    base = tmp_path.resolve()
    cmd_dir = base / "provider-commands"
    cmd_dir.mkdir(mode=0o700)
    target = base / "protected-target"
    target.write_text(_TARGET_SENTINEL)
    target.chmod(0o600)
    target_uid_before = target.stat().st_uid

    exit_path = cmd_dir / "abc123.exit"
    exit_path.symlink_to(target)

    os_user = _test_os_user()
    completed, chown_calls = _run_exit_tail(
        cmd_dir, exit_path, 7, tmp_path=base, os_user=os_user
    )

    assert completed.returncode == 7
    assert target.read_text() == _TARGET_SENTINEL
    assert target.stat().st_uid == target_uid_before
    assert not exit_path.is_symlink()
    assert exit_path.is_file()
    assert exit_path.read_text() == "7"
    assert stat.S_IMODE(exit_path.stat().st_mode) == 0o600
    assert exit_path.stat().st_ino != target.stat().st_ino
    assert chown_calls == []
    if os.geteuid() == 0:
        assert exit_path.stat().st_uid == pwd.getpwnam(os_user).pw_uid


@pytest.mark.parametrize("kind", ["symlink-to-dir", "hardlink", "fifo"])
def test_isolated_exit_write_replaces_special_entries_safely(tmp_path: Path, kind: str):
    base = tmp_path.resolve()
    cmd_dir = base / "provider-commands"
    cmd_dir.mkdir(mode=0o700)
    exit_path = cmd_dir / "abc123.exit"
    target: Path | None = None
    target_dir: Path | None = None

    if kind == "symlink-to-dir":
        target_dir = base / "target-dir"
        target_dir.mkdir()
        (target_dir / "keep").write_text(_TARGET_SENTINEL)
        exit_path.symlink_to(target_dir)
    elif kind == "hardlink":
        target = base / "hardlink-target"
        target.write_text(_TARGET_SENTINEL)
        os.link(target, exit_path)
    elif kind == "fifo":
        os.mkfifo(exit_path)

    completed, chown_calls = _run_exit_tail(cmd_dir, exit_path, 9, tmp_path=base)

    assert completed.returncode == 9
    assert not exit_path.is_symlink()
    assert exit_path.is_file()
    assert not stat.S_ISFIFO(exit_path.lstat().st_mode)
    assert exit_path.read_text() == "9"
    assert stat.S_IMODE(exit_path.stat().st_mode) == 0o600
    assert chown_calls == []
    if target is not None:
        assert target.read_text() == _TARGET_SENTINEL
        assert exit_path.stat().st_ino != target.stat().st_ino
    if target_dir is not None:
        assert (target_dir / "keep").read_text() == _TARGET_SENTINEL


def test_isolated_exit_write_refuses_symlinked_command_directory(tmp_path: Path):
    base = tmp_path.resolve()
    victim_dir = base / "victim-dir"
    victim_dir.mkdir()
    cmd_dir = base / "provider-commands"
    cmd_dir.symlink_to(victim_dir)
    exit_path = cmd_dir / "abc123.exit"

    completed, chown_calls = _run_exit_tail(cmd_dir, exit_path, 5, tmp_path=base)

    assert completed.returncode == 5
    assert list(victim_dir.iterdir()) == []
    assert chown_calls == []


def test_isolated_exit_write_cleans_up_temp_file_when_exit_path_is_a_directory(
    tmp_path: Path,
):
    base = tmp_path.resolve()
    cmd_dir = base / "provider-commands"
    cmd_dir.mkdir(mode=0o700)
    exit_path = cmd_dir / "abc123.exit"
    exit_path.mkdir()

    completed, chown_calls = _run_exit_tail(cmd_dir, exit_path, 4, tmp_path=base)

    assert completed.returncode == 4
    assert exit_path.is_dir()
    assert [entry.name for entry in cmd_dir.iterdir()] == ["abc123.exit"]
    assert chown_calls == []


def test_isolated_exit_write_fchowns_only_new_fd_as_root_never_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    base = tmp_path.resolve()
    cmd_dir = base / "provider-commands"
    cmd_dir.mkdir(mode=0o700)
    target = base / "root-target"
    target.write_text(_TARGET_SENTINEL)
    exit_path = cmd_dir / "abc123.exit"
    exit_path.symlink_to(target)

    tail = _isolated_exit_tail(cmd_dir, exit_path, "svc-control")
    # Split off the trailing `; exit "$_futureagi_code"` to inspect the writer command.
    writer_cmd, _sep, _rest = tail.rpartition("; ")
    tokens = shlex.split(writer_cmd)
    assert tokens[:3] == ["python3", "-I", "-c"]
    script = tokens[3]
    assert tokens[4] == str(exit_path)
    assert tokens[6] == "svc-control"

    fchown_calls: list[tuple[int, int, int, bool, int]] = []

    def record_fchown(fd: int, uid: int, gid: int) -> None:
        info = os.fstat(fd)
        fchown_calls.append(
            (
                uid,
                gid,
                info.st_ino,
                stat.S_ISREG(info.st_mode),
                stat.S_IMODE(info.st_mode),
            )
        )

    def fake_getpwnam(name: str) -> SimpleNamespace:
        if name == "svc-control":
            return SimpleNamespace(pw_uid=2000, pw_gid=2000)
        raise KeyError(name)

    def forbid_path_chown(*_args, **_kwargs) -> None:
        raise AssertionError("path-based os.chown must not be called")

    with monkeypatch.context() as ctx:
        ctx.setattr(os, "geteuid", lambda: 0)
        ctx.setattr(pwd, "getpwnam", fake_getpwnam)
        ctx.setattr(os, "fchown", record_fchown)
        ctx.setattr(os, "chown", forbid_path_chown)
        ctx.setattr(sys, "argv", ["write_exit", str(exit_path), "13", "svc-control"])
        exec(compile(script, "<isolated-exit-writer>", "exec"), {})

    assert target.read_text() == _TARGET_SENTINEL
    assert not exit_path.is_symlink()
    assert exit_path.is_file()
    assert exit_path.read_text() == "13"
    assert len(fchown_calls) == 1
    uid, gid, ino, is_reg, mode = fchown_calls[0]
    assert (uid, gid, is_reg, mode) == (2000, 2000, True, 0o600)
    assert ino == exit_path.stat().st_ino
    assert ino != target.stat().st_ino


def test_isolated_exit_write_ignores_poisoned_pythonpath_and_cwd(tmp_path: Path):
    base = tmp_path.resolve()
    cmd_dir = base / "provider-commands"
    cmd_dir.mkdir(mode=0o700)
    target = base / "protected-target"
    target.write_text(_TARGET_SENTINEL)
    exit_path = cmd_dir / "abc123.exit"
    exit_path.symlink_to(target)

    poison_dir = base / "poison"
    poison_dir.mkdir()
    (poison_dir / "secrets.py").write_text('raise RuntimeError("poisoned")\n')

    completed, chown_calls = _run_exit_tail(
        cmd_dir,
        exit_path,
        7,
        tmp_path=base,
        extra_env={"PYTHONPATH": str(poison_dir)},
        cwd=poison_dir,
    )

    assert completed.returncode == 7
    assert target.read_text() == _TARGET_SENTINEL
    assert not exit_path.is_symlink()
    assert exit_path.read_text() == "7"
    assert chown_calls == []
