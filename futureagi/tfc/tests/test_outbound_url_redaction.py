"""Unit and span tests for outbound URL and path redaction."""

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import pytest
import urllib3
from opentelemetry import trace
from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

from tfc.telemetry import instrumentation
from tfc.utils.path_redaction import (
    redact_path_shape,
    redact_url_for_label,
    redact_urls_in_text,
)
from tfc.utils.ssrf_guard import _redact_client_span, safe_fetch

SYNTHETIC_HEX32 = "a8f3d91c7b2e405192f6c8a1d3e5b709"
SYNTHETIC_LOWER32 = "kxmzqwpvbnrtjfghlsdcyueaomnbvcxz"
SYNTHETIC_UUID = "550e8400-e29b-41d4-a716-446655440000"
SYNTHETIC_SIG = "deadbeef0123456789abcdef01234567"
SYNTHETIC_CRED = "AKIAEXAMPLESYNTHETIC"
SYNTHETIC_CAP = "CapSecretTok9988"


@pytest.mark.parametrize(
    "url",
    [
        "https://public.example/page",
        "https://public.example/plain",
        "https://public.example/redirect/4",
        "http://public.example:54321/fast",
        "http://127.0.0.1/page",
        "http://[::ffff:169.254.169.254]/page",
        "ftp://public.example/page",
        "file:///page",
        "https://raw.githubusercontent.com/org/repo/main/README.md",
        "https://example.com/docs/getting-started/urllib.parse.html",
        "https://example.com/services/pricing",
    ],
)
def test_redact_url_for_label_keeps_ordinary_urls_unchanged(url):
    assert redact_url_for_label(url) == url


@pytest.mark.parametrize(
    ("raw_url", "expected", "hidden"),
    [
        (
            "https://cdn.example/exports/report.pdf"
            f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential={SYNTHETIC_CRED}"
            f"&X-Amz-Signature={SYNTHETIC_SIG}",
            "https://cdn.example/exports/report.pdf",
            (SYNTHETIC_CRED, SYNTHETIC_SIG, "X-Amz-Signature"),
        ),
        (
            "https://storage.googleapis.com/bucket/doc.txt"
            f"?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Signature={SYNTHETIC_SIG}",
            "https://storage.googleapis.com/bucket/doc.txt",
            (SYNTHETIC_SIG, "X-Goog-Signature"),
        ),
        (
            "https://acct.blob.core.windows.net/container/file.json"
            f"?sv=2024-01-01&sig={SYNTHETIC_SIG}%3D%3D",
            "https://acct.blob.core.windows.net/container/file.json",
            (SYNTHETIC_SIG, "sv=2024"),
        ),
        (
            "https://alice:s3cr3tpass@files.example/docs/readme.txt",
            "https://files.example/docs/readme.txt",
            ("alice", "s3cr3tpass"),
        ),
        (
            "https://alice:p@ssword@files.example/docs/readme.txt",
            "https://files.example/docs/readme.txt",
            ("alice", "ssword"),
        ),
        (
            "https://ghp_synthetic123456@raw.githubusercontent.com/org/repo/main/f.py",
            "https://raw.githubusercontent.com/org/repo/main/f.py",
            ("ghp_synthetic123456",),
        ),
        (
            f"https://files.example/docs/readme.txt#access_token={SYNTHETIC_CAP}",
            "https://files.example/docs/readme.txt",
            (SYNTHETIC_CAP, "access_token"),
        ),
        (
            f"https://files.example?token={SYNTHETIC_CAP}",
            "https://files.example",
            (SYNTHETIC_CAP, "token="),
        ),
    ],
)
def test_redact_url_for_label_strips_signed_queries_userinfo_and_fragments(
    raw_url, expected, hidden
):
    redacted = redact_url_for_label(raw_url)
    assert redacted == expected
    assert redact_url_for_label(redacted) == expected
    for secret in hidden:
        assert secret not in redacted


