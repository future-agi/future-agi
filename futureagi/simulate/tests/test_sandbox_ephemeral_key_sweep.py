"""Unit tests for the sandbox ephemeral gateway key expiry & revoke-retry sweep."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from agentcc.services.gateway_client import GatewayClientError
from simulate.services import sandbox_ephemeral_key as sek
from simulate.tasks.hosted_harness_key_retirement import (
    sweep_expired_sandbox_gateway_keys,
)
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES


class _FakeRedisHash:
    """Minimal Redis hash double covering per-key atomic HSET/HGET/HDEL/HGETALL."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[bytes, bytes]] = {}
        self.ttls: dict[str, int] = {}

    def hget(self, key: str, field: str) -> bytes | None:
        return self.hashes.get(key, {}).get(field.encode("utf-8"))

    def hset(self, key: str, field: str, value: str) -> int:
        bucket = self.hashes.setdefault(key, {})
        encoded_field = field.encode("utf-8")
        is_new = encoded_field not in bucket
        bucket[encoded_field] = value.encode("utf-8")
        return 1 if is_new else 0

    def hdel(self, key: str, field: str) -> int:
        bucket = self.hashes.get(key)
        if not bucket:
            return 0
        removed = bucket.pop(field.encode("utf-8"), None)
        return 1 if removed is not None else 0

    def hgetall(self, key: str) -> dict[bytes, bytes]:
        return dict(self.hashes.get(key, {}))

    def expire(self, key: str, ttl: int) -> bool:
        self.ttls[key] = ttl
        return True

    def delete(self, key: str) -> int:
        existed = key in self.hashes
        self.hashes.pop(key, None)
        self.ttls.pop(key, None)
        return 1 if existed else 0


@pytest.fixture(autouse=True)
def _clean_sandbox_key_state():
    sek._clear_key_registry()
    with sek._ACTIVE_KEYS_LOCK:
        sek._ACTIVE_KEY_IDS.clear()
    yield
    sek._clear_key_registry()
    with sek._ACTIVE_KEYS_LOCK:
        sek._ACTIVE_KEY_IDS.clear()


def test_registry_key_does_not_collide_with_run_id_cache_prefix():
    assert not sek._KEY_REGISTRY_CACHE_KEY.startswith(sek._CACHE_KEY_PREFIX)


def test_temporal_schedule_registers_sandbox_key_sweep():
    simulate_matches = [
        cfg
        for cfg in SIMULATE_SCHEDULES
        if cfg.schedule_id == "sweep-expired-sandbox-gateway-keys"
    ]
    assert len(simulate_matches) == 1
    cfg = simulate_matches[0]
    assert cfg.activity_name == "sweep_expired_sandbox_gateway_keys"
    assert cfg.queue == "default"
    assert 300 <= cfg.interval_seconds <= 900
    assert any(c.schedule_id == cfg.schedule_id for c in ALL_SCHEDULES)


