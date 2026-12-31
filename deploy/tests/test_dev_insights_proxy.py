"""Contract checks for the bounded, route-specific DEV Insights Ask timeout."""

import re
import unittest
from pathlib import Path


TEMPLATE = Path(__file__).parents[1] / "dev-api-proxy" / "default.conf.template"
RUN = "d7965e3a-85f9-48f5-badd-221f540baf54"


class InsightsProxyTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text()
        self.ask = re.search(
            r'location ~ "(?P<route>\^/tracer/insights/[^"\n]+)" \{(?P<body>.*?)\n    \}',
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(self.ask)
        self.route = re.compile(self.ask["route"])

    def test_only_the_exact_uuid_ask_route_receives_the_longer_read_timeout(self):
        self.assertIsNotNone(self.route.fullmatch(f"/tracer/insights/runs/{RUN}/ask/"))
        for path in (
            "/accounts/token/",
            f"/tracer/insights/runs/{RUN}/",
            f"/tracer/insights/runs/{RUN}/stop/",
            f"/tracer/insights/runs/{RUN}/ask/extra",
            "/tracer/insights/runs/not-a-uuid/ask/",
            "/tracer/insights/runs/",
            "/v1/traces",
        ):
            with self.subTest(path=path):
                self.assertIsNone(self.route.fullmatch(path))
        self.assertIn("proxy_read_timeout 210s;", self.ask["body"])
        self.assertEqual(self.template.count("proxy_read_timeout 210s;"), 1)
        # The OTLP traces location, the skills collection and the default location.
        self.assertEqual(
            self.template.count("proxy_read_timeout ${DEV_API_PROXY_READ_TIMEOUT};"),
            3,
        )

    def test_preserves_other_deadlines_and_never_replays_paid_post(self):
        body = self.ask["body"]
        self.assertIn("proxy_pass http://dev_backend;", body)
        self.assertIn("proxy_connect_timeout ${DEV_API_PROXY_CONNECT_TIMEOUT};", body)
        self.assertIn("proxy_send_timeout ${DEV_API_PROXY_SEND_TIMEOUT};", body)
        self.assertIn("proxy_next_upstream off;", body)
        self.assertIn("proxy_set_header Host $host;", body)
        self.assertNotIn("proxy_set_header Authorization", body)


class EpochModelProxyTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text()
        self.model = re.search(
            r'location ~ "(?P<route>\^/simulate/api/agent-fix-engine/[^"\n]+)" \{(?P<body>.*?)\n    \}',
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(self.model)
        self.route = re.compile(self.model["route"])

    def test_only_the_exact_uuid_epoch_model_route_receives_the_longer_read_timeout(
        self,
    ):
        self.assertIsNotNone(
            self.route.fullmatch(
                f"/simulate/api/agent-fix-engine/{RUN}/v1/chat/completions"
            )
        )
        for path in (
            f"/simulate/api/agent-fix-engine/{RUN}/brief/",
            f"/simulate/api/agent-fix-engine/{RUN}/report/",
            f"/simulate/api/agent-fix-engine/{RUN}/v1/chat/completions/",
            f"/simulate/api/agent-fix-engine/{RUN}/v1/chat/completions/extra",
            "/simulate/api/agent-fix-engine/not-a-uuid/v1/chat/completions",
            "/simulate/api/agent-fix-engine/",
            "/v1/traces",
        ):
            with self.subTest(path=path):
                self.assertIsNone(self.route.fullmatch(path))
        self.assertIn("proxy_read_timeout 960s;", self.model["body"])
        self.assertEqual(self.template.count("proxy_read_timeout 960s;"), 1)
        self.assertEqual(
            self.template.count("proxy_read_timeout ${DEV_API_PROXY_READ_TIMEOUT};"),
            3,
        )

    def test_preserves_other_deadlines_and_never_replays_paid_epoch_model_post(self):
        body = self.model["body"]
        self.assertIn("proxy_pass http://dev_backend;", body)
        self.assertIn("proxy_connect_timeout ${DEV_API_PROXY_CONNECT_TIMEOUT};", body)
        self.assertIn("proxy_send_timeout ${DEV_API_PROXY_SEND_TIMEOUT};", body)
        self.assertIn("proxy_next_upstream off;", body)
        self.assertIn("proxy_set_header Host $host;", body)
        self.assertNotIn("proxy_set_header Authorization", body)


class WebSocketProxyTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text()
        self.ws = re.search(
            r"location \^~ /ws/ \{(?P<body>.*?)\n    \}",
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(self.ws)
        self.default_location = re.search(
            r"location / \{(?P<body>.*?)\n    \}",
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(self.default_location)

    def test_ws_prefix_location_upgrades_only_websockets_with_long_timeouts(self):
        upgrade_map = re.search(
            r"map \$http_upgrade \$dev_ws_upgrade \{(?P<body>.*?)\n\}",
            self.template,
            re.DOTALL,
        )
        conn_map = re.search(
            r"map \$http_upgrade \$dev_ws_connection \{(?P<body>.*?)\n\}",
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(upgrade_map)
        self.assertIsNotNone(conn_map)
        self.assertRegex(upgrade_map["body"], r"~\*\^websocket\$\s+websocket;")
        self.assertRegex(upgrade_map["body"], r'default\s+"";')
        self.assertRegex(conn_map["body"], r"~\*\^websocket\$\s+upgrade;")
        self.assertRegex(conn_map["body"], r"default\s+close;")

        body = self.ws["body"]
        self.assertIn("proxy_pass http://dev_backend;", body)
        self.assertIn("proxy_connect_timeout ${DEV_API_PROXY_CONNECT_TIMEOUT};", body)
        self.assertIn("proxy_read_timeout 3600s;", body)
        self.assertIn("proxy_send_timeout 3600s;", body)
        self.assertIn("proxy_next_upstream off;", body)
        self.assertIn("proxy_http_version 1.1;", body)
        self.assertIn("proxy_set_header Upgrade $dev_ws_upgrade;", body)
        self.assertIn("proxy_set_header Connection $dev_ws_connection;", body)
        self.assertEqual(self.template.count("proxy_read_timeout 3600s;"), 1)
        self.assertEqual(self.template.count("proxy_send_timeout 3600s;"), 1)
        self.assertEqual(
            self.template.count("proxy_read_timeout ${DEV_API_PROXY_READ_TIMEOUT};"),
            3,
        )
        self.assertNotIn("proxy_set_header Upgrade", self.default_location["body"])

    def test_ws_location_preserves_proxy_and_subprotocol_headers(self):
        body = self.ws["body"]
        self.assertIn("proxy_set_header Host $host;", body)
        self.assertIn("proxy_set_header X-Real-IP $remote_addr;", body)
        self.assertIn(
            "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
            body,
        )
        self.assertIn("proxy_set_header X-Forwarded-Proto $scheme;", body)
        self.assertNotIn("proxy_set_header Sec-WebSocket-Protocol", body)
        self.assertNotIn("proxy_hide_header Sec-WebSocket-Protocol", body)
        self.assertNotIn("proxy_pass_request_headers off", body)
        self.assertNotIn("proxy_set_header Authorization", body)


class ReadingModelProxyTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text()
        self.reading = re.search(
            r'location ~ "(?P<route>\^/simulate/api/agent-reading-model/[^"\n]+)" \{(?P<body>.*?)\n    \}',
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(self.reading)
        self.route = re.compile(self.reading["route"])

    def test_only_exact_reading_model_routes_get_660s_unbuffered_timeout(self):
        for path in (
            "/simulate/api/agent-reading-model/v1/messages",
            "/simulate/api/agent-reading-model/v1/messages/count_tokens",
            "/simulate/api/agent-reading-model/v1/chat/completions",
        ):
            with self.subTest(match=path):
                self.assertIsNotNone(self.route.fullmatch(path))
        for path in (
            "/simulate/api/agent-reading-model/",
            "/simulate/api/agent-reading-model/v1/messages/",
            "/simulate/api/agent-reading-model/v1/messages/extra",
            "/simulate/api/agent-reading-model/v1/models",
            "/simulate/api/harness-jobs/",
        ):
            with self.subTest(non_match=path):
                self.assertIsNone(self.route.fullmatch(path))
        body = self.reading["body"]
        self.assertIn("client_max_body_size 0;", body)
        self.assertIn("proxy_pass http://dev_backend;", body)
        self.assertIn("proxy_read_timeout 660s;", body)
        self.assertIn("proxy_buffering off;", body)
        self.assertIn("proxy_next_upstream off;", body)
        self.assertIn("proxy_connect_timeout ${DEV_API_PROXY_CONNECT_TIMEOUT};", body)
        self.assertIn("proxy_send_timeout ${DEV_API_PROXY_SEND_TIMEOUT};", body)
        self.assertIn("proxy_set_header Host $host;", body)
        self.assertNotIn("proxy_set_header Authorization", body)
        self.assertEqual(self.template.count("proxy_read_timeout 660s;"), 1)
        self.assertEqual(
            self.template.count("proxy_read_timeout ${DEV_API_PROXY_READ_TIMEOUT};"),
            3,
        )


class HarnessJobsProxyTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text()
        self.jobs = re.search(
            r'location ~ "(?P<route>\^/simulate/api/harness-jobs[^"\n]+)" \{(?P<body>.*?)\n    \}',
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(self.jobs)
        self.route = re.compile(self.jobs["route"])

    def test_only_submit_and_preflight_routes_get_180s_timeout(self):
        for path in (
            "/simulate/api/harness-jobs",
            "/simulate/api/harness-jobs/",
            "/simulate/api/harness-jobs/preflight",
            "/simulate/api/harness-jobs/preflight/",
        ):
            with self.subTest(match=path):
                self.assertIsNotNone(self.route.fullmatch(path))
        for path in (
            f"/simulate/api/harness-jobs/{RUN}/",
            f"/simulate/api/harness-jobs/{RUN}/cancel/",
            "/simulate/api/harness-jobs/preflight/extra",
            "/simulate/api/agent-reading-model/v1/messages",
        ):
            with self.subTest(non_match=path):
                self.assertIsNone(self.route.fullmatch(path))
        body = self.jobs["body"]
        self.assertIn("client_max_body_size 0;", body)
        self.assertIn("proxy_pass http://dev_backend;", body)
        self.assertIn("proxy_read_timeout 180s;", body)
        self.assertIn("proxy_next_upstream off;", body)
        self.assertIn("proxy_connect_timeout ${DEV_API_PROXY_CONNECT_TIMEOUT};", body)
        self.assertIn("proxy_send_timeout ${DEV_API_PROXY_SEND_TIMEOUT};", body)
        self.assertIn("proxy_set_header Host $host;", body)
        self.assertNotIn("proxy_set_header Authorization", body)
        self.assertEqual(self.template.count("proxy_read_timeout 180s;"), 1)
        self.assertEqual(
            self.template.count("proxy_read_timeout ${DEV_API_PROXY_READ_TIMEOUT};"),
            3,
        )


class RlFrontDoorProxyTests(unittest.TestCase):
    def setUp(self):
        self.template = TEMPLATE.read_text()
        self.rl = re.search(
            r"location \^~ /simulate/api/rl/v1/ \{(?P<body>.*?)\n    \}",
            self.template,
            re.DOTALL,
        )
        self.assertIsNotNone(self.rl)

    def test_rl_front_door_gets_unbuffered_timeout_longer_than_backend_relay(self):
        body = self.rl["body"]
        timeout_match = re.search(r"proxy_read_timeout\s+(\d+)s;", body)
        self.assertIsNotNone(timeout_match)
        # Backend RL session readiness waits up to 120s and relayed calls up to 300s.
        self.assertGreater(int(timeout_match.group(1)), 300)
        self.assertIn("client_max_body_size 0;", body)
        self.assertIn("proxy_pass http://dev_backend;", body)
        self.assertIn("proxy_buffering off;", body)
        self.assertIn("proxy_next_upstream off;", body)
        self.assertIn("proxy_connect_timeout ${DEV_API_PROXY_CONNECT_TIMEOUT};", body)
        self.assertIn("proxy_send_timeout ${DEV_API_PROXY_SEND_TIMEOUT};", body)
        self.assertIn("proxy_http_version 1.1;", body)
        self.assertIn("proxy_set_header Host $host;", body)
        self.assertNotIn("proxy_set_header Authorization", body)
        self.assertEqual(
            self.template.count("proxy_read_timeout ${DEV_API_PROXY_READ_TIMEOUT};"),
            3,
        )


if __name__ == "__main__":
    unittest.main()
