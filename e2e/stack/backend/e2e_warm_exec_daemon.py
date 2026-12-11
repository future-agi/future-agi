"""Test-image-only single-threaded pre-forking Django script runner daemon.

Never copied into production images (only e2e/stack/backend/Dockerfile).

Lifecycle:
1. Acquire an exclusive non-blocking flock on ``<socket>.lock`` so concurrent
   lazy starters from multiple Granian workers elect exactly one daemon.
2. Force ``E2E_DISABLE_DB_POOL=1`` so psycopg_pool spawns zero background
   threads before ``os.fork()``, run ``django.setup()`` once, and close all
   Django database connections.
3. Bind a UNIX domain socket at ``<socket>`` and serve length-prefixed JSON
   requests sequentially in a single-threaded parent process.
4. For each request, ``os.fork()`` an isolated child process that applies
   ``env``/``argv``/``cwd``, executes ``code`` with ``__name__ == "__main__"``,
   flushes stdio, closes DB connections, and exits via ``os._exit(code)`` so
   neither parent state nor native library shutdown hooks can interfere.
"""

from __future__ import annotations

import argparse
import builtins
import errno
import fcntl
import json
import os
import selectors
import signal
import socket
import struct
import sys
import threading
import time
import traceback
from typing import Any

DEFAULT_SOCKET_PATH = "/tmp/e2e-warm-exec.sock"
DEFAULT_TIMEOUT_S = 60.0
MAX_TIMEOUT_S = 300.0
MAX_REQUEST_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
CLIENT_IO_TIMEOUT_S = 5.0
HEADER_STRUCT = struct.Struct("!I")

_DJANGO_READY = False


def send_frame(sock: socket.socket, payload: dict[str, Any]) -> None:
    """Write a length-prefixed UTF-8 JSON frame to ``sock``."""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sock.sendall(HEADER_STRUCT.pack(len(raw)) + raw)


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF reading frame from warm-exec socket")
        buf.extend(chunk)
    return bytes(buf)


def recv_frame(
    sock: socket.socket, max_bytes: int = MAX_REQUEST_BYTES
) -> dict[str, Any]:
    """Read a length-prefixed UTF-8 JSON frame from ``sock``."""
    header = _recv_exact(sock, HEADER_STRUCT.size)
    (length,) = HEADER_STRUCT.unpack(header)
    if length > max_bytes:
        raise ValueError(f"frame length {length} exceeds maximum {max_bytes}")
    raw = _recv_exact(sock, length)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("warm-exec frame payload must be a JSON object")
    return data


def _close_django_connections() -> None:
    if not _DJANGO_READY:
        return
    try:
        from django.db import connections

        connections.close_all()
    except Exception:
        pass


def _install_noop_django_setup() -> None:
    """Skip redundant logging/app reconfiguration when apps are already ready."""
    if not _DJANGO_READY:
        return
    import django
    from django.apps import apps

    orig_setup = django.setup

    def _fast_setup(set_prefix: bool = True) -> None:
        if apps.ready:
            return
        orig_setup(set_prefix=set_prefix)

    django.setup = _fast_setup


def _bootstrap_django() -> None:
    global _DJANGO_READY
    os.environ["E2E_DISABLE_DB_POOL"] = "1"
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.e2e")
    if os.path.isdir("/app/backend") and "/app/backend" not in sys.path:
        sys.path.insert(0, "/app/backend")
    import django

    django.setup()
    _DJANGO_READY = True
    _close_django_connections()


