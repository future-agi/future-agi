"""Operator alert tests when an MCP OAuth client's failure budget is used up."""

import os
import time
import uuid
from unittest.mock import patch

import pytest
import structlog
from django.core.cache import cache
from django.db import DatabaseError
from django.test import override_settings
from redis.exceptions import RedisError

import mcp_server.throttles as throttles
from mcp_server import rate_limiter
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.oauth_utils import hash_client_secret
from mcp_server.throttles import CLIENT_AUTH_FAILURE_BUDGET_ALARM
from tfc.logging.sentry import _get_before_send

TOKEN_URL = "/mcp/oauth/token/"
CLIENT_SECRET = "super-secret-client-credential-98765"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clear_throttle_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def oauth_client_app():
    return MCPOAuthClient.objects.create(
        client_id="cursor-mcp-client",
        client_secret_hash=hash_client_secret(CLIENT_SECRET),
        name="Cursor MCP",
        redirect_uris=["https://example.com/callback"],
    )


def _post_token(api_client, payload, *, remote_addr):
    return api_client.post(
        TOKEN_URL,
        payload,
        format="json",
        REMOTE_ADDR=remote_addr,
    )


def _base_payload(client_id, grant_type="refresh_token"):
    if grant_type == "authorization_code":
        return {
            "grant_type": "authorization_code",
            "code": "bad-code",
            "client_id": client_id,
            "redirect_uri": "https://example.com/callback",
        }
    return {
        "grant_type": "refresh_token",
        "refresh_token": "bad-refresh-token",
        "client_id": client_id,
    }


def _alert_records(logs):
    return [
        entry
        for entry in logs
        if entry.get("event") == CLIENT_AUTH_FAILURE_BUDGET_ALARM
    ]


