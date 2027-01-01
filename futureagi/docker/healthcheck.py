#!/usr/bin/env python3
"""Docker HEALTHCHECK of the futureagi/future-agi image
(https://docs.futureagi.com/docs/self-hosting/images#health-checks).

One image runs every backend role (entrypoint.sh reads SERVICE_TYPE). Only
the roles that listen are probed:

  backend, HTTP on    GET http://127.0.0.1:80/health/ must answer 2xx. It
                      answers 503 while an embedded Temporal worker is down
                      (tfc/asgi.py).
  backend, HTTP off   TCP connect to the gRPC port, 50051
  grpc                TCP connect to 50051
  flower              TCP connect to 5555
  temporal-worker     Healthy when running directly; when supervised by
                      watchfiles (TEMPORAL_WORKER_RELOAD=true), requires a
                      live non-zombie start_temporal_worker child process.

Every other container is healthy while it runs: direct Temporal and Celery
workers and beat listen on nothing, one-shot jobs (SERVICE_TYPE=bootstrap)
exit, and a container started with a command of its own (entrypoint:
python -m ...) does not run entrypoint.sh at all.

Arguments, or HEALTHCHECK_URL (comma-separated), replace the role logic:
every URL must answer 2xx. Requests carry the first ALLOWED_HOSTS entry that
is not a wildcard as their Host header, so a tightened ALLOWED_HOSTS does
not turn /health/ into a 400, and never go through HTTP(S)_PROXY.

Standard library only: the image runs it as `python -I -S`, which skips
site-packages and keeps the probe cheap.
"""

from __future__ import annotations

import errno
import os
import socket
import sys
import urllib.request

TIMEOUT_SECONDS = 5
HTTP_PORT = 80  # entrypoint.sh: granian --port 80
GRPC_PORT = 50051
FLOWER_PORT = 5555
PROC_ROOT = "/proc"
MAX_ANCESTOR_DEPTH = 16
_VALID_PROC_STATES = frozenset("RSDZTtWXxKPI")
_DEAD_PROC_STATES = frozenset("ZXx")
_SHELL_EXECUTABLES = frozenset((b"sh", b"bash", b"dash", b"ash", b"zsh", b"ksh"))


def _pid1_runs_entrypoint() -> bool:
    """True when PID 1 is entrypoint.sh (directly or under docker-init/tini)."""
    try:
        with open("/proc/1/cmdline", "rb") as cmdline:
            args = cmdline.read().split(b"\0")
    except OSError:
        return True  # cannot tell; probe rather than report a blind success
    return any(arg.endswith(b"entrypoint.sh") for arg in args)


def _is_vanished_proc_error(exc: OSError) -> bool:
    return exc.errno in (errno.ENOENT, errno.ESRCH)


def _read_required_proc_cmdline(pid: str, root: str) -> list[bytes]:
    with open(os.path.join(root, pid, "cmdline"), "rb") as cmdline:
        return [arg for arg in cmdline.read().split(b"\0") if arg]


def _read_proc_cmdline(
    pid: str, proc_root: str | None = None, *, fail_on_error: bool = False
) -> list[bytes] | None:
    root = PROC_ROOT if proc_root is None else proc_root
    try:
        return _read_required_proc_cmdline(pid, root)
    except OSError as exc:
        if fail_on_error and not _is_vanished_proc_error(exc):
            raise
        return None


def _read_proc_stat(
    pid: str, proc_root: str | None = None, *, fail_on_error: bool = False
) -> tuple[str, str, int] | None:
    """Return (state, ppid, starttime) from /proc/<pid>/stat, or None."""
    root = PROC_ROOT if proc_root is None else proc_root
    try:
        with open(os.path.join(root, pid, "stat"), encoding="utf-8") as stat_file:
            stat_text = stat_file.read()
    except OSError as exc:
        if fail_on_error and not _is_vanished_proc_error(exc):
            raise
        return None
    _, sep, rest = stat_text.rpartition(")")
    fields = rest.split() if sep else []
    if (
        not sep
        or len(fields) < 20
        or len(fields[0]) != 1
        or fields[0] not in _VALID_PROC_STATES
        or not fields[1].isdigit()
        or not fields[19].isdigit()
    ):
        if fail_on_error:
            raise OSError(f"malformed proc stat for PID {pid}")
        return None
    return fields[0], fields[1], int(fields[19])


