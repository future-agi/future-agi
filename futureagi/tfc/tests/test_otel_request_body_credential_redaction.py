"""Tests for shared credential URL redaction in request-body tracing."""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import pytest
from django.http import JsonResponse
from django.test import RequestFactory

from tfc.telemetry.middleware import (
    OTelContextMiddleware,
    _mask_sensitive,
    is_sensitive_body_path,
)


def _captured_attributes(span: MagicMock) -> dict[str, object]:
    return {call.args[0]: call.args[1] for call in span.set_attribute.call_args_list}


AGENT_ID = "11111111-1111-4111-8111-111111111111"
VERSION_ID = "22222222-2222-4222-8222-222222222222"
SENTINEL_USER = "sentinel_user_9f2a"
SENTINEL_PASS = "sentinel_pass_8c4e"
SENTINEL_TOKEN = "sentinel_pat_7b1d"
SENTINEL_QKEY = "sentinel_qkey_6a3c"


@pytest.mark.parametrize(
    "method,path,payload",
    [
        (
            "post",
            "/simulate/api/agent-definitions/create/",
            {
                "name": "Support Agent",
                "endpoint_url": f"https://{SENTINEL_USER}:{SENTINEL_PASS}@agent.example.com/v1/chat",
                "config": {
                    "webhook_url": f"https://hooks.example.com/notify?api_key={SENTINEL_QKEY}",
                    "sources": [f"https://{SENTINEL_TOKEN}@github.com/org/repo.git"],
                },
            },
        ),
        (
            "post",
            f"/simulate/api/agent-definitions/{AGENT_ID}/edit/",
            {
                "name": "Support Agent Edited",
                "base_url": f"https://{SENTINEL_USER}:{SENTINEL_PASS}@agent.example.com/v2",
                "callback_url": f"https://cb.example.com/done?token={SENTINEL_QKEY}",
            },
        ),
        (
            "post",
            f"/simulate/api/agent-definitions/{AGENT_ID}/versions/create/",
            {
                "version_name": "v2",
                "repo_url": f"git+https://{SENTINEL_TOKEN}@github.com/org/private-agent.git",
                "endpoint_url": f"https://{SENTINEL_USER}:{SENTINEL_PASS}@runtime.example.com/invoke?X-Amz-Signature={SENTINEL_QKEY}",
                "metadata": {
                    "notes": f"connect via postgres://{SENTINEL_USER}:{SENTINEL_PASS}@db.example.com:5432/app",
                },
            },
        ),
        (
            "patch",
            f"/simulate/api/agent-definitions/{AGENT_ID}/versions/{VERSION_ID}/",
            {
                "endpoint_url": f"https://{SENTINEL_USER}:{SENTINEL_PASS}@runtime.example.com/invoke?access_token={SENTINEL_QKEY}",
            },
        ),
    ],
)
def test_agent_definition_and_version_request_bodies_redact_credential_urls(
    settings, method, path, payload
):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    factory = RequestFactory()
    request = getattr(factory, method)(
        path,
        data=json.dumps(payload),
        content_type="application/json",
    )
    request.user = MagicMock(is_authenticated=False)
    span = MagicMock()

    OTelContextMiddleware(lambda req: None)._capture_request(span, request)

    attrs = _captured_attributes(span)
    assert "http.request.body" in attrs
    body_text = str(attrs["http.request.body"])
    for sentinel in (SENTINEL_USER, SENTINEL_PASS, SENTINEL_TOKEN, SENTINEL_QKEY):
        assert sentinel not in body_text
    assert "[REDACTED]" in body_text


def test_mask_sensitive_redacts_credential_urls_in_lists_and_form_data():
    data = {
        "urls": [
            f"https://{SENTINEL_USER}:{SENTINEL_PASS}@a.example.com/x",
            {"nested_url": f"https://b.example.com/y?api_key={SENTINEL_QKEY}"},
            "https://safe.example.com/v1/models?limit=10",
        ],
        "api_token": SENTINEL_TOKEN,
    }
    masked = _mask_sensitive(data)
    serialized = json.dumps(masked)
    for sentinel in (SENTINEL_USER, SENTINEL_PASS, SENTINEL_TOKEN, SENTINEL_QKEY):
        assert sentinel not in serialized
    assert masked["api_token"] == "[REDACTED]"
    assert masked["urls"][0] == "https://[REDACTED]@a.example.com/x"
    assert (
        masked["urls"][1]["nested_url"] == "https://b.example.com/y?api_key=[REDACTED]"
    )
    assert masked["urls"][2] == "https://safe.example.com/v1/models?limit=10"


