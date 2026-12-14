"""Outbound HTTP client spans redact URL credentials and private URL paths."""

import asyncio
import base64
import io
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
import httpcore
import httpx
import pytest
import requests
import urllib3
from asgiref.sync import async_to_sync
from opentelemetry import trace
from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from PIL import Image

from tfc.telemetry import instrumentation
from tfc.utils.redaction import (
    get_http_client_span_url_scope,
    http_client_span_url_scope,
)
from tfc.utils.ssrf_guard import safe_fetch
from tfc.utils.storage import download_image_from_url
from tfc.utils.webhook_delivery import post_webhook
from tracer.utils import monitor as monitor_utils


@pytest.fixture
def http_span_exporter(monkeypatch):
    """Apply HTTP client instrumentors with redaction hooks, exporting to memory."""
    httpx_inst = HTTPXClientInstrumentor()
    urllib3_inst = URLLib3Instrumentor()
    requests_inst = RequestsInstrumentor()
    aiohttp_inst = AioHttpClientInstrumentor()
    was_httpx = httpx_inst.is_instrumented_by_opentelemetry
    was_urllib3 = urllib3_inst.is_instrumented_by_opentelemetry
    was_requests = requests_inst.is_instrumented_by_opentelemetry
    was_aiohttp = aiohttp_inst.is_instrumented_by_opentelemetry
    if was_httpx:
        httpx_inst.uninstrument()
    if was_urllib3:
        urllib3_inst.uninstrument()
    if was_requests:
        requests_inst.uninstrument()
    if was_aiohttp:
        aiohttp_inst.uninstrument()

    real_provider = trace.get_tracer_provider()
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)

    assert instrumentation.instrument_httpx()
    assert instrumentation.instrument_urllib3()
    assert instrumentation.instrument_requests()
    assert instrumentation.instrument_aiohttp()
    try:
        yield exporter
    finally:
        httpx_inst.uninstrument()
        urllib3_inst.uninstrument()
        requests_inst.uninstrument()
        aiohttp_inst.uninstrument()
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
        if was_aiohttp:
            aiohttp_inst.instrument(
                tracer_provider=real_provider,
                url_filter=instrumentation._http_client_url_filter,
                request_hook=instrumentation._aiohttp_request_hook,
            )


@pytest.fixture
def loopback_public_http(monkeypatch):
    """Run safe_fetch against a local HTTP server while keeping real urllib3 spans."""
    state = SimpleNamespace(routes={}, fail_connect=False, port=0)

    class _Handler(BaseHTTPRequestHandler):
        def _serve(self):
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

        def do_GET(self):
            self._serve()

        def do_POST(self):
            content_length = int(self.headers.get("Content-Length") or 0)
            if content_length > 0:
                self.rfile.read(content_length)
            self._serve()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    state.port = server.server_port
    server.daemon_threads = True
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()

    real_getaddrinfo = socket.getaddrinfo
    real_create_connection = socket.create_connection
    stub_hosts = {
        "docs.customer.example",
        "cdn.customer.example",
        "hooks.customer.example",
    }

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
        "https://***@mcp.partner.example/v1/mcp?access_token=***&api_key=***&stream=1"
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
        "https://alice:topsecret@api.partner.example/v1/items?api_key=sk-req-555&page=2"
    )
    response = session.get(url)
    assert response.status_code == 200

    span = _only_span(http_span_exporter)
    expected_url = "https://***:***@api.partner.example/v1/items?api_key=***&page=2"
    assert span.name == "GET api.partner.example/v1/items"
    assert _span_url(span) == expected_url
    _assert_none_leaked(span, ["alice", "topsecret", "sk-req-555"])