def _is_live_proc_stat(stat: tuple[str, str, int] | None) -> bool:
    return (
        stat is not None
        and stat[0] in _VALID_PROC_STATES
        and stat[0] not in _DEAD_PROC_STATES
    )


def _revalidate_supervisor(
    pid: str,
    expected_starttime: int,
    child_starttime: int,
    proc_root: str,
) -> bool:
    sup_args = _read_proc_cmdline(pid, proc_root=proc_root, fail_on_error=True)
    if not sup_args or not _is_watchfiles_temporal_worker(sup_args):
        return False
    sup_stat = _read_proc_stat(pid, proc_root=proc_root, fail_on_error=True)
    if sup_stat is None or not _is_live_proc_stat(sup_stat):
        return False
    rechecked_starttime = sup_stat[2]
    if rechecked_starttime != expected_starttime:
        return False
    return child_starttime >= rechecked_starttime


def _is_temporal_worker_process(args: list[bytes]) -> bool:
    if not args or _is_watchfiles_temporal_worker(args):
        return False
    idx = 0
    exe = os.path.basename(args[0])
    if exe == b"env":
        idx = 1
        while idx < len(args):
            token = args[idx]
            if token in (b"-i", b"--ignore-environment"):
                idx += 1
            elif token == b"-u":
                idx += 2
            elif b"=" in token and not token.startswith(b"-"):
                idx += 1
            else:
                break
        if idx >= len(args):
            return False
        exe = os.path.basename(args[idx])
    if exe in _SHELL_EXECUTABLES or not exe.startswith(b"python"):
        return False
    idx += 1
    while idx < len(args):
        token = args[idx]
        if token == b"-":
            return False
        if token == b"-m":
            return (
                idx + 2 < len(args)
                and args[idx + 1] == b"django"
                and args[idx + 2] == b"start_temporal_worker"
            )
        if token.startswith(b"--"):
            idx += 2 if token == b"--check-hash-based-pycs" else 1
            continue
        if token.startswith(b"-"):
            step = 1
            for pos, byte in enumerate(token[1:]):
                if byte in (ord("c"), ord("m")):
                    return False
                if byte in (ord("W"), ord("X")):
                    if pos == len(token) - 2:
                        step = 2
                    break
            idx += step
            continue
        break
    return (
        idx + 1 < len(args)
        and os.path.basename(args[idx]) == b"manage.py"
        and args[idx + 1] == b"start_temporal_worker"
    )


def _revalidate_worker(pid: str, expected_starttime: int, proc_root: str) -> bool:
    cmdline = _read_proc_cmdline(pid, proc_root=proc_root, fail_on_error=True)
    if not cmdline or not _is_temporal_worker_process(cmdline):
        return False
    rechecked_stat = _read_proc_stat(pid, proc_root=proc_root, fail_on_error=True)
    return (
        rechecked_stat is not None
        and _is_live_proc_stat(rechecked_stat)
        and rechecked_stat[2] == expected_starttime
    )


def _has_ancestor(
    pid: str,
    supervisors: dict[str, int],
    proc_root: str,
    child_starttime: int | None = None,
    max_depth: int = MAX_ANCESTOR_DEPTH,
) -> bool:
    current = pid
    seen: set[str] = {pid}
    min_descendant_starttime = child_starttime
    for _ in range(max_depth):
        stat = _read_proc_stat(current, proc_root=proc_root, fail_on_error=True)
        if stat is None or not _is_live_proc_stat(stat):
            return False
        ppid = stat[1]
        if min_descendant_starttime is None or stat[2] < min_descendant_starttime:
            min_descendant_starttime = stat[2]
        if ppid in supervisors:
            return _revalidate_supervisor(
                ppid, supervisors[ppid], min_descendant_starttime, proc_root
            )
        if ppid in ("0", "") or ppid in seen:
            return False
        seen.add(ppid)
        current = ppid
    return False


def _is_watchfiles_temporal_worker(args: list[bytes]) -> bool:
    runs_watchfiles = any(os.path.basename(arg) == b"watchfiles" for arg in args[:3])
    supervises_worker = any(b"start_temporal_worker" in arg for arg in args)
    return runs_watchfiles and supervises_worker


