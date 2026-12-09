"""Unit tests for the eval gate Action script.

The script is standard library only, so these tests need nothing beyond
pytest: no Django and no network. The redirect tests talk to an HTTP server
on 127.0.0.1 that the test starts itself. Run them with

    python -m pytest integrations/github-action/eval-gate/tests
"""

import importlib.util
import os
import sys
import threading
import urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "eval_gate.py"
_SPEC = importlib.util.spec_from_file_location("eval_gate", _SCRIPT)
eval_gate = importlib.util.module_from_spec(_SPEC)
sys.modules["eval_gate"] = eval_gate
_SPEC.loader.exec_module(eval_gate)

GateError = eval_gate.GateError
RateLimited = eval_gate.RateLimited


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    """Each test starts with none of the Action's inputs set."""
    for name in list(os.environ):
        if name.startswith(("GATE_", "FI_")) or name in (
            "GITHUB_OUTPUT",
            "GITHUB_STEP_SUMMARY",
            "GITHUB_EVENT_PATH",
        ):
            monkeypatch.delenv(name, raising=False)


# --- inputs -----------------------------------------------------------------


class TestPositiveInt:
    def test_default_when_unset(self):
        assert eval_gate._positive_int("GATE_TIMEOUT_SECONDS", 900) == 900

    def test_value_is_read(self, monkeypatch):
        monkeypatch.setenv("GATE_TIMEOUT_SECONDS", " 42 ")
        assert eval_gate._positive_int("GATE_TIMEOUT_SECONDS", 900) == 42

    @pytest.mark.parametrize("raw", ["abc", "1.5", "ten"])
    def test_non_integer_is_refused(self, monkeypatch, raw):
        monkeypatch.setenv("GATE_TIMEOUT_SECONDS", raw)
        with pytest.raises(GateError, match="must be a whole number"):
            eval_gate._positive_int("GATE_TIMEOUT_SECONDS", 900)

    @pytest.mark.parametrize("raw", ["0", "-5"])
    def test_zero_or_negative_is_refused(self, monkeypatch, raw):
        monkeypatch.setenv("GATE_TIMEOUT_SECONDS", raw)
        with pytest.raises(GateError, match="greater than 0"):
            eval_gate._positive_int("GATE_TIMEOUT_SECONDS", 900)

    def test_below_the_minimum_is_refused(self, monkeypatch):
        monkeypatch.setenv("GATE_POLL_INTERVAL_SECONDS", "4")
        with pytest.raises(GateError, match="at least 5"):
            eval_gate._positive_int("GATE_POLL_INTERVAL_SECONDS", 15, minimum=5)

    def test_the_minimum_itself_is_accepted(self, monkeypatch):
        monkeypatch.setenv("GATE_POLL_INTERVAL_SECONDS", "5")
        assert (
            eval_gate._positive_int("GATE_POLL_INTERVAL_SECONDS", 15, minimum=5) == 5
        )

    def test_poll_interval_minimum_is_five_seconds(self):
        assert eval_gate.MIN_POLL_INTERVAL_SECONDS >= 5


class TestBaseUrl:
    def test_https_is_accepted_without_a_trailing_slash(self):
        assert (
            eval_gate._base_url("https://api.example.com/", False)
            == "https://api.example.com"
        )

    def test_http_is_refused_without_the_opt_in(self):
        with pytest.raises(GateError, match="must use https"):
            eval_gate._base_url("http://api.example.com", False)

    def test_http_is_accepted_with_the_opt_in(self, capsys):
        assert (
            eval_gate._base_url("http://fi.internal:8000", True)
            == "http://fi.internal:8000"
        )
        assert "unencrypted" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "raw",
        ["ftp://api.example.com", "api.example.com", "/sdk", "https://"],
    )
    def test_non_absolute_or_other_scheme_is_refused(self, raw):
        with pytest.raises(GateError, match="absolute https"):
            eval_gate._base_url(raw, True)

    def test_credentials_in_the_url_are_refused_and_not_echoed(self):
        with pytest.raises(GateError) as error:
            eval_gate._base_url("https://user:hunter2@api.example.com", False)
        assert "hunter2" not in str(error.value)