def test_post_webhook_redacts_path_and_uses_logical_host(
    http_span_exporter, loopback_public_http
):
    secret_path = "/services/T000/B000/whsecret123"
    loopback_public_http.routes[secret_path] = (
        200,
        {"Content-Type": "application/json"},
        b'{"ok": true}',
    )
    url = (
        f"http://hooks.customer.example{secret_path}"
        "?token=tok-wh-999&channel=alerts&source=monitor"
    )
    sensitive = [
        "services",
        "T000",
        "B000",
        "whsecret123",
        "tok-wh-999",
        "alerts",
        "93.184.216.34",
    ]

    post_webhook(
        url,
        json={"event": "alert.triggered"},
        headers={"Content-Type": "application/json"},
        timeout=5,
    )

    span = _only_span(http_span_exporter)
    assert "hooks.customer.example" in span.name
    assert "hooks.customer.example" in _span_url(span)
    _assert_none_leaked(span, sensitive)

    http_span_exporter.clear()
    loopback_public_http.fail_connect = True
    with pytest.raises(urllib3.exceptions.HTTPError):
        post_webhook(
            url,
            json={"event": "alert.triggered"},
            headers={"Content-Type": "application/json"},
            timeout=5,
        )

    failed_span = _only_span(http_span_exporter)
    assert "hooks.customer.example" in failed_span.name
    assert "hooks.customer.example" in _span_url(failed_span)
    _assert_none_leaked(failed_span, sensitive)


def test_monitor_slack_notification_runs_in_path_redaction_scope(monkeypatch):
    seen_scopes = []

    def fake_post_webhook(url, **kwargs):
        seen_scopes.append(get_http_client_span_url_scope())

    monkeypatch.setattr(monitor_utils, "validate_slack_webhook_url", lambda _url: None)
    monkeypatch.setattr(monitor_utils, "post_webhook", fake_post_webhook)
    monitor = SimpleNamespace(
        id="monitor-1",
        name="Latency Alert",
        slack_webhook_url="https://hooks.slack.com/services/T000/B000/slacksecret999",
        slack_notes="",
    )

    assert get_http_client_span_url_scope() is None
    monitor_utils._send_slack_notification(monitor, "Latency alert", "latency")
    assert len(seen_scopes) == 1
    assert seen_scopes[0] is not None
    assert seen_scopes[0].redact_path is True
    assert get_http_client_span_url_scope() is None

    def failing_post_webhook(url, **kwargs):
        seen_scopes.append(get_http_client_span_url_scope())
        raise RuntimeError("slack unreachable")

    monkeypatch.setattr(monitor_utils, "post_webhook", failing_post_webhook)
    monitor_utils._send_slack_notification(monitor, "Latency alert", "latency")
    assert len(seen_scopes) == 2
    assert seen_scopes[1] is not None
    assert seen_scopes[1].redact_path is True
    assert get_http_client_span_url_scope() is None


def test_aiohttp_keyed_url_masks_credentials_via_hook_and_url_filter(
    http_span_exporter, loopback_public_http, monkeypatch
):
    loopback_public_http.routes["/v1/tools"] = (
        200,
        {"Content-Type": "application/json"},
        b'{"ok": true}',
    )
    port = loopback_public_http.port
    url = (
        f"http://alice:topsecret@127.0.0.1:{port}/v1/tools"
        "?api_key=sk-aio-777&mode=sse#access_token=fragsecret"
    )

    async def send():
        async with aiohttp.ClientSession(trust_env=False) as session:
            async with session.get(url) as response:
                return response.status

    assert asyncio.run(send()) == 200
    span = _only_span(http_span_exporter)
    assert span.name == f"GET 127.0.0.1:{port}/v1/tools"
    assert "api_key=***" in _span_url(span)
    assert "mode=sse" in _span_url(span)
    _assert_none_leaked(span, ["alice", "topsecret", "sk-aio-777", "fragsecret"])

    # Also prove url_filter in instrument_aiohttp sanitizes the URL even when
    # _aiohttp_request_hook is a no-op (so reverting url_filter fails this test).
    http_span_exporter.clear()
    with monkeypatch.context() as mp:
        AioHttpClientInstrumentor().uninstrument()
        mp.setattr(instrumentation, "_aiohttp_request_hook", lambda *_: None)
        assert instrumentation.instrument_aiohttp()
        assert asyncio.run(send()) == 200
    filter_only_span = _only_span(http_span_exporter)
    assert "api_key=***" in _span_url(filter_only_span)
    assert "mode=sse" in _span_url(filter_only_span)
    _assert_none_leaked(
        filter_only_span, ["alice", "topsecret", "sk-aio-777", "fragsecret"]
    )