def _watchfiles_supervisor_pids(
    entries: list[str], pid1_args: list[bytes], root: str
) -> dict[str, int]:
    supervisors: dict[str, int] = {}
    if _is_watchfiles_temporal_worker(pid1_args):
        pid1_stat = _read_proc_stat("1", proc_root=root, fail_on_error=True)
        if pid1_stat is None or not _is_live_proc_stat(pid1_stat):
            raise OSError("watchfiles supervisor PID 1 is not live")
        supervisors["1"] = pid1_stat[2]
    for entry in entries:
        if entry == "1" or not entry.isdigit():
            continue
        args = _read_proc_cmdline(entry, proc_root=root, fail_on_error=True)
        if not args or not _is_watchfiles_temporal_worker(args):
            continue
        stat = _read_proc_stat(entry, proc_root=root, fail_on_error=True)
        if stat is None or not _is_live_proc_stat(stat):
            raise OSError(f"watchfiles supervisor PID {entry} is not live")
        supervisors[entry] = stat[2]
    return supervisors


def _temporal_worker_probe(proc_root: str | None = None) -> None:
    """Fail closed on procfs errors; require a live descendant under watchfiles."""
    root = PROC_ROOT if proc_root is None else proc_root
    pid1_args = _read_required_proc_cmdline("1", root)
    entries = os.listdir(root)
    supervisors = _watchfiles_supervisor_pids(entries, pid1_args, root)
    if not supervisors:
        return
    self_pid = str(os.getpid()) if root == "/proc" else None
    found_live_worker = False
    for entry in entries:
        if entry == self_pid or entry in supervisors or not entry.isdigit():
            continue
        args = _read_proc_cmdline(entry, proc_root=root, fail_on_error=True)
        if not args or not _is_temporal_worker_process(args):
            continue
        stat = _read_proc_stat(entry, proc_root=root, fail_on_error=True)
        if stat is None or not _is_live_proc_stat(stat):
            continue
        if (
            not found_live_worker
            and _has_ancestor(entry, supervisors, root, child_starttime=stat[2])
            and _revalidate_worker(entry, stat[2], root)
        ):
            found_live_worker = True
    if found_live_worker:
        return
    raise OSError("temporal worker process is not running under watchfiles")


def _host_header() -> str | None:
    for entry in os.environ.get("ALLOWED_HOSTS", "").split(","):
        entry = entry.strip().lstrip(".")
        if entry and entry != "*":
            return entry
    return None


def _http_ok(url: str) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        url, headers={"User-Agent": "futureagi-healthcheck"}
    )
    host = _host_header()
    if host:
        request.add_header("Host", host)
    # urllib raises HTTPError for 4xx/5xx; 3xx is followed.
    with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
        if not 200 <= response.status < 300:
            raise OSError(f"{url} answered HTTP {response.status}")


def _tcp_ok(port: int) -> None:
    with socket.create_connection(("127.0.0.1", port), timeout=TIMEOUT_SECONDS):
        pass


def _role_probe():
    """The check for this container's role, or None when nothing listens."""
    role = os.environ.get("SERVICE_TYPE") or "backend"
    if role == "temporal-worker":
        return _temporal_worker_probe
    pid1_args = _read_proc_cmdline("1")
    if pid1_args and _is_watchfiles_temporal_worker(pid1_args):
        return _temporal_worker_probe
    if not _pid1_runs_entrypoint():
        return None
    # entrypoint.sh compares these with "true" exactly.
    http_on = os.environ.get("ENABLE_HTTP", "true") == "true"
    grpc_on = os.environ.get("ENABLE_GRPC", "true") == "true"
    if role == "backend" and http_on:
        return lambda: _http_ok(f"http://127.0.0.1:{HTTP_PORT}/health/")
    if (role == "backend" and grpc_on) or role == "grpc":
        return lambda: _tcp_ok(GRPC_PORT)
    if role == "flower":
        return lambda: _tcp_ok(FLOWER_PORT)
    return None


def main(argv: list[str]) -> int:
    urls = argv or [
        u.strip() for u in os.environ.get("HEALTHCHECK_URL", "").split(",") if u.strip()
    ]
    try:
        if urls:
            for url in urls:
                _http_ok(url)
        else:
            probe = _role_probe()
            if probe is not None:
                probe()
    except Exception as exc:  # any failure is "unhealthy"; say why in `docker inspect`
        print(f"unhealthy: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
