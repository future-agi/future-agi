"""Outbound HTTP client spans redact URL credentials and private URL paths."""

import asyncio
import io
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpcore
import httpx
import pytest
import requests
import urllib3
from opentelemetry import trace
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from PIL import Image

from tfc.telemetry import instrumentation
from tfc.utils.redaction import http_client_span_url_scope
from tfc.utils.ssrf_guard import safe_fetch
from tfc.utils.storage import download_image_from_url


@pytest.fixture
def http_span_exporter(monkeypatch):
    """Apply HTTP client instrumentors with redaction hooks, exporting to memory."""
    httpx_inst = HTTPXClientInstrumentor()
    urllib3_inst = URLLib3Instrumentor()
    requests_inst = RequestsInstrumentor()
    was_httpx = httpx_inst.is_instrumented_by_opentelemetry
    was_urllib3 = urllib3_inst.is_instrumented_by_opentelemetry
    was_requests = requests_inst.is_instrumented_by_opentelemetry
    if was_httpx:
        httpx_inst.uninstrument()
    if was_urllib3:
        urllib3_inst.uninstrument()
    if was_requests:
        requests_inst.uninstrument()

    real_provider = trace.get_tracer_provider()
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)

    assert instrumentation.instrument_httpx()
    assert instrumentation.instrument_urllib3()
    assert instrumentation.instrument_requests()
    try:
        yield exporter
    finally:
        httpx_inst.uninstrument()
        urllib3_inst.uninstrument()
        requests_inst.uninstrument()
        if was_httpx:
            httpx_inst.instrument(
                tracer_provider=real_provider,
                request_hook=instrumentation._httpx_request_hook,
                response_hook=instrumentation._httpx_response_hook,
                async_request_hook=instrumentation._httpx_async_request_hook,
                async_response_hook=instrumentation._httpx_async_response_hook,
            )
        if was_urllib3:
            urllib3_inst.instrument(
                tracer_provider=real_provider,
                url_filter=instrumentation._http_client_url_filter,
                request_hook=instrumentation._urllib3_request_hook,
            )
        if was_requests:
            requests_inst.instrument(
                tracer_provider=real_provider,
                request_hook=instrumentation._requests_request_hook,
                response_hook=instrumentation._requests_response_hook,
            )


@pytest.fixture
def loopback_public_http(monkeypatch):
    """Run safe_fetch against a local HTTP server while keeping real urllib3 spans."""
    state = SimpleNamespace(routes={}, fail_connect=False)

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path_only = urlsplit(self.path).path
            status, headers, body = state.routes.get(
                path_only,
                (404, {"Content-Type": "text/plain"}, b"Not found"),
            )
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for header_name, header_value in headers.items():
                self.send_header(header_name, header_value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()

    real_getaddrinfo = socket.getaddrinfo
    real_create_connection = socket.create_connection
    stub_hosts = {"docs.customer.example", "cdn.customer.example"}

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host in stub_hosts:
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("93.184.216.34", port or 0),
                )
            ]
        return real_getaddrinfo(host, port, *args, **kwargs)

    def connect_to_fixture(connection):
        assert connection.host == "93.184.216.34"
        if state.fail_connect:
            raise OSError("connection refused")
        return real_create_connection(server.server_address, connection.timeout)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(
        urllib3.connection.HTTPConnection, "_new_conn", connect_to_fixture
    )
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        serving.join(timeout=2)


def _only_span(exporter):
    spans = exporter.get_finished_spans()
    assert len(spans) == 1, [span.name for span in spans]
    return spans[0]


def _span_url(span) -> str:
    attrs = span.attributes or {}
    value = attrs.get("http.url") or attrs.get("url.full")
    assert isinstance(value, str)
    return value


def _assert_none_leaked(span, sensitive_values: list[str]) -> None:
    seen = repr(
        (
            span.name,
            dict(span.attributes or {}),
            span.status.description,
            [(event.name, dict(event.attributes or {})) for event in span.events],
        )
    )
    leaked = [value for value in sensitive_values if value in seen]
    assert not leaked, f"Sensitive values {leaked!r} leaked in span: {seen}"


def _valid_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (1, 1), color="red").save(buf, format="PNG")
    return buf.getvalue()


def test_httpx_sync_keyed_connector_url_masks_credentials_and_userinfo(
    http_span_exporter, monkeypatch
):
    def fake_handle(_pool, _request):
        return httpcore.Response(
            200,
            headers=[(b"content-type", b"application/json")],
            content=b'{"ok": true}',
        )

    monkeypatch.setattr(httpcore.ConnectionPool, "handle_request", fake_handle)
    url = (
        "https://alice:topsecret@mcp.partner.example/v1/tools"
        "?api_key=sk-live-secret-999&mode=sse#access_token=fragsecret"
    )
    with httpx.Client(trust_env=False) as client:
        response = client.post(url, json={"method": "tools/list"})

    assert response.status_code == 200
    span = _only_span(http_span_exporter)
    expected_url = "https://***:***@mcp.partner.example/v1/tools?api_key=***&mode=sse"
    assert span.name == "POST mcp.partner.example/v1/tools"
    assert _span_url(span) == expected_url
    _assert_none_leaked(
        span, ["alice", "topsecret", "sk-live-secret-999", "fragsecret"]
    )