def test_mask_sensitive_handles_top_level_list_and_plain_strings():
    items = [
        f"https://{SENTINEL_TOKEN}@github.com/org/repo.git",
        {"endpoint": f"https://host.example.com/run?secret={SENTINEL_QKEY}"},
    ]
    masked = _mask_sensitive(items)
    serialized = json.dumps(masked)
    assert SENTINEL_TOKEN not in serialized
    assert SENTINEL_QKEY not in serialized
    assert masked[0] == "https://[REDACTED]@github.com/org/repo.git"
    assert masked[1]["endpoint"] == "https://host.example.com/run?secret=[REDACTED]"


def test_redact_credential_urls_multi_at_fragment_and_compact_json():
    from tfc.utils.redaction import redact_credential_urls

    email_user = f"https://alice@corp.com:{SENTINEL_PASS}@runtime.example.com/invoke"
    redacted_email_user = redact_credential_urls(email_user)
    assert SENTINEL_PASS not in redacted_email_user
    assert redacted_email_user == "https://[REDACTED]@runtime.example.com/invoke"

    at_in_pass = f"https://svc:p@{SENTINEL_PASS}@runtime.example.com/invoke"
    redacted_at_pass = redact_credential_urls(at_in_pass)
    assert SENTINEL_PASS not in redacted_at_pass
    assert redacted_at_pass == "https://[REDACTED]@runtime.example.com/invoke"

    frag_url = (
        f"https://runtime.example.com/cb#access_token={SENTINEL_TOKEN}"
        f"&client_secret={SENTINEL_QKEY}&state=ok"
    )
    redacted_frag = redact_credential_urls(frag_url)
    assert SENTINEL_TOKEN not in redacted_frag
    assert SENTINEL_QKEY not in redacted_frag
    assert (
        redacted_frag
        == "https://runtime.example.com/cb#access_token=[REDACTED]&client_secret=[REDACTED]&state=ok"
    )

    compact_json = '{"a":"https://safe.example.com","b":"alice@corp.com"}'
    assert redact_credential_urls(compact_json) == compact_json


