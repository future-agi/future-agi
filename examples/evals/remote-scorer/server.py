"""A Future AGI remote scorer, stdlib only.

Future AGI POSTs each row as JSON to your URL and signs it:
  X-FutureAGI-Signature: sha256=<hex>[,sha256=<hex>]
  sha256=<hex> is the hex HMAC-SHA256 of the raw request body with your
  signing secret; a second signature is sent while a secret rotates.
This server checks the signature (either signature, any secret you pass) and
answers {"score", "reason"} by its own rule: an order id like A-1234 in the
output scores 0.7, anything else 0.2.

  python3 -I server.py --secret <secret> [--secret <old secret>] [--port 8787]
  python3 -I server.py --self-test
Flags for trying failures: --answer <n> (always answer that score, e.g. 1.4)
and --fail-first <k> (503 for the first k requests).
"""

import argparse
import hashlib
import hmac
import json
import re
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SIGNATURE_PREFIX = "sha256="
ORDER_ID = re.compile(r"A-\d{4}")


def sign(secret, body):
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


def verify(header, body, secrets):
    """None when the signature is good, else why not."""
    sigs = []
    for part in (header or "").split(","):
        candidate = part.strip()
        if candidate.startswith(SIGNATURE_PREFIX) and candidate != SIGNATURE_PREFIX:
            sigs.append(candidate)
    if not sigs:
        return "missing signature"
    expected = [sign(secret, body).encode("utf-8") for secret in secrets]
    matched = False
    for good in expected:
        for candidate in sigs:
            if hmac.compare_digest(good, candidate.encode("utf-8")):
                matched = True
    if matched:
        return None
    return "signature does not match"


def score(payload, answer=None):
    if answer is not None:
        return {"score": answer, "reason": "fixed answer (--answer)"}
    output = str(payload.get("output") or "")
    found = ORDER_ID.search(output)
    if found:
        return {"score": 0.7, "reason": f"names order id {found.group(0)}"}
    return {"score": 0.2, "reason": "names no order id"}


def make_handler(secrets, answer=None, fail_first=0):
    state = {"seen": 0}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, obj):
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self):  # CORS preflight
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                self.headers.get("Access-Control-Request-Headers", "*"),
            )
            self.end_headers()

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"error": "invalid Content-Length"})
            if length < 0:
                return self._send(400, {"error": "invalid Content-Length"})
            body = self.rfile.read(length)
            with lock:
                state["seen"] += 1
                n = state["seen"]
            if n <= fail_first:
                return self._send(
                    503, {"error": f"failing the first {fail_first} requests"}
                )
            signature_header = ",".join(
                self.headers.get_all("X-FutureAGI-Signature") or ()
            )
            why = verify(signature_header, body, secrets) if secrets else None
            if why:
                return self._send(401, {"error": why})
            try:
                payload = json.loads(body)
            except ValueError:
                return self._send(400, {"error": "body is not JSON"})
            if not isinstance(payload, dict):
                return self._send(400, {"error": "body must be a JSON object"})
            self._send(200, score(payload, answer))

        def log_message(self, *a):
            pass

    return Handler


def self_test():
    secret, old = "a" * 64, "b" * 64
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler([secret, old]))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/score"

    def post(body, header=None):
        headers = {"Content-Type": "application/json"}
        if header is not None:
            headers["X-FutureAGI-Signature"] = header
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    body = json.dumps(
        {
            "inputs": {"question": "Where is my order A-1234?"},
            "output": "Order A-1234 ships Monday",
        },
        separators=(",", ":"),
    ).encode()
    try:
        checks = [
            (post(body, sign(secret, body)), (200, 0.7)),
            (post(body, f"{sign('c' * 64, body)},{sign(old, body)}"), (200, 0.7)),
            (post(body.replace(b"A-1234", b"later"), sign(secret, body)), (401, None)),
            (post(body, None), (401, None)),
            (post(body, "t=1700000000,v1=" + "0" * 64), (401, None)),
        ]
        for (status, data), (want, want_score) in checks:
            assert status == want, (status, data)
            assert want_score is None or data["score"] == want_score, data
        assert score({"output": "no id here"})["score"] == 0.2
    finally:
        srv.shutdown()
        srv.server_close()
    print(
        "self-test ok: good signature, rotation (either sha256), tampered body, "
        "missing signature, and legacy t/v1 format rejected"
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument(
        "--secret",
        action="append",
        default=[],
        help="signing secret; pass twice while rotating",
    )
    ap.add_argument("--answer", type=float)
    ap.add_argument("--fail-first", type=int, default=0)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not a.secret:
        print("no --secret: signatures are not checked", file=sys.stderr)
    srv = ThreadingHTTPServer(
        ("127.0.0.1", a.port), make_handler(a.secret, a.answer, a.fail_first)
    )
    print(f"scoring on http://127.0.0.1:{a.port}/score")
    srv.serve_forever()


if __name__ == "__main__":
    main()