def test_httpx_async_keyed_connector_url_masks_credentials_and_userinfo(
    http_span_exporter, monkeypatch
):
    async def fake_handle(_pool, _request):
        return httpcore.Response(
            200,
            headers=[(b"content-type", b"application/json")],
            content=b'{"ok": true}',
        )

    monkeypatch.setattr(
        httpcore.AsyncConnectionPool, "handle_async_request", fake_handle
    )
    url = (
        "https://sk-user-token@mcp.partner.example/v1/mcp"
        "?access_token=tok-secret-888&api_key=sk-999&stream=1"
    )

    async def send():
        async with httpx.AsyncClient(trust_env=False) as client:
            return await client.post(url, json={"method": "tools/list"})

    response = asyncio.run(send())
    assert response.status_code == 200
    span = _only_span(http_span_exporter)
    expected_url = (
        "https://***@mcp.partner.example/v1/mcp"
        "?access_token=***&api_key=***&stream=1"
    )
    assert span.name == "POST mcp.partner.example/v1/mcp"
    assert _span_url(span) == expected_url
    _assert_none_leaked(span, ["sk-user-token", "tok-secret-888", "sk-999"])


def test_httpx_failed_request_still_redacts_url_attributes(
    http_span_exporter, monkeypatch
):
    def fail(_pool, _request):
        raise httpcore.ConnectError("connection refused")

    monkeypatch.setattr(httpcore.ConnectionPool, "handle_request", fail)
    url = "https://mcp.partner.example/v1/tools?api_key=sk-fail-777&mode=sse"
    with httpx.Client(trust_env=False) as client:
        with pytest.raises(httpx.ConnectError):
            client.get(url)

    span = _only_span(http_span_exporter)
    expected_url = "https://mcp.partner.example/v1/tools?api_key=***&mode=sse"
    assert span.name == "GET mcp.partner.example/v1/tools"
    assert _span_url(span) == expected_url
    _assert_none_leaked(span, ["sk-fail-777"])


def test_httpx_in_path_redaction_scope_redacts_media_storage_url(
    http_span_exporter, monkeypatch
):
    png = _valid_png_bytes()

    def fake_handle(_pool, _request):
        return httpcore.Response(
            200,
            headers=[(b"content-type", b"image/png")],
            content=png,
        )

    monkeypatch.setattr(httpcore.ConnectionPool, "handle_request", fake_handle)
    url = (
        "https://minio.partner.example:9000/falcon-uploads/org-42/private-diagram.png"
        "?X-Amz-Signature=sig999&X-Amz-Credential=AKIASECRET"
    )
    with http_client_span_url_scope(redact_path=True):
        with httpx.Client(trust_env=False) as client:
            response = client.get(url)

    assert response.status_code == 200
    span = _only_span(http_span_exporter)
    expected_url = "https://minio.partner.example:9000/{segment}/{segment}/{segment}"
    assert span.name == "GET minio.partner.example:9000/{segment}/{segment}/{segment}"
    assert _span_url(span) == expected_url
    _assert_none_leaked(
        span,
        [
            "falcon-uploads",
            "org-42",
            "private-diagram.png",
            "sig999",
            "AKIASECRET",
        ],
    )


def test_safe_fetch_success_and_connection_error_redact_path_and_query(
    http_span_exporter, loopback_public_http
):
    loopback_public_http.routes["/private-org/q4-plan/brief.txt"] = (
        200,
        {"Content-Type": "text/plain"},
        b"ok",
    )
    url = (
        "http://docs.customer.example/private-org/q4-plan/brief.txt"
        "?token=tok-oss&draft=confidential"
    )
    response = safe_fetch(url, method="GET", timeout=5)
    assert response.status_code == 200

    span = _only_span(http_span_exporter)
    expected_url = "http://docs.customer.example/{segment}/{segment}/{segment}"
    assert span.name == "GET docs.customer.example/{segment}/{segment}/{segment}"
    assert _span_url(span) == expected_url
    _assert_none_leaked(
        span, ["private-org", "q4-plan", "brief.txt", "tok-oss", "confidential"]
    )

    http_span_exporter.clear()
    loopback_public_http.fail_connect = True
    with pytest.raises(ValueError, match="Cannot access URL"):
        safe_fetch(url, method="GET", timeout=5)

    failed_span = _only_span(http_span_exporter)
    assert failed_span.name == "GET docs.customer.example/{segment}/{segment}/{segment}"
    assert _span_url(failed_span) == expected_url
    _assert_none_leaked(
        failed_span, ["private-org", "q4-plan", "brief.txt", "tok-oss", "confidential"]
    )