class TestRetryAfter:
    def test_seconds(self):
        assert eval_gate._retry_after_seconds({"Retry-After": "12"}) == 12

    def test_http_date(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        later = datetime(2026, 1, 1, 12, 0, 30, tzinfo=timezone.utc)
        headers = {"Retry-After": format_datetime(later, usegmt=True)}
        assert eval_gate._retry_after_seconds(headers, now=now.timestamp()) == 30

    def test_date_in_the_past_is_zero(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        earlier = datetime(2026, 1, 1, 11, 0, 0, tzinfo=timezone.utc)
        headers = {"Retry-After": format_datetime(earlier, usegmt=True)}
        assert eval_gate._retry_after_seconds(headers, now=now.timestamp()) == 0

    def test_capped(self):
        headers = {"Retry-After": "86400"}
        assert (
            eval_gate._retry_after_seconds(headers) == eval_gate.MAX_RETRY_AFTER_SECONDS
        )

    @pytest.mark.parametrize("headers", [None, {}, {"Retry-After": "soon"}])
    def test_missing_or_unreadable_is_none(self, headers):
        assert eval_gate._retry_after_seconds(headers) is None


# --- _request and redirects ------------------------------------------------


class _Recorder:
    def __init__(self):
        self.requests = []


def _handler_for(recorder):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body=b"{}", headers=()):
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            # The headers object looks names up case-insensitively.
            recorder.requests.append((path, self.headers))
            port = self.server.server_address[1]
            if path == "/redirect":
                self._send(
                    302, headers=[("Location", f"http://127.0.0.1:{port}/landing")]
                )
            elif path == "/redirect-no-location":
                self._send(300)
            elif path == "/limited":
                self._send(429, b'{"detail": "slow down"}', [("Retry-After", "7")])
            else:
                self._send(200, b'{"result": {"status": "completed"}}')

    return Handler


@pytest.fixture
def server(monkeypatch):
    """A local HTTP server, and an opener that does not use any proxy."""
    recorder = _Recorder()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(recorder))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    # The module's opener is built at import time and may pick up a proxy from
    # the environment; use the same redirect handler without one.
    monkeypatch.setattr(
        eval_gate,
        "_OPENER",
        urllib.request.build_opener(
            urllib.request.ProxyHandler({}), eval_gate._RefuseRedirects
        ),
    )
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", recorder
    finally:
        httpd.shutdown()
        httpd.server_close()


KEYS = {"X-Api-Key": "test-api-key", "X-Secret-Key": "test-secret-key"}


class TestRequest:
    def test_module_opener_refuses_redirects(self):
        handlers = eval_gate._OPENER.handlers
        assert any(isinstance(h, eval_gate._RefuseRedirects) for h in handlers)
        assert not any(type(h) is urllib.request.HTTPRedirectHandler for h in handlers)

    def test_redirect_handler_raises_without_naming_the_target(self):
        request = urllib.request.Request("https://api.example.com/sdk/")
        with pytest.raises(GateError, match="does not follow redirects") as error:
            eval_gate._RefuseRedirects().redirect_request(
                request, None, 302, "Found", {}, "http://attacker.example/steal"
            )
        assert "attacker" not in str(error.value)

    def test_redirect_is_refused_and_keys_never_reach_the_target(self, server):
        base, recorder = server

        with pytest.raises(GateError, match="answered 302"):
            eval_gate._request("GET", f"{base}/redirect", headers=KEYS)

        assert [path for path, _ in recorder.requests] == ["/redirect"]

    def test_3xx_without_location_is_refused(self, server):
        base, _ = server
        with pytest.raises(GateError, match="answered 300"):
            eval_gate._request("GET", f"{base}/redirect-no-location", headers=KEYS)

    def test_success_returns_status_body_and_headers(self, server):
        base, recorder = server

        result = eval_gate._request("GET", f"{base}/ok", headers=KEYS)

        assert result.status == 200
        assert result.body == {"result": {"status": "completed"}}
        assert result.headers.get("Content-Type") == "application/json"
        _, sent = recorder.requests[0]
        assert sent.get("X-Api-Key") == "test-api-key"

    def test_error_status_keeps_its_headers(self, server):
        base, _ = server

        result = eval_gate._request("GET", f"{base}/limited", headers=KEYS)

        assert result.status == 429
        assert result.headers.get("Retry-After") == "7"

    def test_client_fetch_turns_429_into_rate_limited(self, server):
        base, _ = server
        client = eval_gate.FutureAGIClient(base, "k", "s")
        client.url = f"{base}/limited"

        with pytest.raises(RateLimited) as error:
            client.fetch("project", "v1")

        assert error.value.retry_after == 7


