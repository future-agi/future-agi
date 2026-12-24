"""Regression tests proving licensing activation & heartbeat never use sha256(key) as credential."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from ee.licensing import activation_client, heartbeat
from ee.licensing.validator import hash_key


@pytest.fixture(autouse=True)
def _reset_activation_state():
    activation_client.invalidate_token()
    activation_client._failure_state.last = None
    activation_client._failure_state.lookup_detail = None
    yield
    activation_client.invalidate_token()
    activation_client._failure_state.last = None
    activation_client._failure_state.lookup_detail = None


def test_activation_proves_key_possession_and_hides_heartbeat_secret():
    import importlib.util

    raw_key = "fagi_live_license_key_for_proof_test"
    instance_id = "11111111-2222-3333-4444-555555555555"
    state = SimpleNamespace(instance_id=instance_id)

    def _fake_post(url, *, json, headers=None, timeout):
        # The control plane refuses the stored hash; it checks the raw key and
        # a fresh body proof (ee control_plane.activation._valid_activation_proof).
        assert "license_key_hash" not in json
        assert not headers
        assert json["license_key"] == raw_key
        ts = json["activation_timestamp"]
        assert isinstance(ts, int) and abs(time.time() - ts) < 300
        expected_proof = hmac.new(
            raw_key.encode(),
            f"futureagi-activation-v2:{instance_id}:{ts}".encode(),
            hashlib.sha256,
        ).hexdigest()
        assert json["activation_proof"] == expected_proof
        assert json["activation_proof"] != hash_key(raw_key)
        return httpx.Response(
            200,
            json={
                "access_token": "svc-token-123",
                "expires_in": 3600,
                "heartbeat_secret": "per-instance-hb-secret-xyz",
            },
        )

    post_target = (
        "tracer.services.background_transport.httpx_post"
        if importlib.util.find_spec("tracer.services.background_transport") is not None
        else "httpx.post"
    )
    with (
        patch.object(
            activation_client, "_get_configured_license_key", return_value=raw_key
        ),
        patch(
            "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
            return_value=state,
        ),
        patch("tfc.deployment_telemetry.config.get_version", return_value="2.0.0"),
        patch(post_target, side_effect=_fake_post),
    ):
        token = activation_client.get_service_token()
        assert token is not None
        assert token.heartbeat_secret == "per-instance-hb-secret-xyz"
        assert "per-instance-hb-secret-xyz" not in repr(token)
        assert activation_client.get_heartbeat_secret() == b"per-instance-hb-secret-xyz"


def test_heartbeat_uses_instance_secret_never_stored_key_hash():
    raw_key = "fagi_live_license_key_for_hb_test"
    instance_secret = b"per-instance-hb-secret-abc"
    snapshot = SimpleNamespace(license_id="lic-123")
    state = SimpleNamespace(instance_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    captured: dict[str, object] = {}

    def _fake_post(url, *, content, timeout, headers):
        captured["body"] = content
        captured["headers"] = headers
        return httpx.Response(200, json={"ok": True})

    with (
        patch.object(
            activation_client, "_get_configured_license_key", return_value=raw_key
        ),
        patch.object(
            activation_client, "get_heartbeat_secret", return_value=instance_secret
        ),
        patch("ee.licensing.state.get_snapshot", return_value=snapshot),
        patch(
            "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
            return_value=state,
        ),
        patch("tfc.deployment_telemetry.config.get_version", return_value="2.0.0"),
        patch(
            "tfc.deployment_telemetry.config.detect_deployment_type",
            return_value="self_hosted",
        ),
        patch.object(heartbeat, "collect_heartbeat_usage", return_value={}),
        patch("httpx.post", side_effect=_fake_post),
    ):
        assert heartbeat.send_heartbeat() is True

    body = captured["body"]
    headers = captured["headers"]
    assert isinstance(body, bytes)
    assert isinstance(headers, dict)
    assert headers["X-FutureAGI-Heartbeat-Key-Scheme"] == "instance-secret"
    expected_sig = hmac.new(instance_secret, body, hashlib.sha256).hexdigest()
    legacy_hash_sig = hmac.new(
        hash_key(raw_key).encode(), body, hashlib.sha256
    ).hexdigest()
    assert headers["X-FutureAGI-Heartbeat-Signature"] == expected_sig
    assert headers["X-FutureAGI-Heartbeat-Signature"] != legacy_hash_sig


def test_heartbeat_fallback_derives_key_distinct_from_stored_hash():
    raw_key = "fagi_live_license_key_for_fallback_test"
    snapshot = SimpleNamespace(license_id="lic-456")
    state = SimpleNamespace(instance_id="12345678-1234-5678-1234-567812345678")
    captured: dict[str, object] = {}

    def _fake_post(url, *, content, timeout, headers):
        captured["body"] = content
        captured["headers"] = headers
        return httpx.Response(200, json={"ok": True})

    with (
        patch.object(
            activation_client, "_get_configured_license_key", return_value=raw_key
        ),
        patch.object(activation_client, "get_heartbeat_secret", return_value=None),
        patch("ee.licensing.state.get_snapshot", return_value=snapshot),
        patch(
            "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
            return_value=state,
        ),
        patch("tfc.deployment_telemetry.config.get_version", return_value="2.0.0"),
        patch(
            "tfc.deployment_telemetry.config.detect_deployment_type",
            return_value="self_hosted",
        ),
        patch.object(heartbeat, "collect_heartbeat_usage", return_value={}),
        patch("httpx.post", side_effect=_fake_post),
    ):
        assert heartbeat.send_heartbeat() is True

    body = captured["body"]
    headers = captured["headers"]
    assert isinstance(body, bytes)
    assert isinstance(headers, dict)
    assert headers["X-FutureAGI-Heartbeat-Key-Scheme"] == "hmac-v2"
    expected_sig = hmac.new(
        heartbeat.derive_heartbeat_key(raw_key), body, hashlib.sha256
    ).hexdigest()
    legacy_hash_sig = hmac.new(
        hash_key(raw_key).encode(), body, hashlib.sha256
    ).hexdigest()
    assert headers["X-FutureAGI-Heartbeat-Signature"] == expected_sig
    assert headers["X-FutureAGI-Heartbeat-Signature"] != legacy_hash_sig


@pytest.mark.django_db
def test_schedule_time_limit_covers_slow_usage_reads_and_the_check_in(monkeypatch):
    """Every ClickHouse read may use its whole timeout and the check-in still goes."""
    from tfc.deployment_telemetry import ch_counts
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
    from tfc.temporal.schedules.enterprise_heartbeat import (
        ENTERPRISE_HEARTBEAT_SCHEDULES,
    )

    read_seconds: list[float] = []
    post_seconds: list[float] = []
    bodies: list[bytes] = []

    class _SlowClickHouse:
        def execute_read(self, query, params, timeout_ms):
            read_seconds.append(timeout_ms / 1000)
            raise TimeoutError("the read used its whole timeout")

    def _fake_post(url, *, content, timeout, headers):
        post_seconds.append(timeout)
        bodies.append(content)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(ch_counts, "_ch25_client", _SlowClickHouse())
    with (
        patch.object(
            activation_client,
            "_get_configured_license_key",
            return_value="fagi_live_license_key_for_slow_usage_test",
        ),
        patch.object(activation_client, "get_heartbeat_secret", return_value=b"secret"),
        patch(
            "ee.licensing.state.get_snapshot",
            return_value=SimpleNamespace(license_id="lic-789"),
        ),
        patch(
            "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
            return_value=SimpleNamespace(
                instance_id="99999999-8888-7777-6666-555555555555"
            ),
        ),
        patch("tfc.deployment_telemetry.config.get_version", return_value="2.0.0"),
        patch(
            "tfc.deployment_telemetry.config.detect_deployment_type",
            return_value="self_hosted",
        ),
        patch("httpx.post", side_effect=_fake_post),
    ):
        assert heartbeat.send_heartbeat() is True

    (body,) = bodies
    usage = json.loads(body)["usage_data"]
    # A count that timed out is unknown (null), never zero.
    assert (usage["traces_count"], usage["spans_count"]) == (None, None)
    # Traces, spans and the projects behind active users.
    assert len(read_seconds) == 3
    (schedule,) = ENTERPRISE_HEARTBEAT_SCHEDULES
    time_limit = _ACTIVITY_REGISTRY[schedule.activity_name]["time_limit"]
    assert time_limit > sum(read_seconds) + sum(post_seconds)
