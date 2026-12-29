"""Regression tests: Falcon AI link previews redact labels, logs, and span paths."""

import asyncio
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import structlog
import urllib3
from opentelemetry import trace
from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from structlog.testing import capture_logs

from ee.falcon_ai import url_fetcher
from ee.falcon_ai.url_fetcher import fetch_url_content
from tfc.telemetry import instrumentation

ALLOWED_HOSTS = frozenset(
    {
        "public.example",
        "cdn.example",
        "files.example",
        "raw.githubusercontent.com",
        "nbviewer.org",
    }
)

SIG_ONE = "deadbeef0123456789abcdef11111111"
SIG_TWO = "cafebabe0123456789abcdef22222222"
CRED_ONE = "AKIAEXAMPLESYNTH0001"
CRED_TWO = "AKIAEXAMPLESYNTH0002"
CAP_ONE = "ShareCapSecret0123"
CAP_TWO = "a8f3d91c7b2e405192f6c8a1d3e5b709"
SHARE_TOK = "q7Vb2kXo9TzR4mWn8sLc1yHd"


def _span_dump(spans) -> str:
    return repr(
        [
            (
                span.name,
                dict(span.attributes or {}),
                [(ev.name, dict(ev.attributes or {})) for ev in span.events],
            )
            for span in spans
        ]
    )


