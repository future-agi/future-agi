"""Unit tests for the sandbox ephemeral gateway key expiry & revoke-retry sweep."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from agentcc.services.gateway_client import GatewayClientError
from simulate.services import sandbox_ephemeral_key as sek
from simulate.tasks.hosted_harness_key_retirement import (
    sweep_expired_sandbox_gateway_keys,
)


@pytest.fixture(autouse=True)
def _clean_sandbox_key_state():
    cache.delete(sek._KEY_REGISTRY_CACHE_KEY)
    with sek._ACTIVE_KEYS_LOCK:
        sek._ACTIVE_KEY_IDS.clear()
    yield
    cache.delete(sek._KEY_REGISTRY_CACHE_KEY)
    with sek._ACTIVE_KEYS_LOCK:
        sek._ACTIVE_KEY_IDS.clear()


def test_sweep_retires_expired_key_and_keeps_active_key():
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    sek._remember_key_id(
        "run-expired", "key-expired", 600, expires_at=base - timedelta(minutes=5)
    )
    sek._remember_key_id(
        "run-active", "key-active", 600, expires_at=base + timedelta(minutes=30)
    )

    fake_client = MagicMock()
    with patch.object(sek, "_build_gateway_admin_client", return_value=fake_client):
        stats = sek.sweep_sandbox_ephemeral_keys(now=base)

    assert stats == {
        "tracked": 2,
        "due": 1,
        "revoked": 1,
        "failed": 0,
        "kept_active": 1,
    }
    fake_client.revoke_key.assert_called_once_with("key-expired")
    tracked = sek.list_tracked_sandbox_keys()
    assert set(tracked) == {"key-active"}


def test_sweep_retries_unconfirmed_revoke_until_gateway_confirms_404():
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    sek._remember_key_id(
        "run-retry", "key-retry", 3600, expires_at=base + timedelta(hours=1)
    )

    failing_client = MagicMock()
    failing_client.revoke_key.side_effect = GatewayClientError(
        "gateway unavailable", status_code=503
    )
    with patch.object(sek, "_build_gateway_admin_client", return_value=failing_client):
        assert not sek.revoke_ephemeral_sandbox_key("run-retry", key_id="key-retry")
        first_sweep = sek.sweep_sandbox_ephemeral_keys(now=base)

    assert first_sweep == {
        "tracked": 1,
        "due": 1,
        "revoked": 0,
        "failed": 1,
        "kept_active": 0,
    }
    tracked = sek.list_tracked_sandbox_keys()
    assert tracked["key-retry"]["revoke_requested"] is True

    confirming_404_client = MagicMock()
    confirming_404_client.revoke_key.side_effect = GatewayClientError(
        "not found", status_code=404
    )
    with patch.object(
        sek, "_build_gateway_admin_client", return_value=confirming_404_client
    ):
        second_sweep = sek.sweep_sandbox_ephemeral_keys(now=base)
        third_sweep = sek.sweep_sandbox_ephemeral_keys(now=base)

    assert second_sweep == {
        "tracked": 1,
        "due": 1,
        "revoked": 1,
        "failed": 0,
        "kept_active": 0,
    }
    confirming_404_client.revoke_key.assert_called_once_with("key-retry")
    assert sek.list_tracked_sandbox_keys() == {}
    assert third_sweep == {
        "tracked": 0,
        "due": 0,
        "revoked": 0,
        "failed": 0,
        "kept_active": 0,
    }


def test_sweep_retries_unconfirmed_revoke_until_2xx_when_client_was_missing():
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    with patch.object(sek, "_build_gateway_admin_client", return_value=None):
        assert not sek.revoke_ephemeral_sandbox_key("run-unseen", key_id="key-unseen")

    tracked = sek.list_tracked_sandbox_keys()
    assert tracked["key-unseen"]["revoke_requested"] is True

    ok_client = MagicMock()
    with patch.object(sek, "_build_gateway_admin_client", return_value=ok_client):
        stats = sek.sweep_sandbox_ephemeral_keys(now=base)

    assert stats["revoked"] == 1
    assert stats["failed"] == 0
    ok_client.revoke_key.assert_called_once_with("key-unseen")
    assert sek.list_tracked_sandbox_keys() == {}


def test_sweep_respects_max_keys_bound():
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    expired_at = base - timedelta(minutes=1)
    for idx in range(3):
        sek._remember_key_id(f"run-{idx}", f"key-{idx}", 60, expires_at=expired_at)

    fake_client = MagicMock()
    with patch.object(sek, "_build_gateway_admin_client", return_value=fake_client):
        first = sek.sweep_sandbox_ephemeral_keys(now=base, max_keys=2)
        second = sek.sweep_sandbox_ephemeral_keys(now=base, max_keys=2)

    assert first["tracked"] == 3
    assert first["due"] == 3
    assert first["revoked"] == 2
    assert second["tracked"] == 1
    assert second["revoked"] == 1
    assert sek.list_tracked_sandbox_keys() == {}


def test_sweep_empty_or_zero_limit_returns_cleanly():
    assert sek.sweep_sandbox_ephemeral_keys() == {
        "tracked": 0,
        "due": 0,
        "revoked": 0,
        "failed": 0,
        "kept_active": 0,
    }
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    sek._remember_key_id("run-1", "key-1", 60, expires_at=base - timedelta(minutes=1))
    assert sek.sweep_sandbox_ephemeral_keys(now=base, max_keys=0) == {
        "tracked": 1,
        "due": 0,
        "revoked": 0,
        "failed": 0,
        "kept_active": 0,
    }


def test_sweep_task_wrapper_delegates_to_service():
    expected = {
        "tracked": 2,
        "due": 1,
        "revoked": 1,
        "failed": 0,
        "kept_active": 1,
    }
    with patch(
        "simulate.services.sandbox_ephemeral_key.sweep_sandbox_ephemeral_keys",
        return_value=expected,
    ) as mocked:
        result = sweep_expired_sandbox_gateway_keys()
    assert result == expected
    mocked.assert_called_once_with()