# Delimiter-free runs of scheme characters (hex digests, base64url) once made
# the URL regex quadratic: 64 KB took seconds per captured request.
LONG_RUN = "a1b2c3d4e5f6" * (65536 // 12)
CAPTURE_BUDGET_S = 0.1


def _best_capture_time(request) -> tuple[float, MagicMock]:
    best, span = float("inf"), None
    for _ in range(3):
        span = MagicMock()
        start = time.perf_counter()
        OTelContextMiddleware(lambda req: None)._capture_request(span, request)
        best = min(best, time.perf_counter() - start)
    return best, span


def test_long_delimiter_free_form_field_is_captured_quickly_and_redacted(settings):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    request = RequestFactory().post(
        "/simulate/api/agent-definitions/create/",
        data={
            "endpoint_url": f"https://{SENTINEL_USER}:{SENTINEL_PASS}@agent.example.com/v1",
            "blob": LONG_RUN,
        },
    )
    request.user = MagicMock(is_authenticated=False)

    elapsed, span = _best_capture_time(request)

    assert elapsed < CAPTURE_BUDGET_S
    body_text = str(_captured_attributes(span)["http.request.body"])
    assert SENTINEL_USER not in body_text
    assert SENTINEL_PASS not in body_text
    assert "[REDACTED]" in body_text


def test_long_json_string_is_captured_quickly_and_redacted(settings):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    payload = {
        "endpoint_url": f"https://{SENTINEL_TOKEN}@agent.example.com/v1",
        "blob": LONG_RUN[:16000],
    }
    request = RequestFactory().post(
        "/simulate/api/agent-definitions/create/",
        data=json.dumps(payload),
        content_type="application/json",
    )
    request.user = MagicMock(is_authenticated=False)

    elapsed, span = _best_capture_time(request)

    assert elapsed < CAPTURE_BUDGET_S
    body_text = str(_captured_attributes(span)["http.request.body"])
    assert SENTINEL_TOKEN not in body_text
    assert "[REDACTED]" in body_text


def test_redact_credential_urls_is_linear_on_long_scheme_character_runs():
    from tfc.utils.redaction import redact_credential_urls

    glued = LONG_RUN + f"https://{SENTINEL_USER}:{SENTINEL_PASS}@host.example.com/x"
    for text in (glued, "a://" + LONG_RUN, "a://" * (65536 // 4)):
        start = time.perf_counter()
        redact_credential_urls(text)
        assert time.perf_counter() - start < CAPTURE_BUDGET_S
    assert redact_credential_urls(glued).endswith(
        "https://[REDACTED]@host.example.com/x"
    )


def test_mask_sensitive_redacts_url_cut_inside_its_userinfo():
    from tfc.telemetry.middleware import DEFAULT_MAX_BODY_SIZE

    url = f"https://{SENTINEL_USER}:{SENTINEL_PASS}@host.example.com/x"
    # The cut lands in the middle of the password, before the "@".
    pad = "x" * (DEFAULT_MAX_BODY_SIZE - len(f"https://{SENTINEL_USER}:sent"))
    masked = _mask_sensitive({"notes": pad + " " + url})["notes"]

    assert len(masked) < DEFAULT_MAX_BODY_SIZE + 20
    assert SENTINEL_USER not in masked
    assert "sent" not in masked[len(pad) :]
    assert masked.endswith("https://[REDACTED]")


def test_mask_sensitive_redacts_refresh_fields():
    payload = {
        "refresh": SENTINEL_TOKEN,
        "nested": {"refresh": SENTINEL_PASS, "refresh_id": SENTINEL_QKEY},
        "keep": "ok",
    }
    masked = _mask_sensitive(payload)
    serialized = json.dumps(masked)
    for sentinel in (SENTINEL_TOKEN, SENTINEL_PASS, SENTINEL_QKEY):
        assert sentinel not in serialized
    assert masked["refresh"] == "[REDACTED]"
    assert masked["nested"]["refresh"] == "[REDACTED]"
    assert masked["nested"]["refresh_id"] == "[REDACTED]"
    assert masked["keep"] == "ok"


@pytest.mark.parametrize(
    "path",
    [
        "/accounts/token/",
        "/accounts/token/refresh/",
        "/accounts/password-reset-confirm/uid-123/reset-secret-9a8b/",
        "/accounts/change-password/",
        "/accounts/2fa/verify/totp/",
    ],
)
@pytest.mark.parametrize("script_name", ["", "/api"])
@pytest.mark.parametrize("status", [200, 400, 401])
def test_auth_routes_exclude_request_and_response_bodies(
    settings, path, script_name, status
):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True

    assert is_sensitive_body_path(path, "POST") is True
    request = RequestFactory(SCRIPT_NAME=script_name).post(
        path,
        data=json.dumps(
            {
                "refresh": SENTINEL_TOKEN,
                "new_password": SENTINEL_PASS,
                "repeat_password": SENTINEL_PASS,
            }
        ),
        content_type="application/json",
    )
    request.user = MagicMock(is_authenticated=False)
    response = JsonResponse(
        {"access": SENTINEL_QKEY, "refresh": SENTINEL_TOKEN},
        status=status,
    )
    span = MagicMock()
    middleware = OTelContextMiddleware(lambda req: response)
    middleware._capture_request(span, request)
    middleware._capture_response(span, request, response, 5.0)

    attrs = _captured_attributes(span)
    serialized = str(attrs)
    assert "http.request.body" not in attrs
    assert "http.response.body" not in attrs
    for sentinel in (SENTINEL_TOKEN, SENTINEL_PASS, SENTINEL_QKEY, "reset-secret-9a8b"):
        assert sentinel not in serialized


@pytest.mark.parametrize(
    "path",
    [
        "/usage/webhook/",
        "/usage/v2/stripe-webhook/",
        "/usage/webhooks/stripe/",
    ],
)
@pytest.mark.parametrize("script_name", ["", "/api"])
@pytest.mark.parametrize("status", [200, 400])
def test_billing_webhook_routes_exclude_request_and_response_bodies(
    settings, path, script_name, status
):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True

    assert is_sensitive_body_path(path, "POST") is True
    billing_email = "billing-customer-9f2a@example.test"
    billing_address = "742-evergreen-billing-street"
    invoice_url = "https://invoice.example.test/i/acct_1/inv_sentinel_9f2a"
    request = RequestFactory(SCRIPT_NAME=script_name).post(
        path,
        data=json.dumps(
            {
                "id": "evt_test_123",
                "type": "invoice.paid",
                "data": {
                    "object": {
                        "customer_email": billing_email,
                        "customer_address": {"line1": billing_address},
                        "hosted_invoice_url": invoice_url,
                    }
                },
            }
        ),
        content_type="application/json",
    )
    request.user = MagicMock(is_authenticated=False)
    response = JsonResponse({"detail": billing_address}, status=status)
    span = MagicMock()
    middleware = OTelContextMiddleware(lambda req: response)
    middleware._capture_request(span, request)
    middleware._capture_response(span, request, response, 4.0)

    attrs = _captured_attributes(span)
    serialized = str(attrs)
    assert "http.request.body" not in attrs
    assert "http.response.body" not in attrs
    for sentinel in (billing_email, billing_address, invoice_url):
        assert sentinel not in serialized
