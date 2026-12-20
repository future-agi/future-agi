"""Tests for the HTTP Request runner: SSRF guard, interpolation, retries.

The SSRF cases run the real pinned guard (``tfc.utils.ssrf_guard.safe_fetch``)
against a local HTTP server, with the DNS answer stubbed where a test needs a
public name.
"""

import base64
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
import urllib3

from agent_playground.services.engine.node_runner import get_runner, has_runner
from agent_playground.services.engine.runners import http_request as runner_module
from agent_playground.services.engine.runners.http_request import (
    HttpRequestRunner,
    SSRFError,
    interpolate_structure,
    interpolate_template,
)
from tfc.utils import ssrf_guard
from tfc.utils.ssrf_guard import SsrfBlocked, SsrfResponse

PUBLIC_IP = "93.184.216.34"
_SAFE_FETCH = "agent_playground.services.engine.runners.http_request.safe_fetch"
_SLEEP = "agent_playground.services.engine.runners.http_request.time.sleep"


# ---------------------------------------------------------------------------
# Local servers
# ---------------------------------------------------------------------------


class _Server:
    """A local HTTP server that records hits and serves a fixed body."""

    def __init__(self, body: bytes, content_type: str = "text/plain"):
        server = self
        self.hits = 0
        self.body = body

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                server.hits += 1
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(server.body)))
                self.end_headers()
                try:
                    self.wfile.write(server.body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _route_public_ip_to(server: _Server, dialled: list[str]):
    """Patch the pinned pool so the public address reaches ``server``.

    Records every address the guard dials. Any other address is dialled for
    real, so a connection to 127.0.0.1 would reach the internal server.
    """
    real_open = ssrf_guard._open_pinned_pool

    def fake_open(scheme, pinned_ip, host, port, timeout, ca_cert_data=None):
        dialled.append(str(pinned_ip))
        if str(pinned_ip) == PUBLIC_IP:
            return urllib3.HTTPConnectionPool(
                "127.0.0.1", port=server.port, timeout=timeout, retries=False
            )
        return real_open(scheme, pinned_ip, host, port, timeout, ca_cert_data)

    return patch.object(ssrf_guard, "_open_pinned_pool", fake_open)


def _stub_dns(answers_by_host: dict[str, list[str]], lookups: list[str]):
    """Answer each lookup of a host with the next address in its list."""
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host in answers_by_host:
            lookups.append(host)
            answers = answers_by_host[host]
            if not answers:
                raise socket.gaierror(socket.EAI_NONAME, "not found")
            ip = answers.pop(0) if len(answers) > 1 else answers[0]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    return patch.object(socket, "getaddrinfo", fake_getaddrinfo)


def _config(url, **overrides):
    config = {"method": "GET", "url": url}
    config.update(overrides)
    return config


def _run(config, inputs=None):
    return HttpRequestRunner().run(config, inputs or {}, {})


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestRunnerRegistration:
    def test_runner_registered(self):
        assert has_runner("http_request")

    def test_get_runner_returns_instance(self):
        runner = get_runner("http_request")
        assert isinstance(runner, HttpRequestRunner)


# ---------------------------------------------------------------------------
# SSRF guard, through the real pinned fetch
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestSsrfGuard:
    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "ftp://example.com/file",
            "gopher://example.com/",
            "http://",
            "http://127.0.0.1/",
            "http://10.0.0.1/",
            "http://192.168.1.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://localhost/",
            "http://redis:6379/",
            "http://metadata.google.internal/",
            "http://user:pw@example.com/",
        ],
    )
    def test_blocked_urls(self, url):
        with pytest.raises(SSRFError):
            _run(_config(url))

    def test_unresolvable_hostname_blocked(self):
        lookups: list[str] = []
        with _stub_dns({"nowhere.example.com": []}, lookups):
            with pytest.raises(SSRFError):
                _run(_config("http://nowhere.example.com/"))

    def test_direct_loopback_never_reaches_the_server(self):
        with _Server(b"INTERNAL-ONLY") as internal:
            with pytest.raises(SSRFError) as exc:
                _run(_config(f"http://127.0.0.1:{internal.port}/"))
        assert internal.hits == 0
        # The internal address is not echoed back to the user.
        assert "127.0.0.1" not in str(exc.value)

    def test_dns_rebinding_cannot_reach_internal_address(self):
        """A host that answers a public address, then 127.0.0.1, is fetched
        once from the checked public address; the internal one is never
        dialled."""
        with _Server(b"INTERNAL-ONLY") as internal, _Server(b"PUBLIC") as public:
            lookups: list[str] = []
            dialled: list[str] = []
            answers = {"rebind.example.com": [PUBLIC_IP, "127.0.0.1"]}
            with _stub_dns(answers, lookups), _route_public_ip_to(public, dialled):
                result = _run(
                    _config(f"http://rebind.example.com:{internal.port}/data")
                )

        assert result["response"]["status_code"] == 200
        assert result["response"]["body"] == "PUBLIC"
        assert lookups == ["rebind.example.com"]
        assert dialled == [PUBLIC_IP]
        assert internal.hits == 0
        assert public.hits == 1

    def test_host_resolving_to_internal_address_blocked(self):
        with _Server(b"INTERNAL-ONLY") as internal:
            lookups: list[str] = []
            with _stub_dns({"internal.example.com": ["127.0.0.1"]}, lookups):
                with pytest.raises(SSRFError):
                    _run(_config(f"http://internal.example.com:{internal.port}/"))
        assert internal.hits == 0


