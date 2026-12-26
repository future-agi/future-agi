"""Tests for G8: admin-email opt-in, 4xx non-retry, per-attempt opt-out, 60-min backoff."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models.user import User
from tfc.deployment_telemetry import config, payloads, sender, transport
from tfc.deployment_telemetry.models import DeploymentTelemetryState


@pytest.fixture(autouse=True)
def _enable_telemetry_for_g8(monkeypatch, tmp_path):
    monkeypatch.setenv("FUTURE_AGI_ANALYTICS", "true")
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_BUFFER_DIR", str(tmp_path / "telemetry"))
    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", raising=False)


def _response(status_code: int, body: dict | None = None):
    class _Resp:
        def __init__(self):
            self.status_code = status_code
            self._body = body or {}

        def json(self):
            return self._body

    return _Resp()


def test_share_admin_emails_defaults_off_and_accepts_truthy(monkeypatch):
    assert config.telemetry_shares_admin_emails() is False
    for truthy in ("1", "true", "yes", "on", " TRUE "):
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", truthy)
        assert config.telemetry_shares_admin_emails() is True
    for falsy in ("0", "false", "no", "off", "maybe", ""):
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", falsy)
        assert config.telemetry_shares_admin_emails() is False


@pytest.mark.django_db
def test_default_registration_omits_users_when_opt_in_off():
    User.objects.create_user(email="owner@example.com", name="Owner")
    payload = payloads.build_full_registration_payload(uuid4())
    assert payload is not None
    assert "users" not in payload
    assert payload["telemetry_disabled"] is False


@pytest.mark.django_db
def test_opt_in_includes_users_and_toggle_triggers_single_reregistration(monkeypatch):
    User.objects.create_user(email="owner@example.com", name="Owner")
    sent = []

    def fake_post(path, payload):
        sent.append((path, dict(payload)))
        return transport.TelemetryResponse(ok=True, data={"instance_secret": "sec-1"})

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.events._schedule_flush"),
        patch(
            "tfc.deployment_telemetry.sender.TelemetryClient.post",
            side_effect=fake_post,
        ),
    ):
        assert sender.ensure_registration()[0] is True
        assert "users" not in sent[-1][1]

        # Calling again with same setting does not re-register.
        assert sender.ensure_registration()[0] is True
        assert len(sent) == 1

        # Opting in triggers a single re-registration carrying users.
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", "true")
        assert sender.ensure_registration()[0] is True
        assert len(sent) == 2
        assert sent[-1][1]["users"] == [
            {"email": "owner@example.com", "domain": "example.com"}
        ]

        # Opting back out triggers one replacement registration without users.
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", "false")
        assert sender.ensure_registration()[0] is True
        assert len(sent) == 3
        assert "users" not in sent[-1][1]


@pytest.mark.django_db
def test_registration_failure_obeys_60_minute_backoff(monkeypatch):
    User.objects.create_user(email="owner@example.com", name="Owner")
    calls = 0

    def fail_post(path, payload):
        nonlocal calls
        calls += 1
        return transport.TelemetryResponse(ok=False, status_code=503)

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch(
            "tfc.deployment_telemetry.sender.TelemetryClient.post",
            side_effect=fail_post,
        ),
    ):
        assert sender.ensure_registration()[0] is False
        assert calls == 1

        # Second call inside the 60-minute window is suppressed by backoff.
        assert sender.ensure_registration()[0] is False
        assert calls == 1

        # Aging the last attempt beyond 60 minutes allows one retry.
        state = DeploymentTelemetryState.objects.get(singleton_key=1)
        state.last_registration_attempt_at = timezone.now() - timedelta(
            seconds=config.REGISTRATION_RETRY_SECONDS + 5
        )
        state.save(update_fields=["last_registration_attempt_at"])
        assert sender.ensure_registration()[0] is False
        assert calls == 2


def test_final_4xx_is_not_retried_while_408_429_and_5xx_retry(monkeypatch):
    monkeypatch.setattr(transport.time, "sleep", lambda *_: None)
    client = transport.TelemetryClient(base_url="http://127.0.0.1:9")

    for status_code in (400, 401, 403, 404, 422):
        with patch(
            "tfc.deployment_telemetry.transport.requests.post",
            return_value=_response(status_code),
        ) as post:
            res = client.post("/telemetry/register/", {"ok": True})
            assert res.ok is False
            assert res.status_code == status_code
            assert post.call_count == 1

    for status_code in (408, 429, 500, 503):
        with patch(
            "tfc.deployment_telemetry.transport.requests.post",
            return_value=_response(status_code),
        ) as post:
            res = client.post("/telemetry/register/", {"ok": True})
            assert res.ok is False
            assert res.status_code == status_code
            assert post.call_count == 3


def test_opt_out_rechecked_before_retry_attempt(monkeypatch):
    monkeypatch.setattr(transport.time, "sleep", lambda *_: None)
    client = transport.TelemetryClient(base_url="http://127.0.0.1:9")
    attempts = 0

    def fail_then_opt_out(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
        return _response(503)

    with patch(
        "tfc.deployment_telemetry.transport.requests.post",
        side_effect=fail_then_opt_out,
    ):
        res = client.post("/telemetry/heartbeat/", {"schema_version": 1})

    assert res.ok is False
    assert attempts == 1