# --- the poll loop -----------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeClient:
    """Answers fetch() from a script; an exception in it is raised."""

    def __init__(self, *answers, repeat_last=False):
        self.answers = list(answers)
        self.repeat_last = repeat_last
        self.calls = 0

    def fetch(self, project_name, version):
        self.calls += 1
        if len(self.answers) > 1 or not self.repeat_last:
            answer = self.answers.pop(0)
        else:
            answer = self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


PROCESSING = {"status": "processing"}


def _completed(version="v1"):
    return {
        "status": "completed",
        "evaluation_runs": [{"version": version, "verdict": {"status": "pass"}}],
    }


def _wait(client, fake, timeout=900, interval=15):
    return eval_gate._wait_for_run(
        client, "project", "v1", timeout, interval, clock=fake.clock, sleep=fake.sleep
    )


class TestWaitForRun:
    def test_polls_until_completed(self):
        fake = FakeClock()
        client = FakeClient(PROCESSING, PROCESSING, _completed())

        run = _wait(client, fake)

        assert run["version"] == "v1"
        assert fake.sleeps == [15, 15]
        assert client.calls == 3

    def test_rate_limit_waits_for_retry_after(self):
        fake = FakeClock()
        client = FakeClient(RateLimited("429", retry_after=30), _completed())

        assert _wait(client, fake, interval=5)["version"] == "v1"
        assert fake.sleeps == [30]

    def test_short_retry_after_still_waits_the_interval(self):
        fake = FakeClock()
        client = FakeClient(RateLimited("429", retry_after=2), _completed())

        _wait(client, fake, interval=5)

        assert fake.sleeps == [5]

    def test_rate_limit_without_retry_after_waits_the_interval(self):
        fake = FakeClock()
        client = FakeClient(RateLimited("429"), _completed())

        _wait(client, fake, interval=10)

        assert fake.sleeps == [10]

    def test_last_wait_ends_at_the_deadline(self):
        fake = FakeClock()
        client = FakeClient(PROCESSING, repeat_last=True)

        with pytest.raises(GateError, match="still processing after 20 seconds"):
            _wait(client, fake, timeout=20, interval=15)

        assert fake.sleeps == [15, 5]
        assert client.calls == 3

    def test_rate_limited_until_the_timeout_fails(self):
        fake = FakeClock()
        client = FakeClient(RateLimited("429", retry_after=60), repeat_last=True)

        with pytest.raises(GateError, match="still rate limiting"):
            _wait(client, fake, timeout=100, interval=5)

        assert fake.sleeps == [60, 40]

    def test_other_errors_are_not_retried(self):
        fake = FakeClock()
        client = FakeClient(GateError("Reading the run failed (500)"))

        with pytest.raises(GateError, match="500"):
            _wait(client, fake)

        assert fake.sleeps == []

    def test_completed_response_without_the_version_fails(self):
        fake = FakeClock()
        client = FakeClient(_completed(version="other"))

        with pytest.raises(GateError, match="did not include version"):
            _wait(client, fake)


# --- run_gate and main -------------------------------------------------------


def _required_inputs(monkeypatch):
    monkeypatch.setenv("FI_API_KEY", "k")
    monkeypatch.setenv("FI_SECRET_KEY", "s")
    monkeypatch.setenv("GATE_PROJECT_NAME", "project")
    monkeypatch.setenv("GATE_VERSION", "v1")


def _no_requests(*args, **kwargs):
    raise AssertionError("no request may be sent")