class _FailingAlertCache:
    """Fail ``add`` only for the alert cooldown key so other cache calls work."""

    def __init__(self, inner, failing_key):
        self._inner = inner
        self._failing_key = failing_key

    def add(self, key, *args, **kwargs):
        if key == self._failing_key:
            raise RedisError("cache add down")
        return self._inner.add(key, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


@override_settings(
    MCP_OAUTH_TOKEN_IP_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_GLOBAL_THROTTLE_RATE="3/min",
    MCP_OAUTH_TOKEN_INVALID_ATTEMPT_LIMIT=100,
)
@pytest.mark.parametrize("grant_type", ["refresh_token", "authorization_code"])
def test_alert_fires_when_failure_budget_is_used_up_and_names_client_not_secret(
    api_client, oauth_client_app, grant_type
):
    payload = _base_payload(oauth_client_app.client_id, grant_type=grant_type)
    wrong_secrets = [f"wrong-secret-guess-{i}" for i in range(4)]
    addresses = [f"203.0.113.{10 + i}" for i in range(5)]

    with (
        patch("mcp_server.throttles.capture_message") as mock_capture,
        structlog.testing.capture_logs() as logs,
    ):
        for idx in range(2):
            resp = _post_token(
                api_client,
                {**payload, "client_secret": wrong_secrets[idx]},
                remote_addr=addresses[idx],
            )
            assert resp.status_code == 401
        # Budget is 2/3 used; no alert yet.
        assert mock_capture.call_count == 0
        assert _alert_records(logs) == []

        # Third failure uses up the shared budget and fires the alert immediately.
        third = _post_token(
            api_client,
            {**payload, "client_secret": wrong_secrets[2]},
            remote_addr=addresses[2],
        )
        assert third.status_code == 401
        assert mock_capture.call_count == 1
        assert len(_alert_records(logs)) == 1

        # Further new addresses get 429 (even with the real secret) without
        # duplicating the alert during the cooldown window.
        fourth = _post_token(
            api_client,
            {**payload, "client_secret": wrong_secrets[3]},
            remote_addr=addresses[3],
        )
        fifth = _post_token(
            api_client,
            {**payload, "client_secret": CLIENT_SECRET},
            remote_addr=addresses[4],
        )
        assert fourth.status_code == 429
        assert fourth.data["error"] == "slow_down"
        assert fifth.status_code == 429
        assert fifth.data["error"] == "slow_down"
        assert mock_capture.call_count == 1
        assert len(_alert_records(logs)) == 1

    log_entry = _alert_records(logs)[0]
    assert log_entry["log_level"] == "error"
    assert log_entry["alarm"] == CLIENT_AUTH_FAILURE_BUDGET_ALARM
    assert log_entry["client_id"] == oauth_client_app.client_id
    assert log_entry["client_name"] == oauth_client_app.name
    assert log_entry["grant_type"] == grant_type
    assert log_entry["failure_limit"] == 3
    assert log_entry["window_seconds"] == 60

    message = mock_capture.call_args.args[0]
    kwargs = mock_capture.call_args.kwargs
    assert kwargs["level"] == "error"
    assert oauth_client_app.client_id in message
    assert CLIENT_AUTH_FAILURE_BUDGET_ALARM in message
    assert kwargs["tags"] == {
        "alarm": CLIENT_AUTH_FAILURE_BUDGET_ALARM,
        "client_id": oauth_client_app.client_id,
    }
    assert kwargs["context"]["mcp_oauth"]["client_id"] == oauth_client_app.client_id
    assert kwargs["context"]["mcp_oauth"]["client_name"] == oauth_client_app.name
    assert kwargs["context"]["mcp_oauth"]["failure_limit"] == 3
    assert kwargs["context"]["mcp_oauth"]["window_seconds"] == 60

    # Verify the live Sentry before_send scrubber preserves the alert and client.
    before_send = _get_before_send()
    scrubbed = before_send(
        {
            "level": kwargs["level"],
            "message": message,
            "logentry": {"message": message},
            "tags": dict(kwargs["tags"]),
            "contexts": dict(kwargs["context"]),
        },
        {},
    )
    assert scrubbed is not None
    assert scrubbed["message"] == message
    assert scrubbed["logentry"]["message"] == message

    serialized = f"{log_entry!r} {message!r} {kwargs!r} {scrubbed!r}"
    for secret in [CLIENT_SECRET, *wrong_secrets]:
        assert secret not in serialized
    for addr in addresses:
        assert addr not in serialized


@override_settings(
    MCP_OAUTH_TOKEN_IP_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_GLOBAL_THROTTLE_RATE="2/min",
    MCP_OAUTH_TOKEN_INVALID_ATTEMPT_LIMIT=100,
)
def test_alert_covers_known_address_post_cooldown_refusal_and_second_client(
    api_client, oauth_client_app
):
    other_client = MCPOAuthClient.objects.create(
        client_id="claude-mcp-client",
        client_secret_hash=hash_client_secret("other-client-secret-54321"),
        name="Claude MCP",
    )
    payload = _base_payload(oauth_client_app.client_id)
    known_addr = "198.51.100.40"

    # Mark address as known via a successful client authentication.
    signed_in = _post_token(
        api_client,
        {**payload, "client_secret": CLIENT_SECRET},
        remote_addr=known_addr,
    )
    assert signed_in.status_code == 400
    assert signed_in.data["error"] == "invalid_grant"

    with (
        patch("mcp_server.throttles.capture_message") as mock_capture,
        structlog.testing.capture_logs() as logs,
    ):
        first = _post_token(
            api_client,
            {**payload, "client_secret": "bad-known-1"},
            remote_addr=known_addr,
        )
        assert first.status_code == 401
        assert mock_capture.call_count == 0

        second = _post_token(
            api_client,
            {**payload, "client_secret": "bad-known-2"},
            remote_addr=known_addr,
        )
        assert second.status_code == 401
        assert mock_capture.call_count == 1
        assert oauth_client_app.client_id in mock_capture.call_args.args[0]

        # Once the alert cooldown expires while the budget is still full, a new
        # address getting 429 triggers a fresh alert with retry_after_seconds.
        cache.delete(throttles._alert_cooldown_key(oauth_client_app.client_id))
        refused = _post_token(
            api_client,
            {**payload, "client_secret": "still-blocked-secret"},
            remote_addr="203.0.113.55",
        )
        assert refused.status_code == 429
        assert mock_capture.call_count == 2
        retry_ctx = mock_capture.call_args.kwargs["context"]["mcp_oauth"]
        assert retry_ctx["client_id"] == oauth_client_app.client_id
        assert retry_ctx["retry_after_seconds"] > 0
        assert "still-blocked-secret" not in str(mock_capture.call_args)

        # Exhausting a second client fires independently even while the first
        # client is in cooldown.
        other_payload = _base_payload(other_client.client_id)
        for idx in range(2):
            resp = _post_token(
                api_client,
                {**other_payload, "client_secret": f"wrong-other-{idx}"},
                remote_addr=f"203.0.113.{60 + idx}",
            )
            assert resp.status_code == 401
        assert mock_capture.call_count == 3
        assert other_client.client_id in mock_capture.call_args.args[0]
        assert len(_alert_records(logs)) == 3


@override_settings(
    MCP_OAUTH_TOKEN_IP_THROTTLE_RATE="2/min",
    MCP_OAUTH_TOKEN_CLIENT_THROTTLE_RATE="2/min",
    MCP_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_THROTTLE_RATE="2/min",
    MCP_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_GLOBAL_THROTTLE_RATE="4/min",
    MCP_OAUTH_TOKEN_INVALID_ATTEMPT_LIMIT=2,
)
def test_other_throttles_valid_signin_and_unknown_client_do_not_false_alert(
    api_client, oauth_client_app
):
    payload = _base_payload(oauth_client_app.client_id)

    with (
        patch("mcp_server.throttles.capture_message") as mock_capture,
        structlog.testing.capture_logs() as logs,
    ):
        # One address hits per-IP, per-address failure, and invalid-attempt
        # lockout (2/4 global budget used): no alert.
        for idx in range(3):
            resp = _post_token(
                api_client,
                {**payload, "client_secret": f"wrong-ip-{idx}"},
                remote_addr="203.0.113.70",
            )
            assert resp.status_code == (401 if idx < 2 else 429)
        assert mock_capture.call_count == 0

        # Valid new-address sign-ins release their temporary reservation and
        # trigger the authenticated per-client throttle without alerting.
        for idx in range(3):
            resp = _post_token(
                api_client,
                {**payload, "client_secret": CLIENT_SECRET},
                remote_addr=f"198.51.100.{70 + idx}",
            )
            assert resp.status_code == (400 if idx < 2 else 429)
        assert mock_capture.call_count == 0

        # Exhausting an unregistered client_id never fires an operator alert.
        unknown_payload = _base_payload("attacker-invented-client-id")
        for idx in range(5):
            resp = _post_token(
                api_client,
                {**unknown_payload, "client_secret": "bogus-secret"},
                remote_addr=f"203.0.113.{80 + idx}",
            )
            assert resp.status_code == (401 if idx < 4 else 429)
        assert mock_capture.call_count == 0
        assert _alert_records(logs) == []

        # Third failure leaves one slot free; a valid new-address sign-in
        # temporarily uses slot 4 and gives it back without alerting.
        third = _post_token(
            api_client,
            {**payload, "client_secret": "wrong-third"},
            remote_addr="203.0.113.71",
        )
        assert third.status_code == 401
        assert mock_capture.call_count == 0

        code_payload = _base_payload(
            oauth_client_app.client_id, grant_type="authorization_code"
        )
        valid_slot4 = _post_token(
            api_client,
            {**code_payload, "client_secret": CLIENT_SECRET},
            remote_addr="198.51.100.75",
        )
        assert valid_slot4.status_code == 400
        assert valid_slot4.data["error"] == "invalid_grant"
        assert mock_capture.call_count == 0

        # Fourth failure actually uses up slot 4 and fires the alert once.
        fourth = _post_token(
            api_client,
            {**payload, "client_secret": "wrong-fourth"},
            remote_addr="203.0.113.72",
        )
        assert fourth.status_code == 401
        assert mock_capture.call_count == 1
        assert len(_alert_records(logs)) == 1


@override_settings(
    MCP_OAUTH_TOKEN_IP_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_THROTTLE_RATE="100/min",
    MCP_OAUTH_TOKEN_CLIENT_AUTH_FAILURE_GLOBAL_THROTTLE_RATE="1/min",
    MCP_OAUTH_TOKEN_INVALID_ATTEMPT_LIMIT=100,
)
def test_alert_backend_errors_never_break_oauth_token_responses(
    api_client, oauth_client_app, monkeypatch
):
    payload = {
        **_base_payload(oauth_client_app.client_id),
        "client_secret": "wrong-secret",
    }

    # 1. Count error during post-failure check still returns 401 cleanly.
    with (
        patch.object(
            throttles, "sliding_window_count", side_effect=RedisError("count down")
        ),
        patch("mcp_server.throttles.capture_message") as mock_capture,
    ):
        first = _post_token(api_client, payload, remote_addr="203.0.113.101")
    assert first.status_code == 401
    assert first.data["error"] == "invalid_client"
    assert mock_capture.call_count == 0

    # 2. DB error while looking up the client on a 429 refusal still returns 429.
    with (
        patch.object(
            MCPOAuthClient.objects, "filter", side_effect=DatabaseError("db down")
        ),
        patch("mcp_server.throttles.capture_message") as mock_capture,
    ):
        second = _post_token(api_client, payload, remote_addr="203.0.113.102")
    assert second.status_code == 429
    assert second.data["error"] == "slow_down"
    assert int(second["Retry-After"]) > 0
    assert mock_capture.call_count == 0

    # 3. Cooldown cache.add failure fails open so the alert still fires cleanly.
    cache.clear()
    monkeypatch.setattr(
        throttles,
        "cache",
        _FailingAlertCache(
            cache, throttles._alert_cooldown_key(oauth_client_app.client_id)
        ),
    )
    with patch("mcp_server.throttles.capture_message") as mock_capture:
        third = _post_token(api_client, payload, remote_addr="203.0.113.103")
    assert third.status_code == 401
    assert mock_capture.call_count == 1
    assert oauth_client_app.client_id in mock_capture.call_args.args[0]


@pytest.mark.skipif(not os.environ.get("REDIS_URL"), reason="needs Redis")
def test_redis_sliding_window_count_prunes_expired_entries():
    import redis

    client = redis.Redis.from_url(os.environ["REDIS_URL"])
    client.ping()
    count_script = client.register_script(rate_limiter._SINGLE_WINDOW_COUNT_LUA)
    key = f"mcp_oauth_count_test:{uuid.uuid4().hex}"
    now = time.time()
    duration = 60

    try:
        client.zadd(
            key,
            {
                "expired": now - duration,
                "active-1": now - 10,
                "active-2": now - 1,
            },
        )
        assert int(count_script(keys=[key], args=[now, duration])) == 2
        assert client.zscore(key, "expired") is None
    finally:
        client.delete(key)
