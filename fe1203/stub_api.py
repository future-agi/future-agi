"""Stub backend for the fe1202 frontend bench (stdlib only; run with python3 -I).

Usage: stub_api.py --cell <cell_id> --log <jsonl path>
Binds 127.0.0.1:<cells.json stub_port>. The cell selects the project-detail and list delays.

Every request is appended to the log as one JSON line:
  {"m","path","query","code","cls","route","recv","sent","origin","auth","body_sha256","body"}
  recv/sent are epoch ms (server receive / response written). cls is one of:
    known     a route below with a crafted response
    declined  a route the measured pages are known to call whose response does not gate the measured
              content; answered 404 {"detail":"Not found."}, exactly what the earlier kit2 stub's
              catch-all answered for every such call (pages rendered and LCP landed on grid rows there)
    ws        the WebSocket upgrade on /ws/connect/ (accepted, held open, no frames sent)
    preflight a CORS OPTIONS request (any path)
    harness   /__harness/health (the walk script's readiness probe; never requested by the app)
    unknown   anything else: 404 {"detail":"Not found."}; one UNKNOWN on a walk makes that walk INVALID
              and the dry run STOPs on any.
The startup line "READY <port>" goes to stdout after the socket is bound.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "cells.json"), encoding="utf-8") as _f:
    CFG = json.load(_f)

ap = argparse.ArgumentParser()
ap.add_argument("--cell", required=True)
ap.add_argument("--log", required=True)
ARGS = ap.parse_args()
CELL = next((c for c in CFG["cells"] if c["id"] == ARGS.cell), None)
if CELL is None:
    print(f"unknown cell {ARGS.cell}", file=sys.stderr)
    sys.exit(2)
DETAIL_MS = int(CELL["detail_ms"])
LIST_MS = int(CELL["list_ms"])
VOICE_MS = LIST_MS
PORT = int(CFG["stub_port"])
TOKEN = CFG["token"]
LOG = ARGS.log
WS_HOLD_S = 180
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OBSERVE_ID = CFG["fixtures"]["observe"]
SIM_ID = CFG["fixtures"]["simulator"]
SOURCES = {OBSERVE_ID: "observe", SIM_ID: "simulator"}

lock = threading.Lock()

ORG_ID = "00000000-0000-4000-8000-000000000002"
WS_ID = "00000000-0000-4000-8000-000000000003"
USER = {
    "id": "00000000-0000-4000-8000-000000000001", "email": "speed@example.com", "name": "Speed Test",
    "organization": {"id": ORG_ID, "name": "Speed Org", "display_name": "Speed Org"},
    "organization_role": "Owner", "default_workspace_id": WS_ID, "default_workspace_role": "Owner",
    "requires_org_setup": False, "remember_me": False,
}
UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def trace_rows(project_id):
    out = []
    base = 1764460800  # fixed timestamps: identical bytes on every walk
    for i in range(30):
        tid = str(uuid.UUID(int=(0xABC << 100) + i))
        out.append({
            "trace_id": tid, "id": tid, "project_id": project_id,
            "trace_name": f"customer-support-agent run {i:02d}",
            "input": f"User asked about order #{10000 + i}: where is my package and can I change the delivery address?",
            "output": "I checked the order status. The package left the warehouse yesterday; the address can be changed until it reaches the local depot.",
            "start_time": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(base - i * 97)),
            "status": "OK" if i % 7 else "ERROR", "latency": 1200 + i * 37, "total_tokens": 900 + i * 11,
            "prompt_tokens": 700 + i * 9, "completion_tokens": 200 + i * 2, "cost": round(0.0021 + i * 0.0001, 6),
            "model": "gpt-4o-mini", "provider": "openai", "tags": ["prod"], "user_id": f"user-{i % 5}",
            "session_id": f"session-{i // 3}",
        })
    return out


TRACE_CONFIG = [{"id": c, "name": n, "is_visible": v} for c, n, v in [
    ("trace_name", "Trace Name", True), ("input", "Input", True), ("output", "Output", True),
    ("start_time", "Timestamp", True), ("status", "Status", True), ("latency", "Latency", True),
    ("total_tokens", "Tokens", True), ("cost", "Total Cost", True), ("model", "Model", True),
    ("tags", "Tags", True), ("user_id", "User Id", True), ("trace_id", "Trace Id", False)]]

VOICE_CALLS = [{
    "call_id": str(uuid.UUID(int=(0xCA11 << 100) + i)), "id": str(uuid.UUID(int=(0xCA11 << 100) + i)),
    "trace_id": str(uuid.UUID(int=(0xCA11 << 100) + i)), "status": "completed",
    "call_name": f"voice-call-row {i:02d}", "call_summary": f"voice-call-row {i:02d} summary",
    "name": f"voice-call-row {i:02d}", "customer_name": f"voice-call-row {i:02d}",
    "phone_number": f"+1555000{i:04d}", "duration_seconds": 60 + i, "start_time": "2026-11-29T10:00:00.000Z",
    "transcript": [{"role": "user", "content": f"voice-call-row {i:02d} transcript"}]} for i in range(10)]

GRAPH = {"status": True, "result": {
    "metric_name": "latency", "name": "Latency", "query_complete": True, "query_status": "complete",
    "query_sampled": False, "data": [
        {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(1764460800 - (23 - h) * 3600)),
         "value": 1200 + (h * 53) % 400, "primary_traffic": 40 + (h * 7) % 30} for h in range(24)]}}


def project_detail(pid):
    return {"status": True, "result": {
        "id": pid, "model_type": "GenerativeLLM", "name": f"Speed {SOURCES[pid]} project",
        "trace_type": "observe", "metadata": {}, "organization": ORG_ID, "workspace": WS_ID,
        "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-01T00:00:00Z", "config": [],
        "source": SOURCES[pid], "session_config": [], "sampling_contact_attribute": None, "tags": [],
        "sampling_rate": 1.0}}


# Exact-path routes with crafted responses: path -> (delay_ms, body). Delays for side calls are the
# kit2 stub's "prod-like p50" values; deployment-info / user-info / organizations are this harness's
# choice (declared in README / rule.txt).
SIDE = {
    "/api/deployment-info/": (150, {"status": True, "result": {"mode": "cloud"}}),
    "/api/capabilities/": (150, {"features": {}}),
    "/tracer/saved-views/": (380, {"status": True, "result": {"custom_views": []}}),
    "/tracer/project/list_project_ids/": (300, {"status": True, "result": {"projects": [
        {"id": k, "name": f"Speed {v} project", "trace_type": "observe"} for k, v in SOURCES.items()]}}),
    "/tracer/trace/get_graph_methods/": (450, GRAPH),
    "/tracer/observation-span/get_graph_methods/": (450, GRAPH),
    "/accounts/organizations/": (200, {"status": True, "result": {"organizations": [
        {"id": ORG_ID, "name": "Speed Org", "display_name": "Speed Org", "is_selected": True, "role": "Owner"}]}}),
    # Public config read by RegionSelect (first element of the login and register form stacks). The body is the
    # hosted-US response recorded in frontend/src/components/__tests__/RegionSelect.test.jsx (28 Nov): cloud with
    # two regions, so the "Data Region" select renders and shifts the form as in production. A 404 here would
    # hide it in every tree. Delay: this harness's choice (as deployment-info).
    "/accounts/config/": (150, {"status": True, "result": {
        "cloud": True, "region": "us", "available_regions": [
            {"code": "us", "label": "US (Ohio)", "app_url": "https://app.futureagi.com"},
            {"code": "eu", "label": "EU (Frankfurt)", "app_url": "https://eu.futureagi.com"}]}}),
}

# Known calls of the measured pages answered 404 (see module doc). Exact paths or full-match regexes.
DECLINED_EXACT = {
    "/tracer/dashboard/metrics/", "/tracer/dashboard/filter_values/",
    "/api/traces/span-attribute-keys/", "/api/traces/span-attribute-values/", "/api/traces/span-attribute-detail/",
    "/model-hub/annotations-labels/", "/tracer/project/fetch_system_metrics/",
    "/tracer/trace/skill-projection/", "/tracer/custom-eval-config/list_custom_eval_configs/",
    "/tracer/eval-task/list_eval_tasks/", "/tracer/trace/get_eval_names/", "/tracer/trace/get_properties/",
    "/tracer/replay-session/eval-configs/", "/tracer/shared-links/", "/accounts/workspace/list/",
    "/accounts/organizations/current/", "/tracer/trace/agent_graph/", "/tracer/project/list_projects/",
    "/tracer/derived-metrics/capabilities/", "/api/host-update-status/",
    "/accounts/token/refresh/", "/tracer/users/", "/tracer/trace-annotation/get_annotation_values/",
    "/tracer/observation-span/list_spans_observe/", "/tracer/trace-session/list_sessions/",
    "/tracer/eval-task/list_eval_tasks_with_project_name/", "/api/health/clickhouse/",
}
DECLINED_RE = [re.compile(r"/tracer/project/" + UUID_RE + r"/tags/")]
DETAIL_RE = re.compile(r"/tracer/project/(" + UUID_RE + r")/")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def cors(self):
        o = self.headers.get("Origin") or "*"
        self.send_header("Access-Control-Allow-Origin", o)
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Headers", self.headers.get("Access-Control-Request-Headers") or "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,PATCH,DELETE,OPTIONS")
        self.send_header("Access-Control-Max-Age", "600")
        # Measurement aid only (full Resource Timing in the timing pass); the app never reads it.
        self.send_header("Timing-Allow-Origin", "*")
        self.send_header("Vary", "Origin")

    def record(self, code, cls, route, t0, raw=b"", client_gone=False):
        u = urlsplit(self.path)
        entry = {"m": self.command, "path": u.path, "query": u.query, "code": code, "cls": cls, "route": route,
                 "recv": t0, "sent": time.time() * 1000, "origin": self.headers.get("Origin"),
                 "auth": bool(self.headers.get("Authorization")),
                 "body_sha256": hashlib.sha256(raw).hexdigest() if raw else None,
                 "body": raw.decode("utf-8", "replace")[:2000] if raw else None,
                 "client_gone": client_gone}
        with lock, open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    def reply(self, code, body, t0, cls, route, raw=b""):
        data = json.dumps(body).encode()
        gone = False
        try:
            self.send_response(code)
            self.cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # The browser aborted the request (e.g. a superseded list read); still logged.
            gone = True
            self.close_connection = True
        self.record(code, cls, route, t0, raw, client_gone=gone)

    def do_OPTIONS(self):
        t0 = time.time() * 1000
        self.send_response(204)
        self.cors()
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.record(204, "preflight", "OPTIONS", t0)

    def ws_accept(self, t0):
        key = self.headers.get("Sec-WebSocket-Key") or ""
        offered = [p.strip() for p in (self.headers.get("Sec-WebSocket-Protocol") or "").split(",") if p.strip()]
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        if "fi.auth.v1" in offered:
            self.send_header("Sec-WebSocket-Protocol", "fi.auth.v1")
        self.end_headers()
        self.wfile.flush()
        self.record(101, "ws", "/ws/connect/", t0)
        self.close_connection = True
        # Hold the socket open (as the real server does) and discard client frames (heartbeat pings).
        try:
            self.connection.settimeout(1.0)
            end = time.time() + WS_HOLD_S
            while time.time() < end:
                try:
                    if not self.connection.recv(4096):
                        break
                except socket.timeout:
                    continue
        except OSError:
            pass

    def handle_any(self):
        t0 = time.time() * 1000
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        u = urlsplit(self.path)
        p = u.path
        if p == "/__harness/health":
            return self.reply(200, {"ok": True, "cell": CELL["id"]}, t0, "harness", p)
        if p == "/ws/connect/" and (self.headers.get("Upgrade") or "").lower() == "websocket":
            return self.ws_accept(t0)
        if p == "/accounts/user-info/":
            time.sleep(0.1)
            if (self.headers.get("Authorization") or "") == f"Bearer {TOKEN}":
                return self.reply(200, USER, t0, "known", p, raw)
            return self.reply(401, {"detail": "Authentication credentials were not provided."}, t0, "known", p, raw)
        m = DETAIL_RE.fullmatch(p)
        if m and self.command == "GET":
            pid = m.group(1)
            if pid in SOURCES:
                time.sleep(DETAIL_MS / 1000)
                return self.reply(200, project_detail(pid), t0, "known", "/tracer/project/{id}/", raw)
            return self.reply(404, {"detail": "Not found."}, t0, "unknown", "/tracer/project/{id}/", raw)
        if p == "/tracer/trace/list_traces_of_session/":
            time.sleep(LIST_MS / 1000)
            pid = ""
            try:
                body = json.loads(raw or b"{}")
                pid = body.get("project_id") or ""
            except (ValueError, AttributeError):
                pid = ""
            pid = pid or (parse_qs(u.query).get("project_id") or [""])[0]
            return self.reply(200, {"status": True, "result": {
                "metadata": {"total_rows": 300, "total_rows_exact": 300, "has_more": False, "query_complete": True,
                             "query_status": "complete", "query_sampled": False, "skill_links_exist": True},
                "table": trace_rows(pid), "config": TRACE_CONFIG}}, t0, "known", p, raw)
        if p == "/tracer/trace/list_voice_calls/":
            time.sleep(VOICE_MS / 1000)
            return self.reply(200, {"count": 10, "total_pages": 1, "current_page": 1, "total_matching": 10,
                                    "total_count": 10, "has_more": False, "next_cursor": None,
                                    "query_complete": True, "query_status": "complete",
                                    "results": VOICE_CALLS, "config": []}, t0, "known", p, raw)
        side = SIDE.get(p)
        if side:
            time.sleep(side[0] / 1000)
            return self.reply(200, side[1], t0, "known", p, raw)
        if p in DECLINED_EXACT or any(r.fullmatch(p) for r in DECLINED_RE):
            return self.reply(404, {"detail": "Not found."}, t0, "declined", p, raw)
        return self.reply(404, {"detail": "Not found."}, t0, "unknown", p, raw)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any


def main():
    srv = Server(("127.0.0.1", PORT), H)
    print(f"READY {PORT} cell={CELL['id']} detail={DETAIL_MS} list={LIST_MS} log={LOG}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
