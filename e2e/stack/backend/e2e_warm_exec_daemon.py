"""Test-image-only single-threaded pre-forking Django script runner daemon.

Never copied into production images (only e2e/stack/backend/Dockerfile).

Lifecycle:
1. Acquire an exclusive non-blocking flock on ``<socket>.lock`` so concurrent
   lazy starters from multiple Granian workers elect exactly one daemon.
2. Pin BLAS/OMP threads to 1 and force ``E2E_DISABLE_DB_POOL=1`` so native
   libraries and psycopg_pool do not spawn worker threads before ``os.fork()``,
   run ``django.setup()`` once, and close all Django database connections.
3. Bind a UNIX domain socket at ``<socket>`` and multiplex up to
   ``MAX_CONCURRENT_CHILDREN`` forked children concurrently inside one
   single-threaded ``selectors.DefaultSelector`` loop (100% POSIX fork-safe,
   zero head-of-line blocking).
4. Each forked child runs in its own session (``os.setsid()``), closes all
   daemon and sibling FDs, applies ``env``/``argv``/``cwd``, executes ``code``
   with ``__name__ == "__main__"``, flushes stdio, closes DB connections, and
   exits via ``os._exit(code)``.
"""

from __future__ import annotations

import argparse
import builtins
import collections
import dataclasses
import errno
import fcntl
import json
import math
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
MAX_CONCURRENT_CHILDREN = 4
MAX_PENDING_CLIENTS = 64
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


def _send_and_close(conn: socket.socket, payload: dict[str, Any]) -> None:
    try:
        conn.setblocking(True)
        conn.settimeout(CLIENT_IO_TIMEOUT_S)
        send_frame(conn, payload)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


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
    for var in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
    ):
        os.environ.setdefault(var, "1")
    os.environ["E2E_DISABLE_DB_POOL"] = "1"
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.e2e")
    if os.path.isdir("/app/backend") and "/app/backend" not in sys.path:
        sys.path.insert(0, "/app/backend")
    import django

    django.setup()
    _DJANGO_READY = True
    _close_django_connections()