@pytest.mark.unit
class TestResponseSizeCap:
    def test_large_body_is_cut_at_the_cap(self):
        cap = 1024
        with _Server(b"x" * (3 * 1024 * 1024)) as public:
            lookups: list[str] = []
            dialled: list[str] = []
            with (
                _stub_dns({"big.example.com": [PUBLIC_IP]}, lookups),
                _route_public_ip_to(public, dialled),
                patch.object(runner_module, "_MAX_RESPONSE_BYTES", cap),
            ):
                result = _run(_config(f"http://big.example.com:{public.port}/"))
        assert result["response"]["body"] == "x" * cap

    def test_fetch_is_bounded_and_streamed(self):
        with patch(_SAFE_FETCH) as fetch:
            fetch.return_value = SsrfResponse(200, {}, b"ok", "https://e.com")
            _run(_config("https://api.example.com/"))
        kwargs = fetch.call_args.kwargs
        assert kwargs["max_bytes"] == 5 * 1024 * 1024
        assert kwargs["truncate_at_max_bytes"] is True
        assert kwargs["follow_redirects"] is False


# ---------------------------------------------------------------------------
# Interpolation
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestInterpolation:
    def test_simple_variable(self):
        result = interpolate_template(
            "https://api.example.com/users/{{user_id}}", {"user_id": "42"}
        )
        assert result == "https://api.example.com/users/42"

    def test_whitespace_in_placeholder(self):
        result = interpolate_template("Hello {{ name }}", {"name": "Ada"})
        assert result == "Hello Ada"

    def test_multiple_variables(self):
        result = interpolate_template("{{a}}-{{b}}-{{a}}", {"a": "1", "b": "2"})
        assert result == "1-2-1"

    def test_dict_value_serialized_as_json(self):
        result = interpolate_template("{{payload}}", {"payload": {"k": "v"}})
        assert result == '{"k": "v"}'

    def test_unresolved_variable_raises(self):
        with pytest.raises(ValueError):
            interpolate_template("{{missing}}", {})

    def test_interpolate_structure_nested(self):
        body = {
            "name": "{{name}}",
            "tags": ["{{tag}}", "static"],
            "nested": {"id": "{{id}}"},
        }
        result = interpolate_structure(body, {"name": "Ada", "tag": "x", "id": "7"})
        assert result == {
            "name": "Ada",
            "tags": ["x", "static"],
            "nested": {"id": "7"},
        }

    def test_interpolate_structure_non_string_passthrough(self):
        assert interpolate_structure(42, {}) == 42
        assert interpolate_structure(None, {}) is None


# ---------------------------------------------------------------------------
# Execution (fetch stubbed)
# ---------------------------------------------------------------------------