@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
def test_falcon_load_file_contents_redacts_image_storage_path_and_query(
    http_span_exporter, monkeypatch, organization, workspace, user
):
    # Attachments are read with the storage client by object key (#6245). The
    # read below goes through the real Minio client and its urllib3 pool; only
    # the socket is a local fixture, so the HTTP client span is the real one.
    from ee.falcon_ai import consumers as falcon_consumers
    from ee.falcon_ai.consumers import FalconAIConsumer
    from ee.falcon_ai.models import FalconFile
    from tfc.utils import storage_client

    png = _valid_png_bytes()
    requested_paths = []

    class _StorageHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested_paths.append(urlsplit(self.path).path)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _StorageHandler)
    server.daemon_threads = True
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    real_create_connection = socket.create_connection

    def connect_to_fixture(connection):
        assert connection.host == "minio.partner.example"
        return real_create_connection(server.server_address, connection.timeout)

    for proxy_var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(proxy_var, raising=False)
    monkeypatch.setattr(
        urllib3.connection.HTTPConnection, "_new_conn", connect_to_fixture
    )
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setenv("S3_ENDPOINT", "http://minio.partner.example:9000")
    monkeypatch.setenv("S3_SECURE", "false")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    monkeypatch.setenv("S3_ACCESS_KEY", "AKIALOADSECRET")
    monkeypatch.setenv("S3_SECRET_KEY", "load-fixture")
    monkeypatch.setattr("tfc.settings.settings.UPLOAD_BUCKET_NAME", "falcon-uploads")
    # Built from the settings above on first use; the original comes back after.
    monkeypatch.setattr(falcon_consumers, "_attachment_storage_client", None)

    storage_url = (
        "https://minio.partner.example:9000/falcon-uploads/org-42/private-diagram.png"
        "?X-Amz-Signature=sig-load-999&X-Amz-Credential=AKIALOADSECRET"
    )
    falcon_file = FalconFile.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        name="private-diagram.png",
        size=len(png),
        content_type="image/png",
        storage_key="org-42/private-diagram.png",
        storage_url=storage_url,
    )
    consumer = FalconAIConsumer()
    consumer.user = user
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = workspace

    try:
        loaded = async_to_sync(consumer._load_file_contents)([falcon_file.id])
    finally:
        server.shutdown()
        server.server_close()
        serving.join(timeout=2)

    assert requested_paths == ["/falcon-uploads/org-42/private-diagram.png"]
    assert len(loaded["images"]) == 1
    assert loaded["images"][0]["source"]["media_type"] == "image/png"
    assert base64.b64decode(loaded["images"][0]["source"]["data"]) == png
    assert "[Attached image: private-diagram.png]" in loaded["text"]
    assert "sig-load-999" not in loaded["text"]
    assert "AKIALOADSECRET" not in loaded["text"]

    span = _only_span(http_span_exporter)
    expected_url = "http://minio.partner.example:9000/{segment}/{segment}/{segment}"
    assert span.name == "GET minio.partner.example:9000/{segment}/{segment}/{segment}"
    assert _span_url(span) == expected_url
    _assert_none_leaked(
        span,
        [
            "falcon-uploads",
            "org-42",
            "private-diagram.png",
            "sig-load-999",
            "AKIALOADSECRET",
        ],
    )
