"""Test-image-only Django view fronting the pre-forked E2E script runner.

Never copied into production images (only e2e/stack/backend/Dockerfile) and
wired only in e2e/stack/backend/urls_e2e.py. Rejects requests unless
``settings.ROOT_URLCONF == "tfc.urls_e2e"``.
"""

from __future__ import annotations

import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from django.conf import settings
from django.http import JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

try:
    from tfc.views.e2e_warm_exec_daemon import (
        DEFAULT_SOCKET_PATH,
        DEFAULT_TIMEOUT_S,
        MAX_OUTPUT_BYTES,
        MAX_REQUEST_BYTES,
        MAX_TIMEOUT_S,
        recv_frame,
        send_frame,
    )
except ImportError:
    from e2e_warm_exec_daemon import (  # type: ignore[no-redef]
        DEFAULT_SOCKET_PATH,
        DEFAULT_TIMEOUT_S,
        MAX_OUTPUT_BYTES,
        MAX_REQUEST_BYTES,
        MAX_TIMEOUT_S,
        recv_frame,
        send_frame,
    )

START_TIMEOUT_S = 35.0
CONNECT_POLL_S = 0.05
_START_LOCK = threading.Lock()
_SPAWNED_DAEMONS: list[subprocess.Popen[Any]] = []


def _reap_spawned_daemons() -> None:
    """Reap any finished daemon starter processes (e.g. flock election losers)."""
    _SPAWNED_DAEMONS[:] = [proc for proc in _SPAWNED_DAEMONS if proc.poll() is None]


def _socket_path() -> str:
    return os.environ.get("E2E_WARM_EXEC_SOCKET", DEFAULT_SOCKET_PATH)


def _daemon_script() -> str:
    return str(Path(__file__).with_name("e2e_warm_exec_daemon.py"))


def _connect_unix(socket_path: str, timeout_s: float) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        sock.connect(socket_path)
    except BaseException:
        sock.close()
        raise
    return sock


def _spawn_daemon(socket_path: str, extra_args: list[str] | None = None) -> None:
    env = os.environ.copy()
    env["E2E_DISABLE_DB_POOL"] = "1"
    env["E2E_WARM_EXEC_SOCKET"] = socket_path
    env.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.e2e")
    cmd = [
        sys.executable,
        _daemon_script(),
        "--socket",
        socket_path,
        *(extra_args or []),
    ]
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=None,
        start_new_session=True,
        close_fds=True,
    )
    _SPAWNED_DAEMONS.append(proc)


def ensure_daemon(
    socket_path: str | None = None,
    *,
    start_timeout_s: float = START_TIMEOUT_S,
    extra_args: list[str] | None = None,
) -> socket.socket:
    """Return a connected UNIX socket to the warm-exec daemon, lazy-starting it once."""
    path = socket_path or _socket_path()
    if _SPAWNED_DAEMONS:
        with _START_LOCK:
            _reap_spawned_daemons()
    try:
        return _connect_unix(path, 2.0)
    except OSError:
        pass

    with _START_LOCK:
        _reap_spawned_daemons()
        try:
            return _connect_unix(path, 2.0)
        except OSError:
            pass
        _spawn_daemon(path, extra_args=extra_args)
        deadline = time.monotonic() + start_timeout_s
        last_err: OSError | None = None
        while time.monotonic() < deadline:
            _reap_spawned_daemons()
            try:
                return _connect_unix(path, 2.0)
            except OSError as exc:
                last_err = exc
                time.sleep(CONNECT_POLL_S)
        _reap_spawned_daemons()
        raise RuntimeError(
            f"e2e warm-exec daemon did not become ready at {path} within {start_timeout_s:.1f}s: {last_err}"
        )


def call_daemon(
    payload: dict[str, Any],
    *,
    socket_path: str | None = None,
    start_timeout_s: float = START_TIMEOUT_S,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Send one execution request to the warm-exec daemon, retrying once on stale socket."""
    path = socket_path or _socket_path()
    timeout_s = float(payload.get("timeout_s", DEFAULT_TIMEOUT_S))
    io_timeout = max(5.0, min(timeout_s, MAX_TIMEOUT_S) + 10.0)

    last_err: Exception | None = None
    # Only retry pre-dispatch failures (stale socket / broken pipe before the
    # daemon received the request). Never retry recv_frame failures (EOFError,
    # ConnectionResetError, TimeoutError) where the script may already be running.
    pre_dispatch_retryable = (
        ConnectionRefusedError,
        FileNotFoundError,
        BrokenPipeError,
    )
    for attempt in range(2):
        sock: socket.socket | None = None
        try:
            sock = ensure_daemon(
                path, start_timeout_s=start_timeout_s, extra_args=extra_args
            )
            sock.settimeout(io_timeout)
            try:
                send_frame(sock, payload)
            except pre_dispatch_retryable as exc:
                last_err = exc
                if attempt == 0:
                    continue
                raise
            return recv_frame(sock, max_bytes=MAX_OUTPUT_BYTES * 2 + 65536)
        except (ConnectionRefusedError, FileNotFoundError) as exc:
            last_err = exc
            if attempt == 0:
                continue
            raise
        finally:
            if sock is not None:
                sock.close()
    raise RuntimeError(f"e2e warm-exec daemon call failed: {last_err}")


def _validate_payload(body: bytes) -> tuple[dict[str, Any] | None, str | None]:
    if len(body) > MAX_REQUEST_BYTES:
        return None, f"payload exceeds {MAX_REQUEST_BYTES} bytes"
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"invalid JSON payload: {exc}"
    if not isinstance(data, dict):
        return None, "request body must be a JSON object"
    code = data.get("code")
    if not isinstance(code, str) or not code:
        return None, "'code' must be a non-empty string"

    filename = data.get("filename", "<e2e-warm-exec>")
    if not isinstance(filename, str):
        return None, "'filename' must be a string"

    argv = data.get("argv", [])
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        return None, "'argv' must be a list of strings"

    env = data.get("env", {})
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in env.items()
    ):
        return None, "'env' must be an object mapping strings to strings or null"

    stdin = data.get("stdin", "")
    if not isinstance(stdin, str):
        return None, "'stdin' must be a string"

    cwd = data.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        return None, "'cwd' must be a string or null"

    raw_timeout = data.get("timeout_s", DEFAULT_TIMEOUT_S)
    if (
        isinstance(raw_timeout, bool)
        or not isinstance(raw_timeout, (int, float))
        or not math.isfinite(raw_timeout)
        or raw_timeout <= 0
    ):
        return None, "'timeout_s' must be a positive finite number"
    timeout_s = max(0.1, min(float(raw_timeout), MAX_TIMEOUT_S))

    return {
        "code": code,
        "filename": filename,
        "argv": argv,
        "env": env,
        "stdin": stdin,
        "cwd": cwd,
        "timeout_s": timeout_s,
    }, None


@method_decorator(csrf_exempt, name="dispatch")
class E2EWarmExecView(View):
    """Execute a test seed script inside a pre-forked Django child process."""

    def post(self, request):
        if getattr(settings, "ROOT_URLCONF", None) != "tfc.urls_e2e":
            return JsonResponse(
                {"error": "warm-exec is only enabled under tfc.urls_e2e"},
                status=404,
            )
        payload, error = _validate_payload(request.body)
        if error is not None or payload is None:
            return JsonResponse({"error": error or "invalid request"}, status=400)
        try:
            result = call_daemon(payload)
        except Exception as exc:
            return JsonResponse(
                {"error": f"warm-exec daemon unavailable: {exc}"},
                status=503,
            )
        return JsonResponse(result, status=200)