def _run_child(
    req: dict[str, Any],
    stdin_r: int,
    stdout_w: int,
    stderr_w: int,
    close_fds: list[int],
) -> None:
    exit_code = 0
    try:
        os.setsid()
        for fd in close_fds:
            try:
                os.close(fd)
            except OSError:
                pass

        os.dup2(stdin_r, 0)
        os.dup2(stdout_w, 1)
        os.dup2(stderr_w, 2)
        for fd in (stdin_r, stdout_w, stderr_w):
            if fd > 2:
                try:
                    os.close(fd)
                except OSError:
                    pass

        sys.stdin = os.fdopen(0, "r", encoding="utf-8", errors="replace", closefd=False)
        sys.stdout = os.fdopen(
            1, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False
        )
        sys.stderr = os.fdopen(
            2, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False
        )

        for sig in (signal.SIGPIPE, signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, signal.SIG_DFL)
            except (OSError, ValueError):
                pass

        env_overrides = req.get("env") or {}
        for key, value in env_overrides.items():
            if value is None:
                os.environ.pop(str(key), None)
            else:
                os.environ[str(key)] = str(value)

        cwd = req.get("cwd")
        if cwd:
            os.chdir(str(cwd))
        elif os.path.isdir("/app/backend"):
            os.chdir("/app/backend")

        filename = str(req.get("filename") or "<e2e-warm-exec>")
        argv = [str(a) for a in (req.get("argv") or [])]
        sys.argv = [filename, *argv]

        _install_noop_django_setup()

        code = str(req["code"])
        compiled = compile(code, filename, "exec")
        namespace = {
            "__name__": "__main__",
            "__file__": filename,
            "__builtins__": builtins,
        }
        try:
            exec(compiled, namespace)
        except SystemExit as exc:
            if exc.code is None:
                exit_code = 0
            elif isinstance(exc.code, int):
                exit_code = exc.code
            else:
                sys.stderr.write(f"{exc.code}\n")
                exit_code = 1
        except BaseException:
            traceback.print_exc()
            exit_code = 1
    except BaseException:
        try:
            traceback.print_exc()
        except Exception:
            pass
        exit_code = 1
    finally:
        _close_django_connections()
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        os._exit(exit_code)


def _execute_request(
    req: dict[str, Any], parent_close_in_child: list[int]
) -> dict[str, Any]:
    if not isinstance(req.get("code"), str):
        return {
            "exit_code": 2,
            "stdout": "",
            "stderr": "warm-exec: request missing string 'code'\n",
            "timed_out": False,
        }

    if os.environ.get("E2E_WARM_EXEC_REQUIRE_SINGLE_THREAD") == "1":
        active = threading.active_count()
        if active != 1:
            return {
                "exit_code": 2,
                "stdout": "",
                "stderr": f"warm-exec: refusing fork with {active} active threads\n",
                "timed_out": False,
            }

    raw_timeout = req.get("timeout_s", DEFAULT_TIMEOUT_S)
    try:
        timeout_s = max(0.1, min(float(raw_timeout), MAX_TIMEOUT_S))
    except (TypeError, ValueError):
        timeout_s = DEFAULT_TIMEOUT_S

    stdin_bytes = str(req.get("stdin") or "").encode("utf-8")

    _close_django_connections()
    sys.stdout.flush()
    sys.stderr.flush()

    stdin_r, stdin_w = os.pipe()
    stdout_r, stdout_w = os.pipe()
    stderr_r, stderr_w = os.pipe()

    pid = os.fork()
    if pid == 0:
        child_close = [*parent_close_in_child, stdin_w, stdout_r, stderr_r]
        _run_child(req, stdin_r, stdout_w, stderr_w, child_close)
        os._exit(1)

    os.close(stdin_r)
    os.close(stdout_w)
    os.close(stderr_w)

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdin_offset = 0
    timed_out = False

    selector = selectors.DefaultSelector()
    open_fds: set[int] = set()

    def _register(fd: int, events: int, tag: str) -> None:
        os.set_blocking(fd, False)
        selector.register(fd, events, tag)
        open_fds.add(fd)

    def _close_fd(fd: int) -> None:
        if fd in open_fds:
            open_fds.remove(fd)
            try:
                selector.unregister(fd)
            except (KeyError, ValueError):
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    try:
        if stdin_bytes:
            _register(stdin_w, selectors.EVENT_WRITE, "stdin")
        else:
            os.close(stdin_w)
        _register(stdout_r, selectors.EVENT_READ, "stdout")
        _register(stderr_r, selectors.EVENT_READ, "stderr")

        deadline = time.monotonic() + timeout_s
        while stdout_r in open_fds or stderr_r in open_fds:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                break
            events = selector.select(timeout=min(remaining, 0.25))
            for key, _ in events:
                fd = key.fd
                tag = key.data
                if tag == "stdin":
                    try:
                        written = os.write(
                            fd, stdin_bytes[stdin_offset : stdin_offset + 65536]
                        )
                        stdin_offset += written
                        if stdin_offset >= len(stdin_bytes):
                            _close_fd(fd)
                    except (BrokenPipeError, OSError):
                        _close_fd(fd)
                else:
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        _close_fd(fd)
                        continue
                    target = stdout_buf if tag == "stdout" else stderr_buf
                    room = MAX_OUTPUT_BYTES - len(target)
                    if room > 0:
                        target.extend(chunk[:room])
    finally:
        for fd in list(open_fds):
            _close_fd(fd)
        selector.close()

    _, status = os.waitpid(pid, 0)
    if timed_out:
        exit_code = 124
    elif os.WIFEXITED(status):
        exit_code = os.WEXITSTATUS(status)
    elif os.WIFSIGNALED(status):
        exit_code = 128 + os.WTERMSIG(status)
    else:
        exit_code = 1

    return {
        "exit_code": exit_code,
        "stdout": stdout_buf.decode("utf-8", errors="replace"),
        "stderr": stderr_buf.decode("utf-8", errors="replace"),
        "timed_out": timed_out,
    }