def test_redis_hash_storage_updates_and_removes_keys_independently():
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    fake_redis = _FakeRedisHash()
    with patch.object(sek, "_resolve_registry_redis_client", return_value=fake_redis):
        sek._remember_key_id(
            "run-a", "key-a", 600, expires_at=base - timedelta(minutes=5)
        )
        sek._remember_key_id(
            "run-b", "key-b", 600, expires_at=base + timedelta(minutes=30)
        )
        ttl = fake_redis.ttls[sek._KEY_REGISTRY_CACHE_KEY]
        assert ttl == sek._KEY_REGISTRY_TTL_SECONDS
        sek._remove_key_from_registry("key-a")
        tracked = sek.list_tracked_sandbox_keys()

    assert set(tracked) == {"key-b"}
    assert tracked["key-b"]["run_id"] == "run-b"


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
        "dropped": 0,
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
        "dropped": 0,
        "kept_active": 0,
    }
    tracked = sek.list_tracked_sandbox_keys()
    assert tracked["key-retry"]["revoke_requested"] is True
    assert tracked["key-retry"]["attempts"] == 1
    assert tracked["key-retry"]["last_attempt_at"] == base.isoformat()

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
        "dropped": 0,
        "kept_active": 0,
    }
    confirming_404_client.revoke_key.assert_called_once_with("key-retry")
    assert sek.list_tracked_sandbox_keys() == {}
    assert third_sweep == {
        "tracked": 0,
        "due": 0,
        "revoked": 0,
        "failed": 0,
        "dropped": 0,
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
    assert stats["dropped"] == 0
    ok_client.revoke_key.assert_called_once_with("key-unseen")
    assert sek.list_tracked_sandbox_keys() == {}


def test_sweep_rotates_failing_keys_so_later_keys_are_not_starved():
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    expired_at = base - timedelta(minutes=10)
    sek._remember_key_id("run-bad", "key-0-bad", 60, expires_at=expired_at)
    sek._remember_key_id("run-good", "key-1-good", 60, expires_at=expired_at)

    def _revoke(key_id: str) -> None:
        if key_id == "key-0-bad":
            raise GatewayClientError("permanent failure", status_code=500)

    client = MagicMock()
    client.revoke_key.side_effect = _revoke
    with patch.object(sek, "_build_gateway_admin_client", return_value=client):
        first = sek.sweep_sandbox_ephemeral_keys(now=base, max_keys=1)
        second = sek.sweep_sandbox_ephemeral_keys(
            now=base + timedelta(minutes=1), max_keys=1
        )

    assert first["failed"] == 1
    assert first["revoked"] == 0
    assert second["revoked"] == 1
    assert second["failed"] == 0
    assert set(sek.list_tracked_sandbox_keys()) == {"key-0-bad"}


def test_sweep_respects_duration_budget():
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    expired_at = base - timedelta(minutes=1)
    for idx in range(3):
        sek._remember_key_id(f"run-{idx}", f"key-{idx}", 60, expires_at=expired_at)

    ticks = iter([0.0, 0.0, 95.0, 95.0])
    fake_client = MagicMock()
    with patch.object(sek, "_build_gateway_admin_client", return_value=fake_client):
        stats = sek.sweep_sandbox_ephemeral_keys(
            now=base,
            max_keys=10,
            max_duration_seconds=90.0,
            monotonic=lambda: next(ticks),
        )

    assert stats["due"] == 3
    assert stats["revoked"] == 1
    assert len(sek.list_tracked_sandbox_keys()) == 2


def test_sweep_drops_long_expired_key_after_repeated_failures():
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    long_expired = base - timedelta(seconds=sek._SWEEP_DROP_GRACE_SECONDS + 60)
    sek._remember_key_id("run-stuck", "key-stuck", 60, expires_at=long_expired)
    for _ in range(sek._SWEEP_MAX_FAILED_ATTEMPTS - 1):
        sek._record_key_sweep_failure("run-stuck", "key-stuck", now=base)

    failing_client = MagicMock()
    failing_client.revoke_key.side_effect = GatewayClientError(
        "gateway error", status_code=503
    )
    with patch.object(sek, "_build_gateway_admin_client", return_value=failing_client):
        stats = sek.sweep_sandbox_ephemeral_keys(now=base)

    assert stats["failed"] == 1
    assert stats["dropped"] == 1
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
        "dropped": 0,
        "kept_active": 0,
    }
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    sek._remember_key_id("run-1", "key-1", 60, expires_at=base - timedelta(minutes=1))
    assert sek.sweep_sandbox_ephemeral_keys(now=base, max_keys=0) == {
        "tracked": 1,
        "due": 0,
        "revoked": 0,
        "failed": 0,
        "dropped": 0,
        "kept_active": 0,
    }


def test_sweep_task_wrapper_delegates_to_service(monkeypatch):
    # The activity wrapper recycles DB connections; after a DB test in the same
    # worker that would touch the blocked test connection.
    monkeypatch.setattr(
        "tfc.temporal.drop_in.decorator.close_old_connections", lambda: None
    )
    expected = {
        "tracked": 2,
        "due": 1,
        "revoked": 1,
        "failed": 0,
        "dropped": 0,
        "kept_active": 1,
    }
    with patch(
        "simulate.services.sandbox_ephemeral_key.sweep_sandbox_ephemeral_keys",
        return_value=expected,
    ) as mocked:
        result = sweep_expired_sandbox_gateway_keys()
    assert result == expected
    mocked.assert_called_once_with()