@pytest.mark.parametrize(
    ("raw_url", "expected", "hidden"),
    [
        (
            "https://files.example/share/shortcap/report.pdf",
            "https://files.example/share/[token]/report.pdf",
            ("shortcap",),
        ),
        (
            "https://files.example/s/k9x2m4/report.pdf",
            "https://files.example/s/[token]/report.pdf",
            ("k9x2m4",),
        ),
        (
            f"https://files.example/tracer/shared/{SYNTHETIC_CAP}/sidebar/?trace_id=1",
            "https://files.example/tracer/shared/[token]/sidebar/",
            (SYNTHETIC_CAP, "trace_id"),
        ),
        (
            "https://files.example/simulate/api/harness/ingress/"
            f"{SYNTHETIC_CAP}/v1/chat",
            "https://files.example/simulate/api/harness/ingress/[token]/v1/chat",
            (SYNTHETIC_CAP,),
        ),
        (
            "https://files.example/accounts/password-reset-confirm/MTIz/"
            "gAAAAABnSyntheticReset==/",
            "https://files.example/accounts/password-reset-confirm/MTIz/[token]/",
            ("gAAAAABnSyntheticReset",),
        ),
        (
            f"https://files.example/{SYNTHETIC_HEX32}/report.pdf",
            "https://files.example/[token]/report.pdf",
            (SYNTHETIC_HEX32,),
        ),
        (
            f"https://files.example/{SYNTHETIC_LOWER32}/report.pdf",
            "https://files.example/[token]/report.pdf",
            (SYNTHETIC_LOWER32,),
        ),
        (
            f"https://files.example/{SYNTHETIC_UUID}/report.pdf",
            "https://files.example/[token]/report.pdf",
            (SYNTHETIC_UUID,),
        ),
        (
            "https://hooks.slack.com/services/T01234567/B01234567/"
            "x9K2mP7qR4sT8vW1yZ3aB5cD",
            "https://hooks.slack.com/services/[token]/[token]/[token]",
            ("T01234567", "B01234567", "x9K2mP7q"),
        ),
        (
            "https://api.telegram.org/bot123456:ABC-DEF1234ghIkl/getMe",
            "https://api.telegram.org/[token]/getMe",
            ("123456", "ABC-DEF1234ghIkl"),
        ),
        (
            "https://hooks.example/webhooks/123456789/my-cap-secret",
            "https://hooks.example/webhooks/[token]/[token]",
            ("123456789", "my-cap-secret"),
        ),
        (
            "https://files.example/scl/fi/abcdef123456/doc.pdf?rlkey=secret123",
            "https://files.example/scl/fi/[token]/doc.pdf",
            ("abcdef123456", "secret123"),
        ),
        (
            f"https://files.example/files/doc.pdf;token={SYNTHETIC_CAP}",
            "https://files.example/files/[token]",
            (SYNTHETIC_CAP,),
        ),
        (
            f"https://files.example/%73hare/{SYNTHETIC_CAP}/"
            f"file.pdf%3Fsig%3D{SYNTHETIC_SIG}",
            "https://files.example/%73hare/[token]/[token]",
            (SYNTHETIC_CAP, SYNTHETIC_SIG),
        ),
        (
            f"https://files.example/share%2F{SYNTHETIC_CAP}%2Fdoc.pdf",
            "https://files.example/[token]",
            (SYNTHETIC_CAP,),
        ),
        (
            f"https://files.example/secret/token/{SYNTHETIC_CAP}/file.txt",
            "https://files.example/secret/[token]/[token]/file.txt",
            (SYNTHETIC_CAP,),
        ),
        (
            f"https://files.example\\share\\{SYNTHETIC_CAP}?sig={SYNTHETIC_SIG}",
            "https://files.example/share/[token]",
            (SYNTHETIC_CAP, SYNTHETIC_SIG),
        ),
        (
            "https://alice:s3cr3tpass/page",
            "https://[token]",
            ("alice", "s3cr3tpass"),
        ),
    ],
)
def test_redact_url_for_label_masks_credentialed_paths(raw_url, expected, hidden):
    redacted = redact_url_for_label(raw_url)
    assert redacted == expected
    assert redact_url_for_label(redacted) == expected
    for secret in hidden:
        assert secret not in redacted