class TestRunGateInputs:
    def test_missing_key_is_refused(self, monkeypatch):
        monkeypatch.setattr(eval_gate, "_request", _no_requests)
        with pytest.raises(GateError, match="api-key input is required"):
            eval_gate.run_gate()

    def test_http_base_url_is_refused_before_any_request(self, monkeypatch):
        _required_inputs(monkeypatch)
        monkeypatch.setenv("FI_BASE_URL", "http://api.example.com")
        monkeypatch.setattr(eval_gate, "_request", _no_requests)

        with pytest.raises(GateError, match="must use https"):
            eval_gate.run_gate()

    def test_fast_poll_interval_is_refused(self, monkeypatch):
        _required_inputs(monkeypatch)
        monkeypatch.setenv("GATE_POLL_INTERVAL_SECONDS", "1")
        monkeypatch.setattr(eval_gate, "_request", _no_requests)

        with pytest.raises(GateError, match="at least 5"):
            eval_gate.run_gate()


class TestExitCode:
    @pytest.mark.parametrize(
        "status,fail_on_verdict,expected",
        [
            ("pass", None, 0),
            ("neutral", None, 0),
            ("fail", None, 1),
            ("fail", "true", 1),
            ("fail", "false", 0),
            ("fail", "FALSE", 0),
        ],
    )
    def test_verdict_status(self, monkeypatch, status, fail_on_verdict, expected):
        monkeypatch.setattr(eval_gate, "run_gate", lambda: status)
        if fail_on_verdict is not None:
            monkeypatch.setenv("GATE_FAIL_ON_VERDICT", fail_on_verdict)

        assert eval_gate.main() == expected

    @pytest.mark.parametrize(
        "error",
        [GateError("broken"), RateLimited("still limited", retry_after=5)],
    )
    def test_gate_errors_fail_the_job(self, monkeypatch, capsys, error):
        def raise_error():
            raise error

        monkeypatch.setattr(eval_gate, "run_gate", raise_error)

        assert eval_gate.main() == 1
        assert f"::error::{error}" in capsys.readouterr().out

    def test_gate_errors_fail_even_when_fail_on_verdict_is_off(self, monkeypatch):
        def raise_error():
            raise GateError("broken")

        monkeypatch.setattr(eval_gate, "run_gate", raise_error)
        monkeypatch.setenv("GATE_FAIL_ON_VERDICT", "false")

        assert eval_gate.main() == 1


# --- the PR comment ----------------------------------------------------------


class TestFindGateComment:
    MARKER = eval_gate.COMMENT_MARKER.format(project="project")
    BOT = eval_gate.DEFAULT_COMMENT_AUTHOR

    def _comment(self, login, body, url):
        return {"user": {"login": login}, "body": body, "url": url}

    def test_only_the_bot_comment_with_the_marker_matches(self):
        comments = [
            self._comment("someone", f"{self.MARKER}\nfake report", "u1"),
            self._comment(self.BOT, "unrelated bot comment", "u2"),
            "not a comment",
            self._comment(self.BOT, f"{self.MARKER}\nreport", "u3"),
        ]

        found = eval_gate.find_gate_comment(comments, self.MARKER, self.BOT)

        assert found["url"] == "u3"

    def test_marker_from_another_account_is_ignored(self):
        comments = [self._comment("someone", self.MARKER, "u1")]

        assert eval_gate.find_gate_comment(comments, self.MARKER, self.BOT) is None

    def test_comment_without_a_user_is_ignored(self):
        comments = [{"body": self.MARKER, "url": "u1", "user": None}]

        assert eval_gate.find_gate_comment(comments, self.MARKER, self.BOT) is None

    def test_configured_author_is_used(self, monkeypatch):
        sent = []

        def fake_request(method, url, *, headers, body=None):
            sent.append((method, url))
            if method == "GET":
                return eval_gate.HttpResult(
                    200,
                    [
                        self._comment(self.BOT, self.MARKER, "bot-url"),
                        self._comment("release-app[bot]", self.MARKER, "app-url"),
                    ],
                    {},
                )
            return eval_gate.HttpResult(200, {}, {})

        monkeypatch.setattr(eval_gate, "_request", fake_request)
        monkeypatch.setattr(eval_gate, "_pull_request_number", lambda: 7)
        monkeypatch.setenv("GATE_GITHUB_TOKEN", "token")
        monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
        monkeypatch.setenv("GATE_COMMENT_AUTHOR", "release-app[bot]")

        eval_gate.comment_on_pull_request("project", "report")

        assert sent[-1] == ("PATCH", "app-url")
