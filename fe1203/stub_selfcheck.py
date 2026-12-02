"""stub_selfcheck.py: exercise stub_api.py once before any build (stdlib only; python3 -I).

Starts the stub for cell inapp-first-d400 (400 ms detail, 2600 ms list) with a scratch log, sends one request of
every class, checks status codes, bodies, delays, CORS headers, the WebSocket handshake and the log classes.
Writes results/stub_selfcheck.json. Exit 0 only if every check passed; the stub is always stopped.
"""
import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "cells.json"), encoding="utf-8"))
PORT = CFG["stub_port"]
API = f"http://127.0.0.1:{PORT}"
OUT = "/srv/c/results/stub_selfcheck.json"
LOG = "/srv/c/results/server/stub-selfcheck.jsonl"
os.makedirs(os.path.dirname(LOG), exist_ok=True)
if os.path.exists(LOG):
    os.remove(LOG)

checks = []


def check(name, ok, detail=""):
    checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:500]})
    print(("PASS " if ok else "FAIL ") + name + (f" ({detail})" if detail and not ok else ""), flush=True)


def req(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(API + path, data=data, method=method, headers=headers or {})
    if data is not None:
        r.add_header("Content-Type", "application/json")
    t0 = time.time()
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read(), (time.time() - t0) * 1000
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read(), (time.time() - t0) * 1000


proc = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "stub_api.py"), "--cell", "inapp-first-d400",
                         "--log", LOG], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
try:
    ready = False
    for _ in range(50):
        try:
            st, _h, _b, _ms = req("GET", "/__harness/health")
            if st == 200:
                ready = True
                break
        except OSError:
            pass
        time.sleep(0.1)
    check("stub ready", ready)
    if ready:
        obs = CFG["fixtures"]["observe"]
        sim = CFG["fixtures"]["simulator"]
        origin = {"Origin": "http://127.0.0.1:8101"}
        st, h, b, ms = req("GET", "/api/deployment-info/", headers=origin)
        check("deployment-info 200 cloud", st == 200 and json.loads(b)["result"]["mode"] == "cloud", (st, b[:100]))
        check("CORS echo", h.get("Access-Control-Allow-Origin") == "http://127.0.0.1:8101", h.get("Access-Control-Allow-Origin"))
        st, h, b, ms = req("GET", "/accounts/user-info/")
        check("user-info 401 without token", st == 401, st)
        st, h, b, ms = req("GET", "/accounts/user-info/", headers={"Authorization": f"Bearer {CFG['token']}"})
        check("user-info 200 with token", st == 200 and json.loads(b)["organization"]["id"], (st, b[:100]))
        st, h, b, ms = req("GET", f"/tracer/project/{obs}/")
        check("detail observe 200 >=400ms", st == 200 and json.loads(b)["result"]["source"] == "observe" and ms >= 390, (st, round(ms)))
        st, h, b, ms = req("GET", f"/tracer/project/{sim}/")
        check("detail simulator 200", st == 200 and json.loads(b)["result"]["source"] == "simulator", st)
        st, h, b, ms = req("POST", "/tracer/trace/list_traces_of_session/", body={"project_id": obs})
        j = json.loads(b)
        check("trace list 200 30 rows >=2600ms", st == 200 and len(j["result"]["table"]) == 30 and ms >= 2590
              and "customer-support-agent run 00" in b.decode(), (st, round(ms)))
        st, h, b, ms = req("POST", "/tracer/trace/list_voice_calls/", body={"project_id": sim})
        check("voice list 200 10 rows", st == 200 and len(json.loads(b)["results"]) == 10, st)
        st, h, b, ms = req("OPTIONS", "/tracer/saved-views/", headers={**origin, "Access-Control-Request-Headers": "authorization"})
        check("preflight 204", st == 204 and h.get("Access-Control-Allow-Headers") == "authorization", (st, h.get("Access-Control-Allow-Headers")))
        st, h, b, ms = req("GET", "/tracer/saved-views/?project_id=" + obs)
        check("saved views 200", st == 200 and json.loads(b)["result"]["custom_views"] == [], st)
        st, h, b, ms = req("GET", "/accounts/config/")
        check("accounts config 200 cloud 2 regions", st == 200 and json.loads(b)["result"]["cloud"] is True
              and len(json.loads(b)["result"]["available_regions"]) == 2, (st, b[:100]))
        st, h, b, ms = req("GET", "/tracer/dashboard/metrics/")
        check("declined 404", st == 404, st)
        st, h, b, ms = req("GET", "/definitely/not/a/route/")
        check("unknown 404", st == 404, st)
        # WebSocket handshake on /ws/connect/ with the app's subprotocol offer.
        key = base64.b64encode(os.urandom(16)).decode()
        s = socket.create_connection(("127.0.0.1", PORT), timeout=5)
        s.sendall((f"GET /ws/connect/?organization_id=x HTTP/1.1\r\nHost: 127.0.0.1:{PORT}\r\nUpgrade: websocket\r\n"
                   f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                   f"Sec-WebSocket-Protocol: fi.auth.v1, bearer.x\r\nOrigin: http://127.0.0.1:8101\r\n\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = s.recv(4096)
            if not chunk:
                break
            resp += chunk
        s.close()
        want = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        text = resp.decode("latin-1")
        check("ws 101 + accept + protocol", text.startswith("HTTP/1.1 101") and want in text and "fi.auth.v1" in text, text[:200])
        time.sleep(0.5)
        entries = [json.loads(line) for line in open(LOG, encoding="utf-8")]
        classes = {}
        for e in entries:
            classes.setdefault(e["cls"], 0)
            classes[e["cls"]] += 1
        check("log classes", all(classes.get(c, 0) >= 1 for c in ["known", "declined", "unknown", "preflight", "ws", "harness"]), classes)
        unk = [e["path"] for e in entries if e["cls"] == "unknown"]
        check("only the probe path is unknown", unk == ["/definitely/not/a/route/"], unk)
        check("recv/sent recorded", all(isinstance(e["recv"], float) and e["sent"] >= e["recv"] for e in entries))
finally:
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    print("stub output:", (out or "")[-2000:])

ok = bool(checks) and all(c["ok"] for c in checks)
with open(OUT, "w", encoding="utf-8") as f:
    json.dump({"ok": ok, "checks": checks}, f, indent=1)
sys.exit(0 if ok else 1)