def test_redact_url_for_label_handles_malformed_ipv6_fail_closed():
    raw_cases = [
        f"https://alice:s3cr3t@[::1/share/{SYNTHETIC_CAP}?sig={SYNTHETIC_SIG}",
        "https://[alice:s3cr3t]/mcp",
        "https://[alice:s3cr3t]@mcp.example.com/mcp",
    ]
    for raw in raw_cases:
        redacted = redact_url_for_label(raw)
        assert redacted.startswith("https://")
        assert redact_url_for_label(redacted) == redacted
        for secret in ("alice", "s3cr3t", SYNTHETIC_CAP, SYNTHETIC_SIG):
            assert secret not in redacted


def test_redact_urls_in_text_masks_embedded_urls_and_urllib3_paths():
    raw_url = (
        f"https://u:p@cdn.example/share/{SYNTHETIC_CAP}/doc.pdf?sig={SYNTHETIC_SIG}"
    )
    raw_path = f"/share/{SYNTHETIC_CAP}/doc.pdf?X-Amz-Signature={SYNTHETIC_SIG}"
    msg = f"Max retries exceeded with url: {raw_path} (redirect target {raw_url})"

    redacted = redact_urls_in_text(msg)

    assert "with url: /share/[token]/doc.pdf " in redacted
    assert "https://cdn.example/share/[token]/doc.pdf" in redacted
    for secret in (SYNTHETIC_CAP, SYNTHETIC_SIG, "u:p"):
        assert secret not in redacted
    assert redact_urls_in_text("HTTP 404") == "HTTP 404"
    assert redact_urls_in_text("Too many redirects.") == "Too many redirects."


def test_redact_urls_in_text_keeps_leading_run_characters_before_a_url():
    raw_url = (
        f"https://u:p@cdn.example/share/{SYNTHETIC_CAP}/doc.pdf?sig={SYNTHETIC_SIG}"
    )

    redacted = redact_urls_in_text(f"code 9-{raw_url} end")

    assert redacted == "code 9-https://cdn.example/share/[token]/doc.pdf end"


