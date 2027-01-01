"""First-run experience of the standalone app container (deploy/standalone):
the boot summary, the boot phase the starting page shows, the JSON 503 the
API port answers while the bootstrap runs, the waiter that switches the UI to
the app, and the nginx wiring that serves the starting page until then.

bootstrap.py is loaded from its file; nothing here imports Django or needs a
running stack."""

from __future__ import annotations

import configparser
import contextlib
import importlib.util
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "futureagi"
STANDALONE = ROOT / "deploy" / "standalone"

_spec = importlib.util.spec_from_file_location(
    "standalone_bootstrap", STANDALONE / "bin" / "bootstrap.py"
)
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)

# Values that must never reach a log line.
SECRETS = {
    "OPENAI_API_KEY": "sk-openai-secret-value",
    "ANTHROPIC_API_KEY": "sk-ant-secret-value",
    "AWS_ACCESS_KEY_ID": "AKIASECRETVALUE",
    "AWS_SECRET_ACCESS_KEY": "aws-secret-value",
    "MAILGUN_API_KEY": "mailgun-secret-value",
    "EE_LICENSE_KEY": "license-secret-value",
}


def fake_structlog() -> types.ModuleType:
    """What tfc.deployment_telemetry.config logs through; the backend's
    dependencies are not installed here."""
    module = types.ModuleType("structlog")
    module.get_logger = lambda *args, **kwargs: mock.Mock()
    return module


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RunDir(unittest.TestCase):
    """Points the module's /run/futureagi paths at a temporary directory, and
    its backend at the source tree."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        run = Path(self._tmp.name) / "futureagi"
        for patcher in (
            mock.patch.object(bootstrap, "RUN_DIR", run),
            mock.patch.object(bootstrap, "STATUS_FILE", run / "status.json"),
            mock.patch.object(bootstrap, "UI_READY", run / "ready"),
            mock.patch.object(bootstrap, "SUMMARY_SHOWN", run / "summary-shown"),
            mock.patch.object(
                bootstrap, "VERTEX_KEY", Path(self._tmp.name) / "vertex.json"
            ),
            mock.patch.object(bootstrap, "PROJECT_ROOT", BACKEND),
            mock.patch.object(sys, "path", list(sys.path)),
            mock.patch.dict(sys.modules, {"structlog": fake_structlog()}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.run_dir = run

    def status(self) -> dict:
        return json.loads((self.run_dir / "status.json").read_text())


class BootSummaryTest(RunDir):
    def summary(self, **env) -> str:
        with mock.patch.dict(os.environ, env, clear=True):
            return "\n".join(bootstrap.boot_summary())

    def row(self, label: str, **env) -> str:
        """The value of one row, whatever the label column's width."""
        match = re.search(rf"^  {label} +(.*)$", self.summary(**env), re.M)
        self.assertIsNotNone(match, label)
        return match.group(1)

    def test_names_the_setup_version_and_urls(self):
        text = self.summary(FUTURE_AGI_VERSION="v1.8.0", FRONTEND_PORT="3300")

        self.assertIn("Future AGI · Standalone setup · version v1.8.0", text)
        self.assertIn("http://localhost:3300", text)
        self.assertIn("http://localhost:8000", text)
        self.assertIn("http://localhost:4318", text)
        self.assertIn(
            "https://docs.futureagi.com/docs/self-hosting/configuration/reference", text
        )

    def test_traces_name_the_url_sdks_send_to(self):
        self.assertTrue(self.row("Traces").startswith("http://localhost:4318 "))
        self.assertTrue(
            self.row("Traces", FI_COLLECTOR_OTLP_HTTP_PORT="4400").startswith(
                "http://localhost:4400 "
            )
        )
        self.assertTrue(
            self.row(
                "Traces", FI_COLLECTOR_PUBLIC_URL="https://otel.example.com/"
            ).startswith("https://otel.example.com ")
        )

    def test_public_urls_win_over_ports(self):
        text = self.summary(
            FRONTEND_URL="https://ai.example.com/",
            VITE_HOST_API="https://api.example.com",
        )

        self.assertIn("https://ai.example.com\n", text + "\n")
        self.assertIn("https://api.example.com", text)

    def test_an_unset_version_says_so(self):
        # As in the image: no repository checkout around the backend, so
        # telemetry has no source-build version to fall back on.
        config = bootstrap.telemetry_config()
        with mock.patch.object(config, "_SOURCE_CHECKOUT_ROOT", None):
            self.assertIn(
                "version not pinned", self.summary(FUTURE_AGI_VERSION="unknown")
            )

    def test_the_version_is_the_one_telemetry_reports(self):
        # FUTURE_AGI_VERSION=unknown (the compose default) and the image's own.
        self.assertIn(
            "· version v1.42.0",
            self.summary(FUTURE_AGI_VERSION="unknown", SERVICE_VERSION="v1.42.0"),
        )

    def test_lists_llm_providers_by_name_only(self):
        text = self.summary(**SECRETS)

        self.assertIn("OpenAI, Anthropic, AWS Bedrock", text)
        for value in SECRETS.values():
            self.assertNotIn(value, text)

    def test_a_partial_key_pair_or_a_placeholder_does_not_count(self):
        text = self.summary(AWS_ACCESS_KEY_ID="AKIA", OPENAI_API_KEY="CHANGEME-set-me")

        self.assertNotIn("Bedrock", text)
        self.assertNotIn("OpenAI", text)
        self.assertIn("none in .env", text)

    def test_a_mounted_vertex_key_counts(self):
        bootstrap.VERTEX_KEY.write_text("{}")

        self.assertIn("Vertex AI", self.summary())

    def test_email(self):
        self.assertTrue(self.row("Email").startswith("off"))
        self.assertEqual(
            self.row(
                "Email", MAILGUN_API_KEY="k", MAILGUN_SENDER_DOMAIN="mg.example.com"
            ),
            "Mailgun (mg.example.com)",
        )
        # settings.py honours an explicit EMAIL_BACKEND over Mailgun, and like
        # tfc.utils.email, the console and dummy backends deliver nothing.
        for backend in ("console", "dummy"):
            env = {
                "MAILGUN_API_KEY": "k",
                "EMAIL_BACKEND": f"django.core.mail.backends.{backend}.EmailBackend",
            }
            self.assertTrue(self.row("Email", **env).startswith("off"), backend)
            self.assertNotEqual(self.row("Password reset", **env), "by email")
        self.assertEqual(
            self.row(
                "Email", EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend"
            ),
            "EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend",
        )

    def test_telemetry(self):
        # Telemetry is opt-in (off by default); FUTURE_AGI_TELEMETRY_DISABLED=false alone does not opt in.
        # Off sends nothing, not even a registration.
        off = "off: nothing is sent, not even a registration"
        self.assertEqual(self.row("Telemetry"), off)
        self.assertEqual(
            self.row("Telemetry", FUTURE_AGI_TELEMETRY_DISABLED="false"), off
        )
        # Opting in via FUTURE_AGI_ANALYTICS=true turns full usage telemetry on.
        self.assertEqual(
            self.row("Telemetry", FUTURE_AGI_ANALYTICS="true"),
            "on: one registration with no email "
            "(FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS=true adds owner, admin and "
            "staff emails), then usage counts every 6 h "
            "and content-free journey events, such as sign-ins, API key creation "
            "and one per request made with a sign-in, an API key, or an agent or "
            "MCP client header (including its route template, method, status, "
            "duration and auth method, a pseudonymous actor id, and organization "
            "and workspace ids), never content, to api.futureagi.com. Recording "
            "an event starts a best-effort send; events not yet sent are retried "
            "every 60 s. FUTURE_AGI_TELEMETRY_DISABLED=true turns it off",
        )
        # Owner, admin and staff emails are a separate opt-in on top of telemetry.
        self.assertTrue(
            self.row(
                "Telemetry",
                FUTURE_AGI_ANALYTICS="true",
                FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS="true",
            ).startswith(
                "on: one registration with owner, admin and staff emails, then "
                "usage counts every 6 h and"
            )
        )
        # The email opt-in alone does not turn telemetry on.
        self.assertEqual(
            self.row("Telemetry", FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS="true"),
            off,
        )
        # The sender's own rules: an interval it does not accept falls back to 6.
        for hours, shown in (("12", "12 h"), ("5", "6 h"), ("often", "6 h")):
            self.assertIn(
                f"every {shown} and",
                self.row(
                    "Telemetry",
                    FUTURE_AGI_ANALYTICS="true",
                    FUTURE_AGI_TELEMETRY_INTERVAL_HOURS=hours,
                ),
                hours,
            )
        # The retry schedule, by the same rules: 30 to 900 s, else 60.
        for seconds, shown in (("120", "120 s"), ("10", "60 s"), ("soon", "60 s")):
            row = self.row(
                "Telemetry",
                FUTURE_AGI_ANALYTICS="true",
                FUTURE_AGI_TELEMETRY_EVENT_FLUSH_SECONDS=seconds,
            )
            self.assertIn(f"retried every {shown}.", row, seconds)
        self.assertIn(
            "to t.example.com:8443.",
            self.row(
                "Telemetry",
                FUTURE_AGI_ANALYTICS="true",
                FUTURE_AGI_TELEMETRY_URL="https://t.example.com:8443/in/",
            ),
        )
        # Off sends nothing, whichever switch is used; an explicit off switch
        # still wins over FUTURE_AGI_ANALYTICS=true.
        for env in (
            {"FUTURE_AGI_TELEMETRY_DISABLED": "true"},
            {"DO_NOT_TRACK": "1"},
            {"FUTURE_AGI_ANALYTICS": "false"},
            {"FUTURE_AGI_ANALYTICS": "true", "FUTURE_AGI_TELEMETRY_DISABLED": "true"},
            {"FUTURE_AGI_ANALYTICS": "true", "DO_NOT_TRACK": "1"},
        ):
            self.assertEqual(self.row("Telemetry", **env), off, env)

    def test_password_reset(self):
        self.assertIn(
            "docker compose exec app python manage.py reset_password",
            self.row("Password reset"),
        )
        self.assertEqual(
            self.row(
                "Password reset", MAILGUN_API_KEY="k", MAILGUN_SENDER_DOMAIN="mg.x"
            ),
            "by email",
        )
        # An .env made from an older .env.example turned the unsafe mode on.
        for value in ("true", "TRUE"):
            unsafe = self.row("Password reset", OSS_RETURN_PASSWORD_RESET_LINK=value)
            self.assertTrue(unsafe.startswith("UNSAFE:"), value)
            self.assertIn("take over any account", unsafe)
        for value in ("false", "1"):
            self.assertFalse(
                self.row(
                    "Password reset", OSS_RETURN_PASSWORD_RESET_LINK=value
                ).startswith("UNSAFE:"),
                value,
            )

    def test_hosted_service_hooks_are_named_only_when_set(self):
        self.assertEqual(self.row("Other hooks"), "none")
        text = self.summary(
            HUBSPOT_API_TOKEN="pat-secret", SENTRY_DSN="https://k@s.io/1"
        )
        self.assertEqual(
            self.row(
                "Other hooks",
                HUBSPOT_API_TOKEN="pat-secret",
                SENTRY_DSN="https://k@s.io/1",
            ),
            "HubSpot, Sentry",
        )
        self.assertNotIn("pat-secret", text)

    def test_code_evals_sandbox_and_edition(self):
        self.assertIn("built-in sandbox", self.summary())
        self.assertIn("nsjail", self.summary(COMPOSE_PROFILES="ml,sandbox"))
        self.assertIn("Open source", self.summary())
        self.assertIn("Enterprise", self.summary(EE_LICENSE_KEY="x"))

    def test_model_serving(self):
        with mock.patch.object(
            bootstrap.socket, "getaddrinfo", side_effect=socket.gaierror
        ):
            self.assertIn(
                "off (add `ml` to COMPOSE_PROFILES in .env",
                self.summary(MODEL_SERVING_URL="http://serving:8080"),
            )
        with mock.patch.object(bootstrap.socket, "getaddrinfo", return_value=[]):
            self.assertEqual(
                self.row("Model serving", MODEL_SERVING_URL="http://serving:8080"),
                "on",
            )
        self.assertTrue(
            self.row("Model serving", MODEL_SERVING_URL="").startswith("off")
        )

    def test_the_dev_setup_is_marked(self):
        # docker-compose.dev.yml sets FI_DEV_RELOAD; bin/start reads it.
        self.assertIn("(dev: hot reload)", self.summary(FI_DEV_RELOAD="true"))
        self.assertNotIn("(dev: hot reload)", self.summary(GRANIAN_RELOAD="true"))
        self.assertNotIn("(dev: hot reload)", self.summary())

    def test_printed_once_per_boot(self):
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            contextlib.redirect_stdout(out),
        ):
            bootstrap.show_summary_once()
            bootstrap.show_summary_once()

        self.assertEqual(out.getvalue().count("Standalone setup"), 1)
        self.assertTrue(
            all(line.startswith("[bootstrap] ") for line in out.getvalue().splitlines())
        )

    def test_a_broken_summary_never_blocks_the_boot(self):
        out = io.StringIO()
        with (
            mock.patch.object(
                bootstrap, "boot_summary", side_effect=RuntimeError("boom")
            ),
            contextlib.redirect_stdout(out),
        ):
            bootstrap.show_summary_once()

        self.assertIn("summary unavailable", out.getvalue())