@pytest.mark.requires_ee
def test_falcon_link_fetch_success_redacts_path_and_query(
    http_span_exporter, loopback_public_http
):
    from ee.falcon_ai.url_fetcher import fetch_url_content

    loopback_public_http.routes["/private-org/q4-merger-plan/secret-doc.html"] = (
        200,
        {"Content-Type": "text/html; charset=utf-8"},
        b"<html><body><p>Fetched private page</p></body></html>",
    )
    url = (
        "http://docs.customer.example/private-org/q4-merger-plan/secret-doc.html"
        "?token=tok123&draft=confidential"
    )
    result = fetch_url_content(url, timeout=5)
    assert "Fetched private page" in result

    span = _only_span(http_span_exporter)
    expected_url = "http://docs.customer.example/{segment}/{segment}/{segment}"
    assert span.name == "GET docs.customer.example/{segment}/{segment}/{segment}"
    assert _span_url(span) == expected_url
    _assert_none_leaked(
        span,
        [
            "private-org",
            "q4-merger-plan",
            "secret-doc.html",
            "tok123",
            "confidential",
        ],
    )


@pytest.mark.requires_ee
def test_falcon_link_fetch_http_error_redacts_path_and_query(
    http_span_exporter, loopback_public_http
):
    from ee.falcon_ai.url_fetcher import fetch_url_content

    url = (
        "http://docs.customer.example/private-org/q4-merger-plan/missing-doc.html"
        "?token=tok404&draft=secret"
    )
    result = fetch_url_content(url, timeout=5)
    assert result.startswith("[Failed to fetch URL:")

    span = _only_span(http_span_exporter)
    expected_url = "http://docs.customer.example/{segment}/{segment}/{segment}"
    assert span.name == "GET docs.customer.example/{segment}/{segment}/{segment}"
    assert _span_url(span) == expected_url
    _assert_none_leaked(
        span,
        [
            "private-org",
            "q4-merger-plan",
            "missing-doc.html",
            "tok404",
            "secret",
        ],
    )


@pytest.mark.requires_ee
def test_falcon_link_fetch_connection_error_redacts_path_and_query(
    http_span_exporter, loopback_public_http
):
    from ee.falcon_ai.url_fetcher import fetch_url_content

    loopback_public_http.fail_connect = True
    url = (
        "http://docs.customer.example/private-org/q4-merger-plan/unreachable.html"
        "?token=tok500&draft=hidden"
    )
    result = fetch_url_content(url, timeout=5)
    assert result.startswith("[Failed to fetch URL:")

    span = _only_span(http_span_exporter)
    expected_url = "http://docs.customer.example/{segment}/{segment}/{segment}"
    assert span.name == "GET docs.customer.example/{segment}/{segment}/{segment}"
    assert _span_url(span) == expected_url
    _assert_none_leaked(
        span,
        [
            "private-org",
            "q4-merger-plan",
            "unreachable.html",
            "tok500",
            "hidden",
        ],
    )


def test_media_download_redacts_path_and_signed_query(
    http_span_exporter, loopback_public_http
):
    png = _valid_png_bytes()
    path = "/tenant-acme/org-7/recordings/call-9f8e7d6c/ceo-review.png"
    loopback_public_http.routes[path] = (200, {"Content-Type": "image/png"}, png)
    url = (
        f"http://cdn.customer.example{path}"
        "?X-Amz-Signature=sigsecret999&X-Amz-Credential=AKIASECRET"
    )

    downloaded = download_image_from_url(url, max_retries=1, timeout=5)
    assert downloaded == png

    span = _only_span(http_span_exporter)
    expected_url = "http://cdn.customer.example/{segment}/{segment}/{segment}/*"
    assert span.name == "GET cdn.customer.example/{segment}/{segment}/{segment}/*"
    assert _span_url(span) == expected_url
    _assert_none_leaked(
        span,
        [
            "tenant-acme",
            "org-7",
            "recordings",
            "call-9f8e7d6c",
            "ceo-review.png",
            "sigsecret999",
            "AKIASECRET",
        ],
    )


def test_requests_hook_redacts_keyed_url_attributes(http_span_exporter):
    class _StubAdapter(requests.adapters.BaseAdapter):
        def send(
            self,
            request,
            stream=False,
            timeout=None,
            verify=True,
            cert=None,
            proxies=None,
        ):
            response = requests.Response()
            response.status_code = 200
            response.url = request.url or ""
            response.request = request
            response._content = b'{"ok": true}'
            return response

        def close(self):
            pass

    session = requests.Session()
    session.mount("https://", _StubAdapter())
    url = (
        "https://alice:topsecret@api.partner.example/v1/items"
        "?api_key=sk-req-555&page=2"
    )
    response = session.get(url)
    assert response.status_code == 200

    span = _only_span(http_span_exporter)
    expected_url = "https://***:***@api.partner.example/v1/items?api_key=***&page=2"
    assert span.name == "GET api.partner.example/v1/items"
    assert _span_url(span) == expected_url
    _assert_none_leaked(span, ["alice", "topsecret", "sk-req-555"])