def _kill_child(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _run_child(
    req: dict[str, Any],
    stdin_r: int,
    stdout_w: int,
    stderr_w: int,
    close_fds: set[int],
) -> None:
    exit_code = 0
    try:
        os.setsid()
        keep = {0, 1, 2, stdin_r, stdout_w, stderr_w}
        for fd in close_fds - keep:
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


@dataclasses.dataclass
class _ClientReader:
    conn: socket.socket
    deadline: float
    buf: bytearray = dataclasses.field(default_factory=bytearray)
    expected_len: int | None = None


@dataclasses.dataclass
class _ActiveChild:
    pid: int
    conn: socket.socket
    stdin_w: int | None
    stdout_r: int | None
    stderr_r: int | None
    stdin_bytes: bytes
    deadline: float
    stdin_offset: int = 0
    stdout_buf: bytearray = dataclasses.field(default_factory=bytearray)
    stderr_buf: bytearray = dataclasses.field(default_factory=bytearray)
    timed_out: bool = False
    killed: bool = False


def _spawn_child(
    conn: socket.socket,
    req: dict[str, Any],
    parent_close_fds: set[int],
) -> _ActiveChild | dict[str, Any]:
    """Fork one child for ``req``, or return an immediate error response dict."""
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
        parsed_timeout = float(raw_timeout)
        if not math.isfinite(parsed_timeout) or parsed_timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        timeout_s = max(0.1, min(parsed_timeout, MAX_TIMEOUT_S))
    except (TypeError, ValueError):
        timeout_s = DEFAULT_TIMEOUT_S

    stdin_bytes = str(req.get("stdin") or "").encode("utf-8")

    _close_django_connections()
    sys.stdout.flush()
    sys.stderr.flush()

    created_fds: list[int] = []
    try:
        stdin_r, stdin_w = os.pipe()
        created_fds.extend((stdin_r, stdin_w))
        stdout_r, stdout_w = os.pipe()
        created_fds.extend((stdout_r, stdout_w))
        stderr_r, stderr_w = os.pipe()
        created_fds.extend((stderr_r, stderr_w))
        pid = os.fork()
    except OSError as exc:
        for fd in created_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        return {
            "exit_code": 2,
            "stdout": "",
            "stderr": f"warm-exec: fork/pipe failed: {exc}\n",
            "timed_out": False,
        }

    if pid == 0:
        child_close = parent_close_fds | {conn.fileno(), stdin_w, stdout_r, stderr_r}
        _run_child(req, stdin_r, stdout_w, stderr_w, child_close)
        os._exit(1)

    for fd in (stdin_r, stdout_w, stderr_w):
        try:
            os.close(fd)
        except OSError:
            pass

    if not stdin_bytes:
        try:
            os.close(stdin_w)
        except OSError:
            pass
        stdin_w_opt: int | None = None
    else:
        stdin_w_opt = stdin_w

    return _ActiveChild(
        pid=pid,
        conn=conn,
        stdin_w=stdin_w_opt,
        stdout_r=stdout_r,
        stderr_r=stderr_r,
        stdin_bytes=stdin_bytes,
        deadline=time.monotonic() + timeout_s,
    )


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
        try:
            os.unlink(bind_path)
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
    srv.setblocking(False)

    selector = selectors.DefaultSelector()
    selector.register(srv, selectors.EVENT_READ, ("server", None))
    server_registered = True

    readers: dict[int, _ClientReader] = {}
    pending: collections.deque[tuple[socket.socket, dict[str, Any]]] = (
        collections.deque()
    )
    children: dict[int, _ActiveChild] = {}

    def _sync_server_registration() -> None:
        nonlocal server_registered
        want = len(readers) + len(pending) < MAX_PENDING_CLIENTS
        if want and not server_registered:
            selector.register(srv, selectors.EVENT_READ, ("server", None))
            server_registered = True
        elif not want and server_registered:
            _unregister_fd(srv.fileno())
            server_registered = False

    def _unregister_fd(fd: int) -> None:
        try:
            selector.unregister(fd)
        except (KeyError, ValueError):
            pass

    def _close_reader(fd: int, error_msg: str | None = None) -> None:
        reader = readers.pop(fd, None)
        if reader is None:
            return
        _unregister_fd(fd)
        if error_msg is not None:
            _send_and_close(
                reader.conn,
                {
                    "exit_code": 2,
                    "stdout": "",
                    "stderr": error_msg,
                    "timed_out": False,
                },
            )
        else:
            try:
                reader.conn.close()
            except OSError:
                pass

    def _close_child_pipe(child: _ActiveChild, which: str) -> None:
        attr = f"{which}_w" if which == "stdin" else f"{which}_r"
        fd = getattr(child, attr)
        if fd is None:
            return
        setattr(child, attr, None)
        _unregister_fd(fd)
        try:
            os.close(fd)
        except OSError:
            pass

    def _parent_fds() -> set[int]:
        fds = {srv.fileno(), lock_fd}
        inner_sel = getattr(selector, "_selector", None)
        if inner_sel is not None and hasattr(inner_sel, "fileno"):
            try:
                sel_fd = inner_sel.fileno()
                if isinstance(sel_fd, int) and sel_fd >= 0:
                    fds.add(sel_fd)
            except (OSError, ValueError):
                pass
        fds.update(readers.keys())
        for qconn, _ in pending:
            fds.add(qconn.fileno())
        for ch in children.values():
            fds.add(ch.conn.fileno())
            for fd in (ch.stdin_w, ch.stdout_r, ch.stderr_r):
                if fd is not None:
                    fds.add(fd)
        return fds

    def _launch_pending() -> None:
        while pending and len(children) < MAX_CONCURRENT_CHILDREN:
            conn, req = pending.popleft()
            started = _spawn_child(conn, req, _parent_fds())
            if isinstance(started, dict):
                _send_and_close(conn, started)
                continue
            children[started.pid] = started
            if started.stdin_w is not None:
                os.set_blocking(started.stdin_w, False)
                selector.register(
                    started.stdin_w, selectors.EVENT_WRITE, ("stdin", started)
                )
            for tag, fd in (("stdout", started.stdout_r), ("stderr", started.stderr_r)):
                if fd is not None:
                    os.set_blocking(fd, False)
                    selector.register(fd, selectors.EVENT_READ, (tag, started))

    def _handle_client_read(reader: _ClientReader) -> None:
        fd = reader.conn.fileno()
        try:
            chunk = reader.conn.recv(65536)
        except BlockingIOError:
            return
        except OSError as exc:
            _close_reader(fd, f"warm-exec daemon read error: {exc}\n")
            return
        if not chunk:
            _close_reader(fd)
            return
        reader.buf.extend(chunk)
        if reader.expected_len is None and len(reader.buf) >= HEADER_STRUCT.size:
            (length,) = HEADER_STRUCT.unpack_from(reader.buf, 0)
            if length > MAX_REQUEST_BYTES:
                _close_reader(
                    fd,
                    f"warm-exec daemon error: frame length {length} exceeds maximum {MAX_REQUEST_BYTES}\n",
                )
                return
            reader.expected_len = length
        if (
            reader.expected_len is not None
            and len(reader.buf) >= HEADER_STRUCT.size + reader.expected_len
        ):
            raw = bytes(
                reader.buf[
                    HEADER_STRUCT.size : HEADER_STRUCT.size + reader.expected_len
                ]
            )
            readers.pop(fd, None)
            _unregister_fd(fd)
            try:
                req = json.loads(raw.decode("utf-8"))
                if not isinstance(req, dict):
                    raise ValueError("warm-exec frame payload must be a JSON object")
            except Exception as exc:
                _send_and_close(
                    reader.conn,
                    {
                        "exit_code": 2,
                        "stdout": "",
                        "stderr": f"warm-exec daemon error: {exc}\n",
                        "timed_out": False,
                    },
                )
                return
            if req.get("ping") is True:
                _send_and_close(reader.conn, {"ok": True, "pid": os.getpid()})
                return
            pending.append((reader.conn, req))

    def _finish_child(child: _ActiveChild, status: int) -> None:
        for which in ("stdin", "stdout", "stderr"):
            _close_child_pipe(child, which)
        children.pop(child.pid, None)
        if child.timed_out:
            exit_code = 124
        elif os.WIFEXITED(status):
            exit_code = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            exit_code = 128 + os.WTERMSIG(status)
        else:
            exit_code = 1
        _send_and_close(
            child.conn,
            {
                "exit_code": exit_code,
                "stdout": child.stdout_buf.decode("utf-8", errors="replace"),
                "stderr": child.stderr_buf.decode("utf-8", errors="replace"),
                "timed_out": child.timed_out,
            },
        )

    try:
        while not stop:
            _launch_pending()
            _sync_server_registration()

            now = time.monotonic()
            next_wake = 0.25
            for r in readers.values():
                next_wake = min(next_wake, max(0.0, r.deadline - now))
            for ch in children.values():
                if not ch.killed:
                    next_wake = min(next_wake, max(0.0, ch.deadline - now))
                if ch.stdout_r is None and ch.stderr_r is None:
                    next_wake = min(next_wake, 0.02)

            try:
                events = selector.select(timeout=next_wake)
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                raise

            for key, _ in events:
                kind, obj = key.data
                if kind == "server":
                    while len(readers) + len(pending) < MAX_PENDING_CLIENTS:
                        try:
                            conn, _ = srv.accept()
                        except BlockingIOError:
                            break
                        except OSError as exc:
                            if exc.errno == errno.EINTR:
                                continue
                            break
                        conn.setblocking(False)
                        r = _ClientReader(
                            conn=conn,
                            deadline=time.monotonic() + CLIENT_IO_TIMEOUT_S,
                        )
                        readers[conn.fileno()] = r
                        selector.register(conn, selectors.EVENT_READ, ("client", r))
                elif kind == "client":
                    _handle_client_read(obj)
                elif kind == "stdin":
                    ch = obj
                    fd = ch.stdin_w
                    if fd is None:
                        continue
                    try:
                        written = os.write(
                            fd,
                            ch.stdin_bytes[ch.stdin_offset : ch.stdin_offset + 65536],
                        )
                    except BlockingIOError:
                        continue
                    except (BrokenPipeError, OSError):
                        _close_child_pipe(ch, "stdin")
                    else:
                        ch.stdin_offset += written
                        if ch.stdin_offset >= len(ch.stdin_bytes):
                            _close_child_pipe(ch, "stdin")
                else:
                    ch = obj
                    fd = ch.stdout_r if kind == "stdout" else ch.stderr_r
                    if fd is None:
                        continue
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        _close_child_pipe(ch, kind)
                        continue
                    target = ch.stdout_buf if kind == "stdout" else ch.stderr_buf
                    room = MAX_OUTPUT_BYTES - len(target)
                    if room > 0:
                        target.extend(chunk[:room])

            now = time.monotonic()
            for fd in [r_fd for r_fd, r in readers.items() if now >= r.deadline]:
                _close_reader(fd, "warm-exec daemon error: timed out reading request\n")

            for ch in list(children.values()):
                if not ch.killed and now >= ch.deadline:
                    ch.timed_out = True
                    ch.killed = True
                    _kill_child(ch.pid)
                    for which in ("stdin", "stdout", "stderr"):
                        _close_child_pipe(ch, which)

                if ch.stdout_r is None and ch.stderr_r is None:
                    try:
                        wpid, status = os.waitpid(ch.pid, os.WNOHANG)
                    except ChildProcessError:
                        wpid, status = ch.pid, 0
                    if wpid == ch.pid:
                        _finish_child(ch, status)
    finally:
        for ch in list(children.values()):
            _kill_child(ch.pid)
            for which in ("stdin", "stdout", "stderr"):
                _close_child_pipe(ch, which)
            try:
                os.waitpid(ch.pid, 0)
            except ChildProcessError:
                pass
            try:
                ch.conn.close()
            except OSError:
                pass
        children.clear()
        for fd in list(readers.keys()):
            _close_reader(fd)
        while pending:
            qconn, _ = pending.popleft()
            try:
                qconn.close()
            except OSError:
                pass
        _unregister_fd(srv.fileno())
        selector.close()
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
