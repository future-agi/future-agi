from time import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.http import HttpResponse

from simulate.services import hosted_harness_ingress as ingress
from simulate.services.sandbox_relay import (
    RESPONSE_HEADERS_TO_SKIP,
    apply_relayed_response_headers,
)


def test_request_headers_pass_the_callers_credentials_and_drop_the_cookie() -> None:
    request = SimpleNamespace(
        headers={
            "Cookie": "sessionid=abc123",
            "Authorization": "Bearer inbound-token",
            "Proxy-Authorization": "Basic dXNlcjpwYXNz",
            "X-Api-Key": "inbound-api-key",
            "x-api-secret": "inbound-api-secret",
            "X-Hub-Signature-256": "sha256=deadbeef",
            "Stripe-Signature": "t=123,v1=abc",
            "Content-Type": "application/json",
            "Host": "platform.example.com",
        }
    )

    forwarded = ingress._request_headers(
        request,
        {"X-Sandbox-Token": "provider-preview-token"},
    )
    lowered = {k.lower(): v for k, v in forwarded.items()}

    for stripped in ("cookie", "proxy-authorization", "host"):
        assert stripped not in lowered

    assert lowered["authorization"] == "Bearer inbound-token"
    assert lowered["x-api-key"] == "inbound-api-key"
    assert lowered["x-api-secret"] == "inbound-api-secret"
    assert lowered["x-hub-signature-256"] == "sha256=deadbeef"
    assert lowered["stripe-signature"] == "t=123,v1=abc"
    assert lowered["content-type"] == "application/json"
    assert lowered["x-sandbox-token"] == "provider-preview-token"
    assert lowered["accept-encoding"] == "identity"


def test_apply_relayed_response_headers_sets_safe_defaults_for_html_and_svg() -> None:
    for content_type in ("text/html; charset=utf-8", "image/svg+xml"):
        response = HttpResponse(b"<svg/>", status=200)
        apply_relayed_response_headers(
            response,
            {
                "Content-Type": content_type,
                "Content-Security-Policy": "default-src *",
                "X-Content-Type-Options": "invalid",
                "Content-Disposition": "inline",
                "Set-Cookie": "upstream=1",
                "X-Custom-Header": "kept",
            },
        )

        assert response["Content-Type"] == content_type
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["Content-Security-Policy"] == "sandbox; default-src 'none'"
        assert response["Content-Disposition"] == "attachment"
        assert response["X-Custom-Header"] == "kept"
        assert "Set-Cookie" not in response


def test_apply_relayed_response_headers_omits_attachment_for_json() -> None:
    for content_type in ("application/json", "application/problem+json; charset=utf-8"):
        response = HttpResponse(b'{"ok": true}', status=200)
        apply_relayed_response_headers(
            response,
            {
                "Content-Type": content_type,
                "Content-Security-Policy": "default-src *",
            },
        )

        assert response["Content-Type"] == content_type
        assert response["X-Content-Type-Options"] == "nosniff"
        assert response["Content-Security-Policy"] == "sandbox; default-src 'none'"
        assert "Content-Disposition" not in response


def test_proxy_ingress_request_passes_agent_secrets_and_sanitizes_html_response() -> (
    None
):
    captured: dict[str, object] = {}

    class _FakeUpstream:
        status_code = 200
        headers = {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy": "default-src *",
            "Content-Disposition": "inline",
            "Set-Cookie": "sid=upstream",
            "X-Upstream-Trace": "trace-1",
        }
        content = b"<html><body>hello</body></html>"

        def close(self) -> None:
            return None

    def _fake_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = kwargs.get("headers") or {}
        return _FakeUpstream()

    request = SimpleNamespace(
        method="POST",
        headers={
            "Cookie": "sessionid=secret",
            "Authorization": "Bearer secret",
            "X-Api-Key": "secret-key",
            "X-Webhook-Signature": "sig-1",
            "Content-Type": "application/json",
        },
        META={"QUERY_STRING": ""},
        read=lambda _n: b'{"event":"ping"}',
    )
    attempt = SimpleNamespace(id=uuid4(), provider_ref="sbx-123")
    grant = SimpleNamespace(port=8080, expires_at=time() + 300)
    preview = SimpleNamespace(
        url="https://preview.sandbox.example",
        headers={"X-Sandbox-Auth": "preview-only"},
    )

    with (
        patch.object(ingress, "_grant_from_token", return_value=grant),
        patch.object(ingress, "_active_attempt", return_value=attempt),
        patch.object(ingress, "sandbox_preview", return_value=preview),
        patch.object(ingress.requests, "request", side_effect=_fake_request),
    ):
        response = ingress.proxy_ingress_request(request, "tok", "webhook")

    forwarded = {k.lower(): v for k, v in captured["headers"].items()}  # type: ignore[union-attr]
    assert "cookie" not in forwarded
    assert forwarded["authorization"] == "Bearer secret"
    assert forwarded["x-api-key"] == "secret-key"
    assert forwarded["x-webhook-signature"] == "sig-1"
    assert forwarded["x-sandbox-auth"] == "preview-only"

    assert response.status_code == 200
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Content-Security-Policy"] == "sandbox; default-src 'none'"
    assert response["Content-Disposition"] == "attachment"
    assert response["X-Upstream-Trace"] == "trace-1"
    assert "Set-Cookie" not in response
    for header in (
        "content-security-policy",
        "x-content-type-options",
        "content-disposition",
    ):
        assert header in RESPONSE_HEADERS_TO_SKIP