def _bind_unix_socket(socket_path: str) -> socket.socket:
    parent_dir = os.path.dirname(socket_path) or "."
    os.makedirs(parent_dir, exist_ok=True)

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    tmp_path = f"{socket_path}.{os.getpid()}"
    use_atomic_rename = len(tmp_path.encode("utf-8")) < 100
    bind_path = tmp_path if use_atomic_rename else socket_path
    try:
        os.unlink(bind_path)
    except FileNotFoundError:
        pass
    try:
        srv.bind(bind_path)
        os.chmod(bind_path, 0o600)
        srv.listen(32)
        if use_atomic_rename:
            os.replace(bind_path, socket_path)
    except BaseException:
        srv.close()
        for path in (bind_path,):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        raise
    return srv


def serve(socket_path: str, *, load_django: bool = True) -> int:
    lock_path = f"{socket_path}.lock"
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        return 0

    stop = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)

    if load_django:
        _bootstrap_django()

    srv = _bind_unix_socket(socket_path)
    srv.settimeout(0.5)
    try:
        while not stop:
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                if stop:
                    break
                raise

            try:
                conn.settimeout(CLIENT_IO_TIMEOUT_S)
                req = recv_frame(conn)
                if req.get("ping") is True:
                    send_frame(conn, {"ok": True, "pid": os.getpid()})
                else:
                    result = _execute_request(
                        req, [srv.fileno(), conn.fileno(), lock_fd]
                    )
                    send_frame(conn, result)
            except Exception as exc:
                try:
                    send_frame(
                        conn,
                        {
                            "exit_code": 2,
                            "stdout": "",
                            "stderr": f"warm-exec daemon error: {exc}\n",
                            "timed_out": False,
                        },
                    )
                except Exception:
                    pass
            finally:
                conn.close()
    finally:
        srv.close()
        try:
            os.unlink(socket_path)
        except FileNotFoundError:
            pass
        os.close(lock_fd)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="E2E pre-forking Django script runner daemon"
    )
    parser.add_argument(
        "--socket",
        default=os.environ.get("E2E_WARM_EXEC_SOCKET", DEFAULT_SOCKET_PATH),
        help="UNIX domain socket path",
    )
    parser.add_argument(
        "--no-django",
        action="store_true",
        help="Skip django.setup() (used by stdlib unit tests)",
    )
    args = parser.parse_args(argv)
    return serve(args.socket, load_django=not args.no_django)


if __name__ == "__main__":
    sys.exit(main())
