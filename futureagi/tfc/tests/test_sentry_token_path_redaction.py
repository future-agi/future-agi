"""Sentry backend scrubbing redacts credential tokens in URL path segments."""

from tfc.logging.sentry import (
    _before_breadcrumb,
    _before_send_transaction,
    _get_before_send,
)
from tfc.utils.path_redaction import TOKEN_PLACEHOLDER, redact_token_path

UID = "NWYxZThhM2ItN2Q2Yy00ZTJm"
INVITE_TOKEN = "d0m3q8-0a1b2c3d4e5f60718293a4b5"
RESET_TOKEN = "gAAAAABnSyntheticResetValue_x-Yz0123456789abcdef=="
ACTIVATE_TOKEN = "c9k2t1-5f1e8a3b7d6c4e2f9a1b0c3d"
SHARED_TOKEN = "q7Vb2kXo9TzR4mWn8sLc1yHd6pEa3uJf0gKi5tNw"
INGRESS_TOKEN = "hx_3fK9aQ2mZ7rT1vB8nL4cW6yE0pD5sG"

TOKEN_ROUTES = [
    (
        f"/accounts/accept-invitation/{UID}/{INVITE_TOKEN}/",
        f"/accounts/accept-invitation/{UID}/{TOKEN_PLACEHOLDER}/",
        INVITE_TOKEN,
    ),
    (
        f"/accounts/password-reset-confirm/{UID}/{RESET_TOKEN}/",
        f"/accounts/password-reset-confirm/{UID}/{TOKEN_PLACEHOLDER}/",
        RESET_TOKEN,
    ),
    (
        f"/accounts/activate/{UID}/{ACTIVATE_TOKEN}/",
        f"/accounts/activate/{UID}/{TOKEN_PLACEHOLDER}/",
        ACTIVATE_TOKEN,
    ),
    (
        f"https://app.example.com/auth/jwt/invitation/accept/{UID}/{INVITE_TOKEN}",
        f"https://app.example.com/auth/jwt/invitation/accept/{UID}/{TOKEN_PLACEHOLDER}",
        INVITE_TOKEN,
    ),
    (
        f"https://app.example.com/auth/jwt/invitation/set-password/{UID}/{INVITE_TOKEN}",
        f"https://app.example.com/auth/jwt/invitation/set-password/{UID}/{TOKEN_PLACEHOLDER}",
        INVITE_TOKEN,
    ),
    (
        f"https://app.example.com/auth/jwt/verify/{UID}/{RESET_TOKEN}",
        f"https://app.example.com/auth/jwt/verify/{UID}/{TOKEN_PLACEHOLDER}",
        RESET_TOKEN,
    ),
    (
        f"https://app.example.com/shared/{SHARED_TOKEN}",
        f"https://app.example.com/shared/{TOKEN_PLACEHOLDER}",
        SHARED_TOKEN,
    ),
    (
        f"/shared/{SHARED_TOKEN}/details",
        f"/shared/{TOKEN_PLACEHOLDER}/details",
        SHARED_TOKEN,
    ),
    (
        f"/tracer/shared/{SHARED_TOKEN}/traces/abc",
        f"/tracer/shared/{TOKEN_PLACEHOLDER}/traces/abc",
        SHARED_TOKEN,
    ),
    (
        f"/simulate/api/harness/ingress/{INGRESS_TOKEN}/v1/chat/completions",
        f"/simulate/api/harness/ingress/{TOKEN_PLACEHOLDER}/v1/chat/completions",
        INGRESS_TOKEN,
    ),
]


def test_redact_token_path_covers_invite_reset_auth_and_shared_routes():
    for raw, expected, secret in TOKEN_ROUTES:
        redacted = redact_token_path(raw)
        assert redacted == expected
        assert secret not in redacted


def test_redact_token_path_leaves_unrelated_urls_unchanged():
    unrelated = [
        "https://app.example.com/projects/123/traces/456",
        "/api/v1/shared/items/789",
        "/accounts/login/",
        "/auth/jwt/login",
    ]
    for raw in unrelated:
        assert redact_token_path(raw) == raw


def test_sentry_before_send_redacts_token_paths_in_message_breadcrumb_and_transaction():
    before_send = _get_before_send()
    for raw, _expected, secret in TOKEN_ROUTES:
        event = {
            "event_id": "a" * 32,
            "message": f"Failed handling {raw}",
            "transaction": f"GET {raw}",
            "breadcrumbs": {
                "values": [
                    {
                        "category": "navigation",
                        "message": f"Navigated to {raw}",
                        "level": "info",
                    }
                ]
            },
            "extra": {"target_url": raw},
        }
        cleaned = before_send(event, {})
        assert cleaned is not None
        assert secret not in cleaned.get("message", "")
        assert (
            TOKEN_PLACEHOLDER in cleaned.get("message", "")
            or cleaned.get("message") == "[Filtered]"
        )
        assert secret not in cleaned.get("transaction", "")
        assert (
            TOKEN_PLACEHOLDER in cleaned.get("transaction", "")
            or cleaned.get("transaction") == "[Filtered]"
        )
        assert secret not in str(cleaned.get("breadcrumbs", {}))
        assert secret not in str(cleaned.get("extra", {}))


def test_sentry_before_send_preserves_unrelated_message_and_transaction():
    before_send = _get_before_send()
    safe_url = "https://app.example.com/projects/123/traces/456"
    event = {
        "event_id": "c" * 32,
        "message": f"Handled {safe_url}",
        "transaction": f"GET {safe_url}",
    }
    cleaned = before_send(event, {})
    assert cleaned is not None
    assert cleaned["message"] == f"Handled {safe_url}"
    assert cleaned["transaction"] == f"GET {safe_url}"


def test_sentry_before_breadcrumb_and_transaction_never_leak_token_paths():
    raw_invite = (
        f"https://app.example.com/auth/jwt/invitation/accept/{UID}/{INVITE_TOKEN}"
    )
    crumb = _before_breadcrumb(
        {"category": "http", "message": f"GET {raw_invite}", "level": "info"},
        {},
    )
    assert crumb is not None
    assert INVITE_TOKEN not in str(crumb)

    raw_shared = f"https://app.example.com/shared/{SHARED_TOKEN}"
    event = {
        "type": "transaction",
        "event_id": "b" * 32,
        "transaction": f"GET {raw_shared}",
        "contexts": {
            "trace": {
                "trace_id": "1" * 32,
                "span_id": "2" * 16,
                "op": "http.server",
            }
        },
        "breadcrumbs": [
            {"category": "http", "message": f"Upstream {raw_shared}", "level": "info"}
        ],
    }
    cleaned = _before_send_transaction(event, {})
    assert cleaned is not None
    assert SHARED_TOKEN not in cleaned.get("transaction", "")
    assert (
        TOKEN_PLACEHOLDER in cleaned.get("transaction", "")
        or cleaned.get("transaction") == "[Filtered]"
    )
    assert SHARED_TOKEN not in str(cleaned.get("breadcrumbs", []))
