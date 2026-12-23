"""HTTP service hosting per-reading kit ModelRoute sessions on the E2E stack.

mock-daytona posts each held reading's secrets file and command to POST /sessions;
E2E flows drive scripted model calls through POST /sessions/<sandboxId>/calls and
tear down with DELETE /sessions/<sandboxId>. Never returns or logs raw secrets.
"""

from __future__ import annotations

import collections
import contextlib
import json
import os
import select
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

PORT = int(os.environ.get("PORT", "8080"))
PLATFORM_URL = os.environ.get("PLATFORM_URL", "http://backend")
WORKER_PATH = str(Path(__file__).resolve().with_name("worker.py"))
SESSION_TTL_SECONDS = 300.0
EXCHANGE_TIMEOUT_SECONDS = float(
    os.environ.get("READING_ROUTE_EXCHANGE_TIMEOUT_SECONDS", "90")
)
_STDERR_TAIL_LINES = 32


class _Session:
    def __init__(
        self,
        sandbox_id: str,
        init_payload: dict[str, Any],
        *,
        worker_path: str = WORKER_PATH,
        exchange_timeout: float = EXCHANGE_TIMEOUT_SECONDS,
    ) -> None:
        self.sandbox_id = sandbox_id
        self.created_at = time.monotonic()
        self._lock = threading.Lock()
        self._closed = False
        self._exchange_timeout = exchange_timeout
        self._stdout_buf = bytearray()
        self._stderr_tail: collections.deque[str] = collections.deque(
            maxlen=_STDERR_TAIL_LINES
        )
        self._proc = subprocess.Popen(
            [sys.executable, worker_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        try:
            self.metadata = self._exchange(init_payload)
        except Exception:
            self.close()
            raise

    def _drain_stderr(self) -> None:
        stream = self._proc.stderr
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                text = raw.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_tail.append(text)
        except OSError:
            return

    def _read_line_with_timeout(self) -> bytes:
        assert self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        deadline = time.monotonic() + self._exchange_timeout
        while True:
            nl = self._stdout_buf.find(b"\n")
            if nl != -1:
                line = bytes(self._stdout_buf[: nl + 1])
                del self._stdout_buf[: nl + 1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill_locked()
                raise TimeoutError(
                    f"reading-route worker timed out after {self._exchange_timeout:.1f}s"
                )
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                self._kill_locked()
                raise TimeoutError(
                    f"reading-route worker timed out after {self._exchange_timeout:.1f}s"
                )
            chunk = os.read(fd, 65536)
            if not chunk:
                line = bytes(self._stdout_buf)
                self._stdout_buf.clear()
                return line
            self._stdout_buf.extend(chunk)

    def _kill_locked(self) -> None:
        self._closed = True
        if self._proc.poll() is None:
            self._proc.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                self._proc.wait(timeout=3)
        self._stderr_thread.join(timeout=0.5)
        for stream in (self._proc.stdin, self._proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        if not self._stderr_thread.is_alive() and self._proc.stderr is not None:
            with contextlib.suppress(OSError):
                self._proc.stderr.close()

    def _exchange(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._closed or self._proc.poll() is not None:
                raise RuntimeError("reading-route worker is not running")
            assert self._proc.stdin is not None
            assert self._proc.stdout is not None
            encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            self._proc.stdin.write(encoded)
            self._proc.stdin.flush()
            raw_line = self._read_line_with_timeout()
            if not raw_line:
                self._stderr_thread.join(timeout=0.5)
                err = "\n".join(self._stderr_tail)[-500:]
                raise RuntimeError(f"reading-route worker exited unexpectedly: {err}")
            return json.loads(raw_line.decode("utf-8"))

    def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._exchange({"op": "call", **payload})

    def status(self) -> dict[str, Any]:
        return self._exchange({"op": "status"})

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self._proc.poll() is None and self._proc.stdin is not None:
                    self._proc.stdin.write(b'{"op":"close"}\n')
                    self._proc.stdin.flush()
                    self._proc.wait(timeout=3)
            except Exception:  # noqa: BLE001 - best-effort graceful shutdown before kill
                self._proc.kill()
            self._kill_locked()


_SESSIONS_LOCK = threading.Lock()
_SESSIONS: dict[str, _Session] = {}


def _reap_expired() -> None:
    now = time.monotonic()
    expired: list[_Session] = []
    with _SESSIONS_LOCK:
        for sid in list(_SESSIONS):
            if now - _SESSIONS[sid].created_at > SESSION_TTL_SECONDS:
                expired.append(_SESSIONS.pop(sid))
    for session in expired:
        session.close()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: object) -> None:
        return

    def _send(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise TypeError("JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        _reap_expired()
        path = urlsplit(self.path).path
        if path == "/health":
            self._send(200, {"ok": True})
            return
        if path.startswith("/sessions/"):
            sandbox_id = unquote(path.removeprefix("/sessions/").strip("/"))
            with _SESSIONS_LOCK:
                session = _SESSIONS.get(sandbox_id)
            if session is None:
                self._send(404, {"error": "session_not_found"})
                return
            try:
                self._send(
                    200,
                    {
                        "sandboxId": sandbox_id,
                        **session.metadata,
                        **session.status(),
                    },
                )
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": str(exc)})
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:
        _reap_expired()
        path = urlsplit(self.path).path
        try:
            body = self._read_json()
        except Exception as exc:  # noqa: BLE001
            self._send(400, {"error": f"invalid_json: {exc}"})
            return
        if path == "/sessions":
            sandbox_id = str(body.get("sandboxId") or "").strip()
            if not sandbox_id:
                self._send(400, {"error": "sandboxId is required"})
                return
            init_payload: dict[str, Any] = {
                "secrets": body.get("secrets") or {},
                "command": str(body.get("command") or ""),
                "platformUrl": str(body.get("platformUrl") or PLATFORM_URL),
                "swapDeadDirectGateway": bool(body.get("swapDeadDirectGateway")),
                "swapStalledDirectGateway": bool(body.get("swapStalledDirectGateway")),
            }
            if body.get("connectTimeoutSeconds") is not None:
                init_payload["connectTimeoutSeconds"] = body.get(
                    "connectTimeoutSeconds"
                )
            try:
                session = _Session(sandbox_id, init_payload)
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": str(exc)})
                return
            previous = None
            with _SESSIONS_LOCK:
                previous = _SESSIONS.pop(sandbox_id, None)
                _SESSIONS[sandbox_id] = session
            if previous is not None:
                previous.close()
            self._send(200, {"sandboxId": sandbox_id, **session.metadata})
            return
        if path.startswith("/sessions/") and path.endswith("/calls"):
            sandbox_id = unquote(
                path.removeprefix("/sessions/").removesuffix("/calls").strip("/")
            )
            with _SESSIONS_LOCK:
                session = _SESSIONS.get(sandbox_id)
            if session is None:
                self._send(404, {"error": "session_not_found"})
                return
            try:
                result = session.call(body)
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": str(exc)})
                return
            self._send(200, {"sandboxId": sandbox_id, **result})
            return
        self._send(404, {"error": "not_found"})

    def do_DELETE(self) -> None:
        path = urlsplit(self.path).path
        if path.startswith("/sessions/"):
            sandbox_id = unquote(path.removeprefix("/sessions/").strip("/"))
            with _SESSIONS_LOCK:
                session = _SESSIONS.pop(sandbox_id, None)
            if session is not None:
                session.close()
            self._send(200, {"closed": True, "sandboxId": sandbox_id})
            return
        self._send(404, {"error": "not_found"})


def main() -> int:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), _Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        with _SESSIONS_LOCK:
            sessions = list(_SESSIONS.values())
            _SESSIONS.clear()
        for session in sessions:
            session.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
