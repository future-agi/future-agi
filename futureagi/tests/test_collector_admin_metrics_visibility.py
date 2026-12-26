"""Regression tests for Standalone collector busy-refusal admin visibility."""

from __future__ import annotations

import http.server
import json
import os
import re
import shlex
import socketserver
import subprocess
import sys
import threading
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALLATION_MD = REPO_ROOT / "INSTALLATION.md"
COMPOSE_YML = REPO_ROOT / "docker-compose.yml"

_ADMIN_TOKEN = "synthetic-collector-admin-token-0123456789abcdef"


def _extract_standalone_metrics_block() -> str:
    text = INSTALLATION_MD.read_text(encoding="utf-8")
    marker = "To inspect busy refusals on Standalone,"
    start = text.index(marker)
    end = text.index("### Distributed (at scale)", start)
    return text[start:end]


def _start_fake_collector_admin_server():
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _authorized(self) -> bool:
            return self.headers.get("Authorization") == f"Bearer {_ADMIN_TOKEN}"

        def do_GET(self):  # noqa: N802
            if self.path == "/metrics":
                if not self._authorized():
                    body = b'{"error":"unauthorized"}\n'
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = (
                    b"# HELP fi_collector_busy_refusals_total Busy 503 refusals.\n"
                    b"# TYPE fi_collector_busy_refusals_total counter\n"
                    b"fi_collector_busy_refusals_total 7\n"
                    b"# HELP fi_collector_ingest_rejected_total Rejected ingest requests.\n"
                    b"# TYPE fi_collector_ingest_rejected_total counter\n"
                    b'fi_collector_ingest_rejected_total{reason="server_busy"} 7\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/healthz":
                payload = (
                    {"status": "ok", "busy_refusals_total": 7, "batches_written": 12}
                    if self._authorized()
                    else {"status": "ok"}
                )
                body = (json.dumps(payload) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.end_headers()

    class ReusableServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    server = ReusableServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def test_installation_md_documents_python_admin_token_scrape_without_curl():
    block = _extract_standalone_metrics_block()
    assert "curl" not in block.split("```bash", 1)[1]
    assert "FI_COLLECTOR_ADMIN_TOKEN" in block
    assert "Authorization" in block and "Bearer" in block
    assert "fi_collector_(busy_refusals|ingest_rejected)_total" in block

    compose_text = COMPOSE_YML.read_text(encoding="utf-8")
    assert "FI_ADMIN_ADDR: 127.0.0.1:9464" in compose_text
    assert "FI_COLLECTOR_ADMIN_TOKEN: ${FI_COLLECTOR_ADMIN_TOKEN:-}" in compose_text


def test_documented_python_commands_execute_against_authenticated_collector_admin_endpoint():
    block = _extract_standalone_metrics_block()
    fence = re.search(r"```bash\n(.*?)```", block, re.DOTALL)
    assert fence is not None
    commands = [line.strip() for line in fence.group(1).splitlines() if line.strip()]
    assert len(commands) == 2

    server, port = _start_fake_collector_admin_server()
    try:
        env = os.environ.copy()
        env["FI_COLLECTOR_ADMIN_TOKEN"] = _ADMIN_TOKEN

        # Command 1: /metrics scrape filtered for busy refusals
        metrics_line = commands[0].split("|", 1)[0].strip()
        tokens = shlex.split(metrics_line)
        assert tokens[:5] == ["docker", "compose", "exec", "app", "python"]
        py_code = tokens[tokens.index("-c") + 1].replace(
            "127.0.0.1:9464", f"127.0.0.1:{port}"
        )

        res_ok = subprocess.run(
            [sys.executable, "-c", py_code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_ok.returncode == 0, res_ok.stderr
        assert "fi_collector_busy_refusals_total 7" in res_ok.stdout
        assert (
            'fi_collector_ingest_rejected_total{reason="server_busy"} 7'
            in res_ok.stdout
        )

        # Wrong token fails closed with HTTP 401
        bad_env = os.environ.copy()
        bad_env["FI_COLLECTOR_ADMIN_TOKEN"] = "wrong-token"
        res_unauth = subprocess.run(
            [sys.executable, "-c", py_code],
            env=bad_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_unauth.returncode != 0
        assert "401" in res_unauth.stderr

        # Command 2: authenticated /healthz returns detailed diagnostics
        health_tokens = shlex.split(commands[1])
        assert health_tokens[:5] == ["docker", "compose", "exec", "app", "python"]
        health_code = health_tokens[health_tokens.index("-c") + 1].replace(
            "127.0.0.1:9464", f"127.0.0.1:{port}"
        )
        res_health = subprocess.run(
            [sys.executable, "-c", health_code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_health.returncode == 0, res_health.stderr
        payload = json.loads(res_health.stdout)
        assert payload["status"] == "ok"
        assert payload["busy_refusals_total"] == 7
    finally:
        server.shutdown()
        server.server_close()