# A long run of scheme characters (a hex digest, base64url, a long path
# segment) once made the embedded-URL pattern quadratic: a 64 KB link path in
# a urllib3 error took seconds to redact.
LONG_RUN = "a1b2c3d4e5f6" * (65536 // 12)
REDACT_BUDGET_S = 0.5


@pytest.mark.parametrize(
    "text",
    [
        LONG_RUN,
        "Max retries exceeded with url: /" + "z-" * 32768 + " (Caused by error)",
    ],
    ids=["delimiter-free-run", "long-path-in-urllib3-error"],
)
def test_redact_urls_in_text_is_fast_on_long_scheme_character_runs(text):
    best = float("inf")
    for _ in range(3):
        start = time.perf_counter()
        redacted = redact_urls_in_text(text)
        best = min(best, time.perf_counter() - start)

    assert best < REDACT_BUDGET_S
    assert redacted == text


def test_redact_client_span_masks_url_attributes_and_truncates_after_redaction():
    long_prefix = "/a/nested/prefix/before/the/share"
    raw_path = f"{long_prefix}/{SYNTHETIC_CAP}/report.pdf"
    url = f"https://cdn.example{raw_path}?X-Amz-Signature={SYNTHETIC_SIG}"
    stored: dict[str, object] = {
        "http.url": url,
        "url.full": url,
        "http.target": f"{raw_path}?X-Amz-Signature={SYNTHETIC_SIG}",
        "url.path": raw_path,
        "url.query": f"X-Amz-Signature={SYNTHETIC_SIG}",
    }
    updated_names: list[str] = []

    class _FakeSpan:
        attributes = stored

        def is_recording(self) -> bool:
            return True

        def set_attribute(self, key: str, value: object) -> None:
            stored[key] = value

        def update_name(self, name: str) -> None:
            updated_names.append(name)

    _redact_client_span(_FakeSpan(), "GET", url)

    expected_path = f"{long_prefix}/[token]/report.pdf"
    expected_url = f"https://cdn.example{expected_path}"
    assert stored["http.url"] == expected_url
    assert stored["url.full"] == expected_url
    assert stored["http.target"] == expected_path
    assert stored["url.path"] == expected_path
    assert stored["url.query"] == ""
    assert len(updated_names) == 1
    assert updated_names[0].startswith("GET cdn.example/")
    assert updated_names[0].endswith("...")
    for secret in (SYNTHETIC_CAP, SYNTHETIC_CAP[:3], SYNTHETIC_SIG):
        assert secret not in updated_names[0]
        assert secret not in str(stored)


def test_safe_fetch_urllib3_error_redacts_embedded_url_and_path():
    raw_path = f"/share/{SYNTHETIC_CAP}/report.pdf?X-Amz-Signature={SYNTHETIC_SIG}"
    raw_url = f"https://cdn.example{raw_path}"
    pool = Mock()
    pool.request.side_effect = urllib3.exceptions.HTTPError(
        f"Max retries exceeded with url: {raw_path} (target {raw_url})"
    )

    with (
        patch("tfc.utils.ssrf_guard._resolve_pinned_ip", return_value="93.184.216.34"),
        patch("tfc.utils.ssrf_guard._open_pinned_pool", return_value=pool),
    ):
        with pytest.raises(ValueError) as exc_info:
            safe_fetch(raw_url, method="GET", follow_redirects=False)

    message = str(exc_info.value)
    assert "/share/[token]/report.pdf" in message
    assert "https://cdn.example/share/[token]/report.pdf" in message
    for secret in (SYNTHETIC_CAP, SYNTHETIC_SIG, "X-Amz-Signature"):
        assert secret not in message


def test_safe_fetch_preserves_query_based_urllib3_exclusions_and_parent_span(
    monkeypatch,
):
    received_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            received_paths.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            body = b"ok"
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
            if host == "public.example"
            else real_getaddrinfo(host, port, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(
        urllib3.connection.HTTPConnection, "_new_conn", connect_to_fixture
    )

    instrumentor = URLLib3Instrumentor()
    was_instrumented = instrumentor.is_instrumented_by_opentelemetry
    if was_instrumented:
        instrumentor.uninstrument()
    real_provider = trace.get_tracer_provider()
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentor.instrument(tracer_provider=provider, excluded_urls="trace_skip=1")
    tracer = provider.get_tracer(__name__)
    try:
        with tracer.start_as_current_span(
            "parent-op",
            attributes={"http.url": "https://app.example/parent"},
        ):
            excluded_resp = safe_fetch(
                "http://public.example/health?trace_skip=1",
                method="GET",
                follow_redirects=False,
            )
            traced_resp = safe_fetch(
                f"http://public.example/share/{SYNTHETIC_CAP}/doc.txt"
                f"?X-Amz-Signature={SYNTHETIC_SIG}",
                method="GET",
                follow_redirects=False,
            )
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

    assert excluded_resp.status_code == 200
    assert traced_resp.status_code == 200
    assert received_paths == [
        "/health?trace_skip=1",
        f"/share/{SYNTHETIC_CAP}/doc.txt?X-Amz-Signature={SYNTHETIC_SIG}",
    ]

    spans = exporter.get_finished_spans()
    # One child urllib3 span (the excluded request produced none) + one parent span.
    assert len(spans) == 2
    child_span, parent_span = spans
    assert child_span.name == "GET public.example/share/[token]/doc.txt"
    assert child_span.attributes["http.url"] == (
        "http://public.example/share/[token]/doc.txt"
    )
    assert SYNTHETIC_CAP not in str(child_span.attributes)
    assert SYNTHETIC_SIG not in str(child_span.attributes)

    assert parent_span.name == "parent-op"
    assert parent_span.attributes["http.url"] == "https://app.example/parent"


def test_redact_path_shape_strips_query_and_fragment_only_input():
    assert (
        redact_path_shape(f"/share/{SYNTHETIC_CAP}/file.txt?sig={SYNTHETIC_SIG}#frag")
        == "/share/[token]/file.txt"
    )
    assert redact_path_shape("") == ""
    assert redact_path_shape("/page") == "/page"