class PhaseTest(RunDir):
    def test_every_phase_is_written_for_the_starting_page(self):
        for phase in bootstrap.PHASES:
            bootstrap.set_phase(phase)
            status = self.status()
            self.assertEqual(status["phase"], phase)
            self.assertEqual(status["message"], bootstrap.PHASES[phase])
            self.assertEqual(
                status["status"], "ready" if phase == "ready" else "starting"
            )
        self.assertEqual((self.run_dir / "status.json").stat().st_mode & 0o777, 0o644)

    def test_the_migration_phase_tells_a_first_boot_to_wait(self):
        self.assertIn("first boot takes a few minutes", bootstrap.PHASES["migrating"])

    def test_an_unwritable_run_dir_is_not_fatal(self):
        with mock.patch.object(
            bootstrap, "RUN_DIR", Path("/proc/nonexistent/futureagi")
        ):
            bootstrap.write_status("waiting")


class PlaceholderTest(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        self.server = bootstrap.start_placeholder(self.port)
        self.assertIsNotNone(self.server)
        self.addCleanup(self._stop)

    def _stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()

    def request(self, method="GET", path="/health/"):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            opener.open(req, timeout=5)
        return caught.exception

    def test_answers_json_503_starting_with_the_phase(self):
        with mock.patch.object(bootstrap, "_phase", "migrating"):
            error = self.request()

        self.assertEqual(error.code, 503)
        self.assertEqual(error.headers["Content-Type"], "application/json")
        self.assertEqual(error.headers["Retry-After"], "5")
        body = json.loads(error.read())
        self.assertEqual(body["status"], "starting")
        self.assertEqual(body["phase"], "migrating")
        self.assertIn("Migrating the database", body["message"])

    def test_a_configuration_refusal_names_the_variable_not_its_value(self):
        # /health/ named nothing while settings refused to start.
        key = "sk_test_" + "planted0value0for0the0redaction0check"
        error = ValueError(
            "WEBHOOK_SECRET_TEST must be set when STRIPE_SECRET_KEY is set: "
            f"Stripe webhook events cannot be verified ({key})\nsecond line"
        )
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": key}):
            detail = bootstrap.startup_detail(error)
        with (
            mock.patch.object(bootstrap, "_phase", "retrying"),
            mock.patch.object(bootstrap, "_detail", detail),
        ):
            body = json.loads(self.request().read())

        self.assertEqual(body["phase"], "retrying")
        self.assertIn("A startup step failed", body["message"])
        self.assertIn(
            "Configuration error: WEBHOOK_SECRET_TEST must be set when "
            "STRIPE_SECRET_KEY is set",
            body["message"],
        )
        self.assertIn("([redacted])", body["message"])
        self.assertNotIn(key, json.dumps(body))
        self.assertNotIn("second line", body["message"])

    def test_the_refusal_is_capped_and_shown_only_while_retrying(self):
        detail = bootstrap.startup_detail(ValueError("X" * 1000))
        self.assertEqual(len(detail), bootstrap.DETAIL_MAX_CHARS)
        with (
            mock.patch.object(bootstrap, "_phase", "migrating"),
            mock.patch.object(bootstrap, "_detail", detail),
        ):
            body = json.loads(self.request().read())
        self.assertNotIn("Configuration error", body["message"])

    def test_every_method_and_path(self):
        for method, path in (
            ("POST", "/tracer/v1/traces"),
            ("HEAD", "/"),
            ("PUT", "/x"),
        ):
            self.assertEqual(self.request(method, path).code, 503)

    def _handle_error_output(self, error):
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            try:
                raise error
            except type(error):
                self.server.handle_error(None, ("127.0.0.1", 1))
        return stderr.getvalue()

    def test_a_client_that_hangs_up_leaves_no_traceback(self):
        for error in (BrokenPipeError(32, "Broken pipe"), ConnectionResetError()):
            self.assertEqual(self._handle_error_output(error), "")

    def test_other_handler_errors_are_still_reported(self):
        self.assertIn("ValueError", self._handle_error_output(ValueError("bug")))

    def test_a_taken_port_is_left_alone(self):
        self.assertIsNone(bootstrap.start_placeholder(self.port))

    def test_stopping_frees_the_port_for_the_api(self):
        with mock.patch.object(bootstrap, "_placeholder", self.server):
            bootstrap.stop_placeholder()
            self.assertIsNone(bootstrap._placeholder)
        self.server = None
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", self.port))


class _Health(BaseHTTPRequestHandler):
    healthy_after = 0

    def do_GET(self):
        type(self).healthy_after -= 1
        self.send_response(200 if type(self).healthy_after < 0 else 503)
        self.end_headers()

    def log_message(self, *args):
        pass


class WaitForApiTest(RunDir):
    def serve_health(self, healthy_after: int) -> None:
        _Health.healthy_after = healthy_after
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        patcher = mock.patch.object(
            bootstrap,
            "HEALTH_URL",
            f"http://127.0.0.1:{server.server_address[1]}/health/",
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_switches_the_ui_and_prints_the_ready_line(self):
        self.serve_health(healthy_after=2)
        out = io.StringIO()
        env = {"FRONTEND_PORT": "3000"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stdout(out),
        ):
            started = bootstrap.time.time() - 95
            self.assertEqual(bootstrap.wait_for_api(started, poll_seconds=0.01), 0)

        self.assertTrue((self.run_dir / "ready").exists())
        self.assertEqual(self.status()["phase"], "ready")
        line = out.getvalue().strip().splitlines()[-1]
        self.assertRegex(
            line,
            r"^\[bootstrap\] Future AGI is ready in 1m 3[5-6]s\. Open http://localhost:3000$",
        )

    def test_the_boot_start_comes_from_bin_start(self):
        with mock.patch.dict(os.environ, {"FI_BOOT_STARTED_AT": "1000"}):
            self.assertEqual(bootstrap.boot_started_at(5000.0), 1000.0)
        with mock.patch.dict(os.environ, {"FI_BOOT_STARTED_AT": "junk"}):
            self.assertEqual(bootstrap.boot_started_at(5000.0), 5000.0)

    def test_hand_over_reexecutes_as_the_waiter(self):
        """The Django process must not stay in memory next to the API."""
        with mock.patch.object(bootstrap.os, "execv") as execv:
            with (
                self.assertRaises(SystemExit),
                mock.patch.object(bootstrap, "wait_for_api", return_value=0),
            ):
                bootstrap.hand_over(1234.5)

        executable, argv = execv.call_args.args
        self.assertEqual(argv[0], executable)
        self.assertTrue(argv[1].endswith("deploy/standalone/bin/bootstrap.py"))
        self.assertEqual(argv[2:], ["--wait-for-api", "1234.5"])

    def test_hand_over_waits_in_process_when_exec_fails(self):
        out = io.StringIO()
        with (
            mock.patch.object(bootstrap.os, "execv", side_effect=OSError("no exec")),
            mock.patch.object(bootstrap, "wait_for_api", return_value=0) as wait,
            contextlib.redirect_stdout(out),
        ):
            with self.assertRaises(SystemExit) as exit_:
                bootstrap.hand_over(1234.5)

        self.assertEqual(exit_.exception.code, 0)
        wait.assert_called_once_with(1234.5)
        self.assertIn("re-exec failed", out.getvalue())

    def test_the_module_loads_without_django(self):
        """Waiter mode re-imports this file; only the bootstrap proper may
        pull Django in."""
        import subprocess
        import sys

        code = (
            "import importlib.util, sys;"
            f"s = importlib.util.spec_from_file_location('b', {str(STANDALONE / 'bin' / 'bootstrap.py')!r});"
            "m = importlib.util.module_from_spec(s); s.loader.exec_module(m);"
            "print(any(n == 'django' or n.startswith('django.') for n in sys.modules))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True
        )
        self.assertEqual(result.stdout.strip(), "False")

    def test_durations(self):
        self.assertEqual(bootstrap.format_duration(42.4), "42s")
        self.assertEqual(bootstrap.format_duration(125), "2m 05s")


class NginxStartingPageTest(unittest.TestCase):
    conf = (STANDALONE / "nginx.conf").read_text()
    page = (STANDALONE / "starting.html").read_text()

    def test_page_locations_answer_503_until_the_app_is_up(self):
        gate = "if (!-f /run/futureagi/ready) { return 503; }"
        for location in ("location / {", "location ~* \\.html$ {"):
            block = self.conf.split(location, 1)[1].split("}", 1)[0] + "}"
            self.assertIn(gate, block, location)
        self.assertIn("error_page 503 /starting.html;", self.conf)

    def test_assets_and_the_status_file_are_never_gated(self):
        for location in (
            "location = /config.js {",
            "location /assets/ {",
            "location = /starting-status.json {",
        ):
            block = self.conf.split(location, 1)[1].split("}", 1)[0]
            self.assertNotIn("return 503", block, location)
        self.assertIn("alias /run/futureagi/status.json;", self.conf)

    def test_the_marker_and_status_paths_match_the_bootstrap(self):
        self.assertEqual(str(bootstrap.UI_READY), "/run/futureagi/ready")
        self.assertEqual(str(bootstrap.STATUS_FILE), "/run/futureagi/status.json")
        start = (STANDALONE / "bin" / "start").read_text()
        # The image creates it for uid 10001, which can empty it but cannot
        # create entries in /run.
        self.assertIn("find /run/futureagi -mindepth 1 -delete", start)
        self.assertIn("chmod 0755 /run/futureagi", start)
        self.assertIn("export FI_BOOT_STARTED_AT", start)

    def test_the_page_is_self_contained(self):
        # Nothing from the network: an offline install must render it.
        self.assertIsNone(re.search(r"""(src|href)=["']https?://""", self.page))
        self.assertNotIn('<link rel="stylesheet"', self.page)
        self.assertIn("/starting-status.json", self.page)
        self.assertIn('http-equiv="refresh"', self.page)
        self.assertIn("Future AGI is starting", self.page)
        self.assertIn("docker compose logs -f app", self.page)

    def test_every_file_nginx_reads_from_etc_nginx_is_in_the_image(self):
        """A file nginx.conf names but the Dockerfile never copies falls back
        silently (the starting page became a plain-text 503)."""
        directives = "\n".join(line.split("#", 1)[0] for line in self.conf.splitlines())
        paths = set(re.findall(r"/etc/nginx/[\w.-]+", directives))
        for block in re.findall(r"root /etc/nginx;([^}]*)", directives):
            for entries in re.findall(r"try_files ([^;]+);", block):
                paths.update(
                    f"/etc/nginx{entry}"
                    for entry in entries.split()
                    if entry.startswith("/")
                )
        # Shipped by the nginx package.
        paths.discard("/etc/nginx/mime.types")
        self.assertIn("/etc/nginx/starting.html", paths)

        dockerfile = (STANDALONE / "Dockerfile").read_text()
        # From the build context, or from the frontend image (the security
        # headers are that image's own file).
        copied = set(
            re.findall(
                r"^COPY (?:--from=frontend )?[^-\s]\S* (/etc/nginx/\S+)$",
                dockerfile,
                re.M,
            )
        )
        # A Windows checkout's CRLF line endings are stripped from each one.
        crlf = dockerfile.split("RUN sed -i 's/\\r$//'", 1)[1].split("&&", 1)[0]
        for path in sorted(paths):
            self.assertIn(path, copied)
            self.assertIn(path, crlf.split())

    def test_the_web_program_starts_first(self):
        conf = (STANDALONE / "supervisord.conf").read_text()
        web = conf.split("[program:web]", 1)[1].split("[", 1)[0]
        self.assertIn("priority=10", web)


class SplitWorkerSupervisorTests(unittest.TestCase):
    """deploy/standalone/bin/start keeps the shipped supervisord.conf untouched
    on default installs and generates /run/futureagi/supervisord.conf only when
    split-worker mode is requested."""

    START_SCRIPT = STANDALONE / "bin" / "start"
    STOCK_CONF = STANDALONE / "supervisord.conf"

    def run_start_helper(
        self, script: str, *args: str, env_overrides: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LC_ALL": "C",
        }
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                script,
                "test",
                str(self.START_SCRIPT),
                *args,
            ],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_default_and_split_worker_mode_resolution(self):
        probe = (
            'source "$1"; resolve_standalone_worker_mode; '
            'printf "%s %s %s\\n" "$SPLIT_WORKER" "$GRANIAN_WORKERS" "$FI_EMBEDDED_TEMPORAL_WORKER"'
        )
        cases = [
            ({}, "false 1 true"),
            (
                {"GRANIAN_WORKERS": "1", "FI_EMBEDDED_TEMPORAL_WORKER": "true"},
                "false 1 true",
            ),
            ({"GRANIAN_WORKERS": "2"}, "true 2 false"),
            (
                {"GRANIAN_WORKERS": "2", "FI_EMBEDDED_TEMPORAL_WORKER": "1"},
                "true 2 false",
            ),
            (
                {"GRANIAN_WORKERS": "2", "FI_EMBEDDED_TEMPORAL_WORKER": " ON "},
                "true 2 false",
            ),
            ({"FI_EMBEDDED_TEMPORAL_WORKER": "false"}, "true 1 false"),
            ({"FI_EMBEDDED_TEMPORAL_WORKER": "0"}, "true 1 false"),
            ({"FI_EMBEDDED_TEMPORAL_WORKER": "FALSE"}, "true 1 false"),
            (
                {"GRANIAN_WORKERS": "2", "FI_EMBEDDED_TEMPORAL_WORKER": "off"},
                "true 2 false",
            ),
        ]
        for overrides, expected in cases:
            with self.subTest(env=overrides):
                result = self.run_start_helper(probe, env_overrides=overrides)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

        for bad in (
            {"GRANIAN_WORKERS": "0"},
            {"GRANIAN_WORKERS": "abc"},
            {"FI_EMBEDDED_TEMPORAL_WORKER": "maybe"},
        ):
            with self.subTest(invalid=bad):
                result = self.run_start_helper(probe, env_overrides=bad)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("[start]", result.stderr)

    def test_split_worker_config_rewrites_only_api_and_appends_worker(self):
        with tempfile.TemporaryDirectory(prefix="standalone-supervisor-") as tmp:
            dst = Path(tmp) / "run" / "futureagi" / "supervisord.conf"
            result = self.run_start_helper(
                'source "$1"; write_split_worker_supervisor_conf "$2" "$3" "$4"',
                str(self.STOCK_CONF),
                str(dst),
                "2",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(dst.is_file())

            stock = configparser.RawConfigParser()
            stock.read(self.STOCK_CONF, encoding="utf-8")
            generated = configparser.RawConfigParser()
            generated.read(dst, encoding="utf-8")

            self.assertEqual(
                set(generated.sections()),
                set(stock.sections()) | {"program:worker"},
            )
            api = generated["program:api"]
            self.assertIn("--workers 2 ", api["command"])
            self.assertNotIn("--workers 1", api["command"])
            self.assertEqual(
                api["environment"],
                'FI_EMBEDDED_TEMPORAL_WORKER="false",HOME="/home/futureagi"',
            )
            # Only [program:api] changes; every other program stays unchanged.
            self.assertNotIn("program:sandbox", generated)
            self.assertEqual(generated["program:gateway"], stock["program:gateway"])

            worker = generated["program:worker"]
            self.assertEqual(
                worker["command"],
                "/opt/futureagi/bin/after-bootstrap python manage.py run_standalone_temporal_worker",
            )
            # Like every program, the worker runs as the container's user
            # and inherits its HOME.
            self.assertNotIn("user", worker)
            self.assertNotIn("environment", worker)
            self.assertEqual(worker["directory"], "/app/backend")
            self.assertEqual(worker["priority"], "35")
            self.assertEqual(worker["autostart"], "true")
            self.assertEqual(worker["autorestart"], "true")
            self.assertEqual(worker["stopwaitsecs"], "50")
            self.assertEqual(worker["stopasgroup"], "true")
            self.assertEqual(worker["killasgroup"], "true")
            self.assertEqual(worker["stdout_logfile"], "/dev/stdout")
            self.assertEqual(worker["redirect_stderr"], "true")

    def test_split_worker_config_fails_closed_if_api_template_changes(self):
        with tempfile.TemporaryDirectory(prefix="standalone-supervisor-bad-") as tmp:
            bad_src = Path(tmp) / "bad.conf"
            bad_src.write_text("[program:api]\ncommand=granian\n", encoding="utf-8")
            dst = Path(tmp) / "out.conf"
            result = self.run_start_helper(
                'source "$1"; write_split_worker_supervisor_conf "$2" "$3" "$4"',
                str(bad_src),
                str(dst),
                "2",
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("failed to rewrite [program:api]", result.stderr)

    def test_standalone_memory_limits_defaults_overrides_and_validation(self):
        probe = (
            'source "$1"; resolve_standalone_memory_limits; '
            'printf "%s %s\\n" "$AGENTCC_GOMEMLIMIT" "$FI_COLLECTOR_GOMEMLIMIT"'
        )
        valid_cases = [
            ({}, "768MiB 512MiB"),
            ({"AGENTCC_GOMEMLIMIT": "1GiB"}, "1GiB 512MiB"),
            (
                {
                    "AGENTCC_GOMEMLIMIT": "2GiB",
                    "FI_COLLECTOR_GOMEMLIMIT": "2GiB",
                },
                "2GiB 2GiB",
            ),
        ]
        for overrides, expected in valid_cases:
            with self.subTest(env=overrides):
                result = self.run_start_helper(probe, env_overrides=overrides)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

        for bad in (
            {"AGENTCC_GOMEMLIMIT": "0MiB"},
            {"AGENTCC_GOMEMLIMIT": "abc"},
            {"FI_COLLECTOR_GOMEMLIMIT": "-512MiB"},
            {"FI_COLLECTOR_GOMEMLIMIT": "512MB"},
        ):
            with self.subTest(invalid=bad):
                result = self.run_start_helper(probe, env_overrides=bad)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("[start]", result.stderr)

    def test_the_gateway_counts_tool_limits_itself_unless_the_operator_says_no(self):
        probe = (
            'source "$1"; resolve_standalone_tool_limits; '
            'printf %s "$AGENTCC_MCP_LOCAL_LIMITS"'
        )
        for overrides, expected in (
            ({}, "true"),
            ({"AGENTCC_MCP_LOCAL_LIMITS": ""}, "true"),
            ({"AGENTCC_MCP_LOCAL_LIMITS": "false"}, "false"),
            ({"AGENTCC_MCP_LOCAL_LIMITS": "FALSE"}, "FALSE"),
            ({"AGENTCC_MCP_LOCAL_LIMITS": "1"}, "1"),
        ):
            with self.subTest(env=overrides):
                result = self.run_start_helper(probe, env_overrides=overrides)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)
        result = self.run_start_helper(
            probe, env_overrides={"AGENTCC_MCP_LOCAL_LIMITS": "yes"}
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AGENTCC_MCP_LOCAL_LIMITS must be true or false", result.stderr)

        conf = configparser.RawConfigParser()
        conf.read(self.STOCK_CONF, encoding="utf-8")
        self.assertIn(
            'AGENTCC_MCP_LOCAL_LIMITS="%(ENV_AGENTCC_MCP_LOCAL_LIMITS)s"',
            conf["program:gateway"]["environment"],
        )

    def test_supervisord_and_compose_wire_standalone_memory_limits(self):
        conf = configparser.RawConfigParser()
        conf.read(self.STOCK_CONF, encoding="utf-8")
        self.assertIn(
            'GOMEMLIMIT="%(ENV_FI_COLLECTOR_GOMEMLIMIT)s"',
            conf["program:collector"]["environment"],
        )
        self.assertIn(
            'GOMEMLIMIT="%(ENV_AGENTCC_GOMEMLIMIT)s"',
            conf["program:gateway"]["environment"],
        )

        compose_text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("AGENTCC_GOMEMLIMIT: ${AGENTCC_GOMEMLIMIT:-768MiB}", compose_text)
        self.assertIn(
            "FI_COLLECTOR_GOMEMLIMIT: ${FI_COLLECTOR_GOMEMLIMIT:-512MiB}", compose_text
        )
        self.assertIn("FI_INGEST_BUDGET_MIB: ${FI_INGEST_BUDGET_MIB:-}", compose_text)
        self.assertIn("FI_INSERT_CONCURRENCY: ${FI_INSERT_CONCURRENCY:-}", compose_text)

        distributed_text = (ROOT / "docker-compose.distributed.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            'TEMPORAL_DISABLE_WRITE_ACTIONS: "${TEMPORAL_DISABLE_WRITE_ACTIONS:-true}"',
            distributed_text,
        )
        self.assertIn("image: temporalio/admin-tools:1.29.7", distributed_text)


class StandaloneLogHandoffTests(unittest.TestCase):
    """The root handoff protects Django logs before uid 10001 takes over."""

    START_SCRIPT = STANDALONE / "bin" / "start"

    def test_start_prepares_existing_logs_before_dropping_root(self):
        with tempfile.TemporaryDirectory(prefix="standalone-logs-") as tmp:
            root = Path(tmp)
            logs = root / "tfc" / "logs"
            logs.mkdir(parents=True)
            wsgi = logs / "wsgi.log"
            wsgi.write_text("created by an early root manage.py\n")
            outside = root / "outside.log"
            outside.write_text("keep this target untouched\n")
            (logs / "rotated.log").symlink_to(outside)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            calls = root / "chown.calls"
            (fake_bin / "chown").write_text(
                '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$PREPARE_LOG"\n'
            )
            (fake_bin / "chown").chmod(0o755)

            def run_prepare(path: Path) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [
                        "bash",
                        "-euo",
                        "pipefail",
                        "-c",
                        'source "$1"; prepare_backend_logs "$2"',
                        "test",
                        str(self.START_SCRIPT),
                        str(path),
                    ],
                    env={
                        "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                        "LC_ALL": "C",
                        "PREPARE_LOG": str(calls),
                    },
                    text=True,
                    capture_output=True,
                    check=False,
                )

            result = run_prepare(logs)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(wsgi.exists())
            self.assertEqual(outside.read_text(), "keep this target untouched\n")
            fresh_logs = root / "fresh" / "tfc" / "logs"
            fresh_logs.mkdir(parents=True)
            fresh_result = run_prepare(fresh_logs)
            self.assertEqual(fresh_result.returncode, 0, fresh_result.stderr)
            self.assertTrue((fresh_logs / "wsgi.log").is_file())
            chown_calls = calls.read_text().splitlines()
            self.assertTrue(any("10001:10001" in call for call in chown_calls))
            self.assertTrue(any(str(wsgi) in call for call in chown_calls))

        start = self.START_SCRIPT.read_text()
        self.assertLess(
            start.rfind("prepare_backend_logs"), start.index("exec setpriv")
        )

    def test_install_migration_and_manage_execs_are_uid_10001_for_standalone(self):
        install = (ROOT / "bin" / "install").read_text()
        self.assertIn('APP_EXEC_USER="--user 10001"', install)
        for command in (
            '( $DC exec -T $APP_EXEC_USER "$APP_SVC" python -c',
            "sql_ddl_raw=$($DC exec -T $APP_EXEC_USER",
            'backfill_rerun="$DC exec -T ${APP_EXEC_USER_TEXT}-e',
            "if backfill_out=$($DC exec -T $APP_EXEC_USER",
            "if cu_out=$(printf '%s\\n' \"$USER_PASS\" | $DC exec -T $APP_EXEC_USER",
        ):
            self.assertIn(command, install)

        powershell = (ROOT / "bin" / "install.ps1").read_text()
        self.assertIn("$AppExecUserArgs = @()", powershell)
        self.assertIn(
            "if ($AppService -eq 'app') { $AppExecUserArgs = @('--user', '10001') }",
            powershell,
        )
        self.assertIn("$ExecUserArgs", powershell)
        for command in (
            "@ExecUserArgs $Service python -c",
            "@AppExecUserArgs -e SERVICE_TYPE=bootstrap",
            '@AppExecUserArgs -e "FUTURE_AGI_TELEMETRY_TIMEOUT_SECONDS=',
        ):
            self.assertIn(command, powershell)

    def test_standalone_manage_commands_are_explicitly_uid_10001(self):
        paths = (
            ROOT / "INSTALLATION.md",
            ROOT / ".env.example",
            ROOT / "deploy" / "env-reference.toml",
            ROOT / "deploy" / "update" / "README.md",
            ROOT / "futureagi" / "omega_hub" / "ops" / "RUNBOOK.md",
            ROOT
            / "futureagi"
            / "tracer"
            / "services"
            / "derived_metrics"
            / "schema_install.py",
        )
        for path in paths:
            for line in path.read_text().splitlines():
                if re.search(r"docker compose exec.*\bapp python manage\.py", line):
                    self.assertIn("--user 10001", line, path)

        setup = (ROOT / "futureagi" / "tfc" / "utils" / "install_setup.py").read_text()
        self.assertIn(
            'user = "--user 10001 " if service == "app" else ""',
            setup,
        )


if __name__ == "__main__":
    unittest.main()