def _response(status_code=200, json_body=None, text_body=None, content_type=None):
    if json_body is not None:
        content = json.dumps(json_body).encode()
        content_type = content_type or "application/json"
    else:
        content = (text_body or "").encode()
        content_type = content_type or "text/plain"
    return SsrfResponse(
        status_code, {"Content-Type": content_type}, content, "https://e.com"
    )


@pytest.mark.unit
class TestRunnerExecution:
    @patch(_SAFE_FETCH)
    def test_get_request_returns_parsed_json(self, fetch):
        fetch.return_value = _response(json_body={"id": 1, "name": "Ada"})
        result = _run(_config("https://api.example.com/users/1"))
        assert result["response"]["status_code"] == 200
        assert result["response"]["body"] == {"id": 1, "name": "Ada"}
        assert fetch.call_args.kwargs["method"] == "GET"

    @patch(_SAFE_FETCH)
    def test_url_interpolation_before_request(self, fetch):
        fetch.return_value = _response(json_body={})
        _run(_config("https://api.example.com/users/{{user_id}}"), {"user_id": "42"})
        assert fetch.call_args.args[0] == "https://api.example.com/users/42"

    @patch(_SAFE_FETCH)
    def test_bearer_auth_sets_header(self, fetch):
        fetch.return_value = _response(json_body={})
        _run(
            _config(
                "https://api.example.com/",
                auth={"type": "bearer", "token": "{{token}}"},
            ),
            {"token": "abc123"},
        )
        assert fetch.call_args.kwargs["headers"]["Authorization"] == "Bearer abc123"

    @patch(_SAFE_FETCH)
    def test_basic_auth_sets_header(self, fetch):
        fetch.return_value = _response(json_body={})
        _run(
            _config(
                "https://api.example.com/",
                auth={"type": "basic", "username": "admin", "password": "{{pw}}"},
            ),
            {"pw": "s3cret"},
        )
        expected = base64.b64encode(b"admin:s3cret").decode()
        assert fetch.call_args.kwargs["headers"]["Authorization"] == f"Basic {expected}"

    @patch(_SAFE_FETCH)
    def test_dict_body_sent_as_json(self, fetch):
        fetch.return_value = _response(json_body={})
        _run(
            _config(
                "https://api.example.com/",
                method="POST",
                body={"name": "{{name}}", "tags": ["{{tag}}"]},
            ),
            {"name": "Ada", "tag": "x"},
        )
        kwargs = fetch.call_args.kwargs
        assert json.loads(kwargs["body"]) == {"name": "Ada", "tags": ["x"]}
        assert kwargs["headers"]["Content-Type"] == "application/json"

    @patch(_SAFE_FETCH)
    def test_string_body_sent_as_bytes(self, fetch):
        fetch.return_value = _response(json_body={})
        _run(
            _config(
                "https://api.example.com/",
                method="POST",
                body="hello {{name}}",
                headers={"Content-Type": "text/plain"},
            ),
            {"name": "Ada"},
        )
        kwargs = fetch.call_args.kwargs
        assert kwargs["body"] == b"hello Ada"
        assert kwargs["headers"]["Content-Type"] == "text/plain"

    @patch(_SLEEP)
    @patch(_SAFE_FETCH)
    def test_retries_on_failure_then_succeeds(self, fetch, sleep):
        fetch.side_effect = [
            ValueError("Cannot access URL: connection refused"),
            _response(json_body={"ok": True}),
        ]
        result = _run(_config("https://api.example.com/", retries=2))
        assert result["response"]["body"] == {"ok": True}
        assert fetch.call_count == 2
        assert sleep.call_count == 1

    @patch(_SLEEP)
    @patch(_SAFE_FETCH)
    def test_retries_back_off(self, fetch, sleep):
        fetch.side_effect = TimeoutError("deadline")
        with pytest.raises(RuntimeError, match="timed out"):
            _run(_config("https://api.example.com/", retries=3, timeout=5))
        assert fetch.call_count == 4
        delays = [call.args[0] for call in sleep.call_args_list]
        assert delays == sorted(delays) and delays[0] > 0

    @patch(_SLEEP)
    @patch(_SAFE_FETCH)
    def test_retries_exhausted_raises(self, fetch, sleep):
        fetch.side_effect = ValueError("Cannot access URL: connection refused")
        with pytest.raises(RuntimeError, match="HTTP request failed"):
            _run(_config("https://api.example.com/", retries=1))
        assert fetch.call_count == 2

    @patch(_SLEEP)
    @patch(_SAFE_FETCH)
    def test_post_is_not_retried(self, fetch, sleep):
        fetch.side_effect = ValueError("Cannot access URL: connection reset")
        with pytest.raises(RuntimeError):
            _run(_config("https://api.example.com/", method="POST", retries=5))
        assert fetch.call_count == 1
        sleep.assert_not_called()

    @patch(_SLEEP)
    @patch(_SAFE_FETCH)
    def test_blocked_address_is_not_retried(self, fetch, sleep):
        fetch.side_effect = SsrfBlocked("URL host 'x' resolves to 10.0.0.1")
        with pytest.raises(SSRFError) as exc:
            _run(_config("https://api.example.com/", retries=5))
        assert fetch.call_count == 1
        assert "10.0.0.1" not in str(exc.value)
        sleep.assert_not_called()

    def test_missing_url_raises(self):
        with pytest.raises(ValueError):
            _run({"method": "GET"})

    def test_unsupported_method_raises(self):
        with pytest.raises(ValueError):
            _run(_config("https://api.example.com/", method="TRACE"))

    @patch(_SAFE_FETCH)
    def test_out_of_bounds_config_rejected_before_any_request(self, fetch):
        for overrides in ({"retries": 100000}, {"timeout": 100000}, {"timeout": 0}):
            with pytest.raises(ValueError):
                _run(_config("https://api.example.com/", **overrides))
        fetch.assert_not_called()

    @patch(_SAFE_FETCH)
    def test_literal_credential_rejected_before_any_request(self, fetch):
        with pytest.raises(ValueError, match="Credentials are not stored"):
            _run(
                _config(
                    "https://api.example.com/",
                    auth={"type": "bearer", "token": "sk-literal"},
                )
            )
        fetch.assert_not_called()

    @patch(_SAFE_FETCH)
    def test_redirect_returned_not_followed(self, fetch):
        fetch.return_value = SsrfResponse(
            302, {"Location": "http://169.254.169.254/"}, b"", "https://e.com"
        )
        result = _run(_config("https://api.example.com/"))
        assert result["response"]["status_code"] == 302
        assert fetch.call_count == 1
        assert fetch.call_args.kwargs["follow_redirects"] is False

    @patch(_SAFE_FETCH)
    def test_non_json_response_returns_text(self, fetch):
        fetch.return_value = _response(text_body="plain text")
        result = _run(_config("https://api.example.com/"))
        assert result["response"]["body"] == "plain text"

    @patch(_SAFE_FETCH)
    def test_timeout_passed_through(self, fetch):
        fetch.return_value = _response(json_body={})
        _run(_config("https://api.example.com/", timeout=15))
        kwargs = fetch.call_args.kwargs
        assert kwargs["timeout"] == 15
        assert kwargs["total_timeout"] == 15

    @patch(_SAFE_FETCH)
    def test_default_timeout(self, fetch):
        fetch.return_value = _response(json_body={})
        _run(_config("https://api.example.com/"))
        assert fetch.call_args.kwargs["total_timeout"] == 30

    @patch(_SAFE_FETCH)
    def test_transport_headers_are_not_overridable(self, fetch):
        fetch.return_value = _response(json_body={})
        _run(
            _config(
                "https://api.example.com/",
                headers={
                    "Host": "internal.service",
                    "Content-Length": "0",
                    "Transfer-Encoding": "chunked",
                    "X-Trace": "{{trace}}",
                },
            ),
            {"trace": "t-1"},
        )
        headers = fetch.call_args.kwargs["headers"]
        assert {k.lower() for k in headers} == {"x-trace"}
        assert headers["X-Trace"] == "t-1"
