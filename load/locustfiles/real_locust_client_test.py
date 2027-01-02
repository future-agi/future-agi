"""Real Locust FastHttpUser client tests against local HTTP servers.

Requires the pinned packages from ``load/scale_runner/requirements.txt``
(``locust==2.32.10``, ``geventhttpclient==2.3.9``) so a dependency bump that
breaks ``allow_redirects=False`` fails loudly instead of being hidden by mocks.
"""

from __future__ import annotations

import http.server
import json
import pathlib
import sys
import threading
import unittest
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import locust
from locust.env import Environment

from load.locustfiles import common, j6_gateway_and_tracer


class TestRealLocustFastHttpClient(unittest.TestCase):
    def setUp(self) -> None:
        self.canary_hits = 0
        self.target_requests: list[tuple[str, str]] = []
        test_case = self

        class _CanaryHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                test_case.canary_hits += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"canary-hit")

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        self.canary_srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _CanaryHandler
        )
        self.canary_port = self.canary_srv.server_address[1]
        self.canary_thread = threading.Thread(
            target=self.canary_srv.serve_forever, daemon=True
        )
        self.canary_thread.start()

        class _TargetHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                test_case.target_requests.append(("GET", self.path))
                if self.path == common.SCALE_MARKER_PATH:
                    body = json.dumps({"scale_stack": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == f"/v1/models/{common.GATEWAY_MARKER_MODEL}":
                    body = json.dumps(
                        {"id": common.GATEWAY_MARKER_MODEL, "object": "model"}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/ok":
                    body = json.dumps({"ok": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/redirect-to-canary":
                    self.send_response(302)
                    self.send_header(
                        "Location",
                        f"http://127.0.0.1:{test_case.canary_port}/secret",
                    )
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                test_case.target_requests.append(("POST", self.path))
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                if self.path == "/v1/chat/completions":
                    body = json.dumps({"id": "cmpl-real"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("x-agentcc-provider-latency-ms", "1")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        self.target_srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _TargetHandler
        )
        self.target_port = self.target_srv.server_address[1]
        self.target_thread = threading.Thread(
            target=self.target_srv.serve_forever, daemon=True
        )
        self.target_thread.start()

        self.target_url = f"http://127.0.0.1:{self.target_port}"
        self.canary_url = f"http://127.0.0.1:{self.canary_port}"

    def tearDown(self) -> None:
        self.target_srv.shutdown()
        self.target_srv.server_close()
        self.canary_srv.shutdown()
        self.canary_srv.server_close()

    def test_real_fasthttp_client_sends_requests_and_blocks_redirects(self) -> None:
        self.assertTrue(hasattr(locust, "FastHttpUser"))
        self.assertIs(common.FastHttpUser, locust.FastHttpUser)

        rt = common.JourneyRuntime("j5")
        sched = common.PhaseSchedule(
            common.JOURNEY_SPECS["j5"],
            warmup_seconds=0,
            ramp_step_seconds=0,
            hold_seconds=300,
            burst_seconds=0,
        )
        rt.schedule = sched
        rt.collector = common.MetricsCollector(
            "j5", include_burst=False, schedule=sched
        )
        rt.configure(
            target_url=self.target_url,
            orgs=[{"organization_id": "org-1"}],
            verify_marker=True,
        )

        class _TestUser(common.ScaleUserBase):
            runtime = rt
            host = self.target_url

        env = Environment(user_classes=[_TestUser], host=self.target_url)
        user = _TestUser(env)
        user.on_start()

        status_ok, body_ok, _, _ = user.request_and_record(
            "GET", "/ok", name="real_ok", request_class="read"
        )
        self.assertEqual(status_ok, 200)
        self.assertEqual(json.loads(body_ok.decode("utf-8")), {"ok": True})

        status_redir, _, _, _ = user.request_and_record(
            "GET",
            "/redirect-to-canary",
            name="real_redirect",
            request_class="read",
        )
        self.assertEqual(status_redir, 302)
        self.assertEqual(
            self.canary_hits,
            0,
            "redirect must not be followed to another host or port",
        )

        load_doc = rt.collector.to_load_dict()
        rows = {r["name"]: r for r in load_doc["phases"]["hold"]["requests"]}
        self.assertEqual(rows["real_ok"]["count"], 1)
        self.assertEqual(sum(rows["real_ok"]["failures"].values()), 0)
        self.assertEqual(rows["real_redirect"]["count"], 1)
        self.assertEqual(rows["real_redirect"]["failures"]["other"], 1)

    def test_real_scale_marker_and_gateway_marker_refuse_unverified_tunnel(
        self,
    ) -> None:
        common.verify_scale_stack_marker(self.target_url)
        common.verify_scale_gateway_marker(self.target_url)

        # Unverified local server (e.g. tunnel to real backend or gateway) is refused.
        with self.assertRaises(common.UnsafeTargetError):
            common.verify_scale_stack_marker(self.canary_url)
        with self.assertRaises(common.UnsafeTargetError):
            common.verify_scale_gateway_marker(self.canary_url)

        # J6 refuses to send /v1/chat/completions to an unverified gateway URL.
        rt = common.JourneyRuntime("j6")
        sched = common.PhaseSchedule(
            common.JOURNEY_SPECS["j6"],
            warmup_seconds=0,
            ramp_step_seconds=0,
            hold_seconds=300,
            burst_seconds=0,
        )
        rt.schedule = sched
        rt.collector = common.MetricsCollector(
            "j6", include_burst=False, schedule=sched
        )
        rt.configure(
            target_url=self.target_url,
            orgs=[{"organization_id": "org-1", "gateway_api_key": "gw-key"}],
            verify_marker=True,
        )

        class _J6User(j6_gateway_and_tracer.GatewayAndTracerUser):
            runtime = rt
            host = self.target_url

        env = Environment(user_classes=[_J6User], host=self.target_url)
        user = _J6User(env)
        user.on_start()

        # Verified scale gateway succeeds.
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"SCALE_GATEWAY_URL": self.target_url}):
            user.chat_completion()
        self.assertIn(("POST", "/v1/chat/completions"), self.target_requests)

        # Unverified gateway (canary_url) raises UnsafeTargetError before sending any completion.
        with (
            mock.patch.dict(os.environ, {"SCALE_GATEWAY_URL": self.canary_url}),
            self.assertRaises(common.UnsafeTargetError),
        ):
            user.chat_completion()

    def test_marker_probes_refuse_302_redirects_without_following(self) -> None:
        redirect_hits = 0
        target_url = self.target_url

        class _RedirectingHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                nonlocal redirect_hits
                redirect_hits += 1
                self.send_response(302)
                self.send_header("Location", f"{target_url}{self.path}")
                self.end_headers()

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        redir_srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _RedirectingHandler
        )
        redir_thread = threading.Thread(target=redir_srv.serve_forever, daemon=True)
        redir_thread.start()
        try:
            redir_url = f"http://127.0.0.1:{redir_srv.server_address[1]}"
            before_target_reqs = len(self.target_requests)
            with self.assertRaises(common.UnsafeTargetError):
                common.verify_scale_stack_marker(redir_url)
            with self.assertRaises(common.UnsafeTargetError):
                common.verify_scale_gateway_marker(redir_url)
            self.assertEqual(redirect_hits, 2)
            self.assertEqual(
                len(self.target_requests),
                before_target_reqs,
                "marker probes must never follow 302 redirects to target_url",
            )
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()


if __name__ == "__main__":
    unittest.main()
