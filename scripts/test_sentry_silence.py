"""Exercise the monitor against a recording local Sentry server (no external requests)."""

import io
import json
import threading
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import sentry_silence

NOW = datetime(2026, 11, 29, 0, 17, tzinfo=UTC)
END = NOW.replace(minute=10)
START = END - timedelta(hours=1)
ENV = {
    "SENTRY_ORG": "fake-org",
    "SENTRY_STATS_TOKEN": "fake-token",
    "SENTRY_BACKEND_PROJECT_ID": "111",
    "SENTRY_FRONTEND_PROJECT_ID": "222",
}
FIELD = "sum(quantity)"


def stats(n):
    return {
        "start": START.isoformat(),
        "end": END.isoformat(),
        "intervals": [
            (START + timedelta(minutes=i * 10)).isoformat() for i in range(6)
        ],
        "groups": [{"by": {}, "totals": {FIELD: n}, "series": {FIELD: [0] * 5 + [n]}}],
    }


class Fake(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        self.server.calls.append((url.path, params, self.headers.get("Authorization")))
        status, body = self.server.responses[params["project"][0]]
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/redirected")
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

    def log_message(self, *args):
        pass


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), Fake)
        self.server.calls = []
        self.server.responses = {"111": (200, stats(3)), "222": (200, stats(2))}
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def check(self, status, *messages, env=ENV):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = sentry_silence.main(
                env, NOW, origin=f"http://127.0.0.1:{self.server.server_port}"
            )
        self.assertEqual(code, status, buf.getvalue())
        for message in messages:
            self.assertIn(message, buf.getvalue())
        self.assertNotIn("fake-token", buf.getvalue())
        self.assertNotIn("private error", buf.getvalue())
        return buf.getvalue()

    def test_exact_requests_per_project(self):
        self.check(0, "HEALTHY core-backend: 3", "HEALTHY frontend: 2")
        for project, request in zip(["111", "222"], self.server.calls, strict=True):
            self.assertEqual(
                request,
                (
                    "/api/0/organizations/fake-org/stats_v2/",
                    {
                        "project": [project],
                        "category": ["error"],
                        "outcome": ["accepted"],
                        "field": [FIELD],
                        "interval": ["10m"],
                        "start": ["2026-11-28T23:10:00Z"],
                        "end": ["2026-11-29T00:10:00Z"],
                    },
                    "Bearer fake-token",
                ),
            )

    def test_zero_despite_activity_in_other_project(self):
        self.server.responses["111"] = 200, stats(0)
        self.check(1, "SILENT core-backend: 0", "HEALTHY frontend: 2")

    def test_missing_invalid_and_dropped_only_are_not_zero(self):
        bodies = [
            b"bad json",
            {},
            {**stats(0), "intervals": dict.fromkeys(stats(0)["intervals"])},
            {key: value for key, value in stats(0).items() if key != "groups"},
        ]
        for key in ("intervals", "groups"):
            b = stats(0)
            b[key] += b[key][-1:]
            bodies.append(b)
        for key, value in (
            ("start", END.isoformat()),
            ("end", START.isoformat()),
            ("intervals", []),
        ):
            bodies.append({**stats(0), "groups": [], key: value})
        b = stats(0)
        b["groups"][0]["by"]["outcome"] = "rate_limited"
        bodies.append(b)
        for values in ([], [True], [-1], [None], [10], [0, 0]):
            b = stats(0)
            b["groups"][0]["series"][FIELD] = values
            bodies.append(b)
        for i, body in enumerate(bodies):
            with self.subTest(case=i):
                self.server.responses["111"] = 200, body
                self.assertNotIn(
                    "SILENT",
                    self.check(2, "UNAVAILABLE core-backend", "HEALTHY frontend"),
                )

    def test_missing_aggregate_is_not_zero(self):
        self.server.responses["111"] = 200, {**stats(0), "groups": []}
        self.check(2, "UNAVAILABLE core-backend", "HEALTHY frontend: 2")

    def test_api_failure_not_masked_by_silence(self):
        self.server.responses["222"] = 200, stats(0)
        for status in (302, 401, 403, 404, 429, 500):
            with self.subTest(status=status):
                self.server.calls.clear()
                self.server.responses["111"] = status, b"private error"
                self.check(
                    2,
                    f"UNAVAILABLE core-backend: Sentry HTTP {status}",
                    "SILENT frontend",
                )
                self.assertEqual(len(self.server.calls), 2)

    def test_misconfiguration_cannot_query_all_projects(self):
        for overrides in (
            {"SENTRY_STATS_TOKEN": ""},
            {"SENTRY_FRONTEND_PROJECT_ID": "111"},
        ):
            self.check(2, "UNAVAILABLE", env={**ENV, **overrides})
            self.assertFalse(self.server.calls)
        self.check(
            2,
            "UNAVAILABLE core-backend",
            "HEALTHY frontend",
            env={**ENV, "SENTRY_BACKEND_PROJECT_ID": "-1"},
        )
        self.assertEqual([q["project"] for _, q, _ in self.server.calls], [["222"]])


if __name__ == "__main__":
    unittest.main()