@pytest.fixture
def traced_url_server(monkeypatch):
    """Real local HTTP server + URLLib3Instrumentor span exporter for safe_fetch."""
    received: list[tuple[str, str]] = []
    routes: dict[tuple[str, str], tuple[int, dict[str, str], bytes]] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            host = self.headers.get("Host", "")
            received.append((host, self.path))
            status_code, headers, body = routes.get(
                (host, self.path),
                (404, {"Content-Type": "text/plain"}, b"not found"),
            )
            self.send_response(status_code)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def connect_to_fixture(connection):
        assert connection.host == "93.184.216.34"
        return real_create_connection(server.server_address, connection.timeout)

    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: (
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 0))]
            if host in ALLOWED_HOSTS
            else real_getaddrinfo(host, port, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(
        urllib3.connection.HTTPConnection, "_new_conn", connect_to_fixture
    )
    monkeypatch.setattr(
        url_fetcher, "logger", structlog.get_logger(url_fetcher.__name__)
    )

    instrumentor = URLLib3Instrumentor()
    was_instrumented = instrumentor.is_instrumented_by_opentelemetry
    if was_instrumented:
        instrumentor.uninstrument()
    real_provider = trace.get_tracer_provider()
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentor.instrument(tracer_provider=provider, excluded_urls="")
    try:
        yield SimpleNamespace(routes=routes, received=received, exporter=exporter)
    finally:
        instrumentor.uninstrument()
        if was_instrumented:
            instrumentor.instrument(
                tracer_provider=real_provider,
                url_filter=instrumentation._http_client_url_filter,
                request_hook=instrumentation._urllib3_request_hook,
            )
        server.shutdown()
        server.server_close()
        serving.join(timeout=2)


@pytest.mark.parametrize(
    ("host", "path", "content_type", "body", "expected_prefix"),
    [
        (
            "cdn.example",
            "/exports/report.txt",
            "text/plain",
            b"Signed text body",
            "[URL: http://cdn.example/exports/report.txt]\n",
        ),
        (
            "cdn.example",
            "/exports/data.json",
            "application/json",
            b'{"ok": true}',
            "[URL: http://cdn.example/exports/data.json]\n```json\n",
        ),
        (
            "cdn.example",
            "/exports/page.html",
            "text/html; charset=utf-8",
            b"<html><p>Signed html</p></html>",
            "[URL: http://cdn.example/exports/page.html]\n",
        ),
        (
            "cdn.example",
            "/exports/demo.ipynb",
            "application/octet-stream",
            json.dumps(
                {"cells": [{"cell_type": "markdown", "source": ["Notebook note"]}]}
            ).encode(),
            "[Notebook: http://cdn.example/exports/demo.ipynb]\n",
        ),
        (
            "raw.githubusercontent.com",
            "/org/repo/main/script.py",
            "application/octet-stream",
            b"print(1)",
            "[GitHub: http://raw.githubusercontent.com/org/repo/main/script.py]\n",
        ),
    ],
    ids=["text", "json", "html", "notebook", "github"],
)
def test_signed_url_success_redacts_label_and_span(
    traced_url_server, host, path, content_type, body, expected_prefix
):
    query = (
        f"X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential={CRED_ONE}"
        f"&X-Amz-Signature={SIG_ONE}"
    )
    full_path = f"{path}?{query}"
    traced_url_server.routes[(host, full_path)] = (
        200,
        {"Content-Type": content_type},
        body,
    )
    url = f"http://{host}{full_path}"

    result = fetch_url_content(url)

    assert traced_url_server.received == [(host, full_path)]
    assert result.startswith(expected_prefix)
    for secret in (CRED_ONE, SIG_ONE, "X-Amz-Signature"):
        assert secret not in result

    spans = traced_url_server.exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == f"GET {host}{path}"
    assert spans[0].attributes["http.url"] == f"http://{host}{path}"
    dumped = _span_dump(spans)
    for secret in (CRED_ONE, SIG_ONE, "X-Amz-Signature"):
        assert secret not in dumped


def test_signed_url_failure_redacts_label_log_and_span(traced_url_server):
    path = "/exports/missing.txt"
    full_path = f"{path}?X-Amz-Credential={CRED_ONE}&X-Amz-Signature={SIG_ONE}"
    url = f"http://cdn.example{full_path}"

    with capture_logs() as events:
        result = fetch_url_content(url)

    assert result == (
        "[This link could not be fetched: http://cdn.example/exports/missing.txt]"
    )
    assert len(events) == 1
    assert events[0]["event"] == "url_fetch_failed"
    assert events[0]["url"] == "http://cdn.example/exports/missing.txt"
    for secret in (CRED_ONE, SIG_ONE, "X-Amz-Signature"):
        assert secret not in result
        assert secret not in str(events)

    spans = traced_url_server.exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "GET cdn.example/exports/missing.txt"
    assert spans[0].attributes["http.url"] == "http://cdn.example/exports/missing.txt"
    dumped = _span_dump(spans)
    for secret in (CRED_ONE, SIG_ONE, "X-Amz-Signature"):
        assert secret not in dumped


@pytest.mark.parametrize("final_status", [200, 403], ids=["success", "failure"])
def test_signed_url_redirect_redacts_label_log_and_all_hop_spans(
    traced_url_server, final_status
):
    hop1_path = f"/go?X-Amz-Credential={CRED_ONE}&X-Amz-Signature={SIG_ONE}"
    hop2_path = (
        f"/exports/final.txt?X-Amz-Credential={CRED_TWO}&X-Amz-Signature={SIG_TWO}"
    )
    hop2_url = f"http://cdn.example{hop2_path}"
    traced_url_server.routes[("public.example", hop1_path)] = (
        302,
        {"Location": hop2_url},
        b"",
    )
    traced_url_server.routes[("cdn.example", hop2_path)] = (
        final_status,
        {"Content-Type": "text/plain"},
        b"Final body" if final_status == 200 else b"Forbidden",
    )

    with capture_logs() as events:
        result = fetch_url_content(f"http://public.example{hop1_path}")

    assert traced_url_server.received == [
        ("public.example", hop1_path),
        ("cdn.example", hop2_path),
    ]
    if final_status == 200:
        assert result == "[URL: http://public.example/go]\nFinal body"
    else:
        assert result == "[This link could not be fetched: http://public.example/go]"
        assert events[0]["url"] == "http://public.example/go"

    spans = traced_url_server.exporter.get_finished_spans()
    assert len(spans) == 2
    assert spans[0].name == "GET public.example/go"
    assert spans[0].attributes["http.url"] == "http://public.example/go"
    assert spans[1].name == "GET cdn.example/exports/final.txt"
    assert spans[1].attributes["http.url"] == "http://cdn.example/exports/final.txt"

    dumped = _span_dump(spans)
    for secret in (CRED_ONE, SIG_ONE, CRED_TWO, SIG_TWO, "X-Amz-Signature"):
        assert secret not in result
        assert secret not in str(events)
        assert secret not in dumped


@pytest.mark.parametrize(
    ("raw_path", "redacted_path", "token"),
    [
        (f"/share/{CAP_ONE}/report.txt", "/share/[token]/report.txt", CAP_ONE),
        (
            f"/tracer/shared/{SHARE_TOK}/sidebar/",
            "/tracer/shared/[token]/sidebar/",
            SHARE_TOK,
        ),
        (f"/{CAP_TWO}/report.txt", "/[token]/report.txt", CAP_TWO),
    ],
    ids=["share-prefix", "tracer-shared", "bare-hex32"],
)
def test_credentialed_path_success_redacts_label_and_span(
    traced_url_server, raw_path, redacted_path, token
):
    traced_url_server.routes[("files.example", raw_path)] = (
        200,
        {"Content-Type": "text/plain"},
        b"Capability doc",
    )

    result = fetch_url_content(f"http://files.example{raw_path}")

    assert traced_url_server.received == [("files.example", raw_path)]
    assert result == f"[URL: http://files.example{redacted_path}]\nCapability doc"
    assert token not in result

    spans = traced_url_server.exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == f"GET files.example{redacted_path}"
    assert spans[0].attributes["http.url"] == f"http://files.example{redacted_path}"
    assert token not in _span_dump(spans)


def test_credentialed_path_failure_redacts_label_log_and_span(traced_url_server):
    raw_path = f"/share/{CAP_ONE}/missing.txt"
    url = f"http://files.example{raw_path}"

    with capture_logs() as events:
        result = fetch_url_content(url)

    assert result == (
        "[This link could not be fetched: "
        "http://files.example/share/[token]/missing.txt]"
    )
    assert len(events) == 1
    assert events[0]["event"] == "url_fetch_failed"
    assert events[0]["url"] == "http://files.example/share/[token]/missing.txt"
    assert CAP_ONE not in result
    assert CAP_ONE not in str(events)

    spans = traced_url_server.exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "GET files.example/share/[token]/missing.txt"
    assert spans[0].attributes["http.url"] == (
        "http://files.example/share/[token]/missing.txt"
    )
    assert CAP_ONE not in _span_dump(spans)


def test_userinfo_and_ssrf_failure_labels_never_leak_credentials(traced_url_server):
    userinfo_url = f"http://alice:TopSecretPass@files.example/share/{CAP_ONE}/doc.txt"
    blocked_signed = (
        f"http://127.0.0.1/share/{CAP_ONE}/doc.txt?X-Amz-Signature={SIG_ONE}"
    )

    with capture_logs() as events:
        res_userinfo = fetch_url_content(userinfo_url)
        res_blocked = fetch_url_content(blocked_signed)

    assert res_userinfo == (
        "[This link could not be fetched: http://files.example/share/[token]/doc.txt]"
    )
    assert res_blocked == (
        "[This link could not be fetched: http://127.0.0.1/share/[token]/doc.txt]"
    )
    for secret in ("alice", "TopSecretPass", CAP_ONE, SIG_ONE):
        assert secret not in res_userinfo
        assert secret not in res_blocked
        assert secret not in str(events)
    assert traced_url_server.received == []
    assert list(traced_url_server.exporter.get_finished_spans()) == []


@pytest.mark.parametrize("final_status", [200, 404], ids=["success", "failure"])
def test_credentialed_path_redirect_redacts_label_log_and_all_hop_spans(
    traced_url_server, final_status
):
    hop1_path = f"/share/{CAP_ONE}/start"
    hop2_path = f"/{CAP_TWO}/final.txt?X-Amz-Signature={SIG_TWO}"
    hop2_url = f"http://cdn.example{hop2_path}"
    traced_url_server.routes[("public.example", hop1_path)] = (
        302,
        {"Location": hop2_url},
        b"",
    )
    traced_url_server.routes[("cdn.example", hop2_path)] = (
        final_status,
        {"Content-Type": "text/plain"},
        b"Secret hop body" if final_status == 200 else b"Missing",
    )

    with capture_logs() as events:
        result = fetch_url_content(f"http://public.example{hop1_path}")

    assert traced_url_server.received == [
        ("public.example", hop1_path),
        ("cdn.example", hop2_path),
    ]
    if final_status == 200:
        assert result == (
            "[URL: http://public.example/share/[token]/start]\nSecret hop body"
        )
    else:
        assert result == (
            "[This link could not be fetched: "
            "http://public.example/share/[token]/start]"
        )
        assert events[0]["url"] == "http://public.example/share/[token]/start"

    spans = traced_url_server.exporter.get_finished_spans()
    assert len(spans) == 2
    assert spans[0].name == "GET public.example/share/[token]/start"
    assert spans[0].attributes["http.url"] == (
        "http://public.example/share/[token]/start"
    )
    assert spans[1].name == "GET cdn.example/[token]/final.txt"
    assert spans[1].attributes["http.url"] == "http://cdn.example/[token]/final.txt"

    dumped = _span_dump(spans)
    for secret in (CAP_ONE, CAP_TWO, SIG_TWO, "X-Amz-Signature"):
        assert secret not in result
        assert secret not in str(events)
        assert secret not in dumped


def test_time_limit_lines_redact_signed_and_credentialed_links(monkeypatch):
    release = threading.Event()

    def slow_fetch(message):
        release.wait(timeout=10)
        return "late"

    monkeypatch.setattr(url_fetcher, "fetch_urls_from_message", slow_fetch)
    signed = f"https://cdn.example/exports/report.txt?X-Amz-Signature={SIG_ONE}"
    shared = f"https://files.example/share/{CAP_ONE}/doc.txt"
    try:
        context = asyncio.run(
            url_fetcher.fetch_urls_for_chat(
                f"Compare {signed} with {shared}", time_limit=0.05
            )
        )
    finally:
        release.set()

    assert context == (
        "[This link could not be fetched: https://cdn.example/exports/report.txt]"
        "\n\n"
        "[This link could not be fetched: "
        "https://files.example/share/[token]/doc.txt]"
    )
    for secret in (SIG_ONE, CAP_ONE, "X-Amz-Signature"):
        assert secret not in context
