"""HTTP service hosting per-reading kit ModelRoute sessions on the E2E stack.

mock-daytona posts each held reading's secrets file and command to POST /sessions;
E2E flows drive scripted model calls through POST /sessions/<sandboxId>/calls and
tear down with DELETE /sessions/<sandboxId>. Never returns or logs raw secrets.
"""

from __future__ import annotations

import json
import os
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


class _Session:
    def __init__(self, sandbox_id: str, init_payload: dict[str, Any]) -> None:
        self.sandbox_id = sandbox_id
        self.created_at = time.monotonic()
        self._lock = threading.Lock()
        self._closed = False
        self._proc = subprocess.Popen(
            [sys.executable, WORKER_PATH],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        try:
            self.metadata = self._exchange(init_payload)
        except Exception:
            self.close()
            raise

    def _exchange(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._closed or self._proc.poll() is not None:
                raise RuntimeError("reading-route worker is not running")
            assert self._proc.stdin is not None
            assert self._proc.stdout is not None
            self._proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
            self._proc.stdin.flush()
            line = self._proc.stdout.readline()
            if not line:
                err = ""
                if self._proc.stderr is not None:
                    err = self._proc.stderr.read().strip()[-500:]
                raise RuntimeError(f"reading-route worker exited unexpectedly: {err}")
            return json.loads(line)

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
                    self._proc.stdin.write('{"op":"close"}\n')
                    self._proc.stdin.flush()
                    self._proc.wait(timeout=3)
            except Exception:  # noqa: BLE001 - best-effort graceful shutdown before kill
                self._proc.kill()
            if self._proc.poll() is None:
                self._proc.kill()
                try:
                    self._proc.wait(timeout=3)
                except OSError:
                    return
                except Exception:  # noqa: BLE001 - process teardown already killed
                    return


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
