"""Verify per-IP sign-in blocks persist for IP_BLOCK_DURATION across headers and pods."""

import json
from unittest.mock import patch

import pytest
from django.http import HttpResponse
from django.test import RequestFactory

from accounts import authentication
from accounts.authentication import (
    IP_BLOCK_DURATION,
    MAX_LOGIN_ATTEMPTS_PER_HOUR,
    AuthMonitoringMiddleware,
)

pytestmark = pytest.mark.unit


class _SharedClockCache:
    """In-memory shared cache stand-in with deterministic monotonic TTLs."""

    def __init__(self, start: float = 10_000.0):
        self.now = start
        self._store: dict[str, tuple[object, float | None]] = {}

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def _get_entry(self, key: str):
        entry = self._store.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and self.now >= expires_at:
            del self._store[key]
            return None
        return entry

    def get(self, key: str, default=None):
        entry = self._get_entry(key)
        return default if entry is None else entry[0]

    def set(self, key: str, value, timeout=None) -> None:
        expires_at = None if timeout is None else self.now + timeout
        self._store[key] = (value, expires_at)

    def add(self, key: str, value, timeout=None) -> bool:
        if self._get_entry(key) is not None:
            return False
        self.set(key, value, timeout)
        return True

    def incr(self, key: str, delta: int = 1) -> int:
        entry = self._get_entry(key)
        if entry is None:
            raise ValueError(f"Key {key!r} not found")
        value, expires_at = entry
        updated = int(value) + delta
        self._store[key] = (updated, expires_at)
        return updated

    def decr(self, key: str, delta: int = 1) -> int:
        return self.incr(key, -delta)

    def ttl_remaining(self, key: str) -> float | None:
        entry = self._get_entry(key)
        if entry is None or entry[1] is None:
            return None
        return entry[1] - self.now


def _post_admin_login(remote_addr: str, forwarded_for: str | None = None):
    meta = {"REMOTE_ADDR": remote_addr}
    if forwarded_for is not None:
        meta["HTTP_X_FORWARDED_FOR"] = forwarded_for
    return RequestFactory().post("/admin/login/", **meta)


def _middleware(status: int = 401) -> AuthMonitoringMiddleware:
    return AuthMonitoringMiddleware(lambda _req: HttpResponse("Denied", status=status))


@pytest.fixture(autouse=True)
def _non_oss_and_clean_proxies(monkeypatch, settings):
    monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    with patch("accounts.authentication.is_oss", return_value=False):
        yield


def test_block_persists_full_hour_across_rotated_spoofed_xff_direct_client():
    shared = _SharedClockCache()
    client_ip = "203.0.113.42"
    pod_a = _middleware(status=401)

    with patch.object(authentication, "cache", shared):
        for i in range(MAX_LOGIN_ATTEMPTS_PER_HOUR):
            resp = pod_a(_post_admin_login(client_ip, f"198.51.100.{i + 1}"))
            assert resp.status_code == 401

        trigger = pod_a(_post_admin_login(client_ip, "198.51.100.250"))
        assert trigger.status_code == 403
        assert json.loads(trigger.content)["result"]["error_code"] == (
            "LOGIN_IP_RATE_LIMITED"
        )
        assert shared.ttl_remaining(f"blocked_ip_{client_ip}") == pytest.approx(
            IP_BLOCK_DURATION
        )

        # Fresh middleware instance (another pod) + rotated spoofed headers.
        pod_b = _middleware(status=200)
        for elapsed, spoofed in [
            (0, None),
            (1800, "198.51.100.99"),
            (1799, "1.2.3.4:5555"),
        ]:
            shared.advance(elapsed)
            resp = pod_b(_post_admin_login(client_ip, spoofed))
            assert resp.status_code == 403
            assert json.loads(resp.content)["result"]["error_code"] == (
                "LOGIN_IP_BLOCKED"
            )

        # Rejected requests do not extend the one-hour block TTL.
        assert shared.ttl_remaining(f"blocked_ip_{client_ip}") == pytest.approx(1.0)

        shared.advance(2)
        assert shared.get(f"blocked_ip_{client_ip}") is None
        after_expiry = _middleware(status=302)(
            _post_admin_login(client_ip, "198.51.100.123")
        )
        assert after_expiry.status_code == 302


def test_block_persists_full_hour_across_rotated_spoofed_xff_behind_trusted_proxy(
    settings,
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "10.0.0.0/24"
    shared = _SharedClockCache()
    real_client = "203.0.113.55"
    pod_a = _middleware(status=401)

    with patch.object(authentication, "cache", shared):
        for i in range(MAX_LOGIN_ATTEMPTS_PER_HOUR):
            xff = f"198.51.100.{i + 1}, {real_client}, 10.0.0.2"
            resp = pod_a(_post_admin_login("10.0.0.1", xff))
            assert resp.status_code == 401

        trigger = pod_a(
            _post_admin_login("10.0.0.1", f"198.51.100.200, {real_client}, 10.0.0.2")
        )
        assert trigger.status_code == 403
        assert json.loads(trigger.content)["result"]["error_code"] == (
            "LOGIN_IP_RATE_LIMITED"
        )
        assert shared.ttl_remaining(f"blocked_ip_{real_client}") == pytest.approx(
            IP_BLOCK_DURATION
        )

        # Separate middleware instance; spoofed left entries and port suffixes rotate.
        pod_b = _middleware(status=302)
        for elapsed, xff in [
            (0, f"198.51.100.77, {real_client}:5555, 10.0.0.2"),
            (1800, f"192.0.2.9, 198.51.100.88, {real_client}:6666, 10.0.0.3"),
            (1799, f"::ffff:{real_client}, 10.0.0.2"),
        ]:
            shared.advance(elapsed)
            resp = pod_b(_post_admin_login("10.0.0.1", xff))
            assert resp.status_code == 403
            assert json.loads(resp.content)["result"]["error_code"] == (
                "LOGIN_IP_BLOCKED"
            )

        # An unrelated client behind the same trusted proxy is not blocked.
        other = pod_b(
            _post_admin_login("10.0.0.1", "198.51.100.77, 203.0.113.88, 10.0.0.2")
        )
        assert other.status_code == 302


def test_block_accumulates_and_persists_across_separate_middleware_instances():
    shared = _SharedClockCache()
    client_ip = "203.0.113.71"
    pod_a = _middleware(status=401)
    pod_b = _middleware(status=401)
    pod_c = _middleware(status=302)

    half = MAX_LOGIN_ATTEMPTS_PER_HOUR // 2
    remainder = MAX_LOGIN_ATTEMPTS_PER_HOUR - half

    with patch.object(authentication, "cache", shared):
        for i in range(half):
            resp = pod_a(_post_admin_login(client_ip, f"198.51.100.{i + 1}"))
            assert resp.status_code == 401

        for i in range(remainder):
            resp = pod_b(_post_admin_login(client_ip, f"198.51.100.{half + i + 1}"))
            assert resp.status_code == 401

        trigger = pod_b(_post_admin_login(client_ip, "198.51.100.251"))
        assert trigger.status_code == 403
        assert json.loads(trigger.content)["result"]["error_code"] == (
            "LOGIN_IP_RATE_LIMITED"
        )

        # Third independent pod immediately sees the shared block for the full hour.
        shared.advance(IP_BLOCK_DURATION - 1)
        blocked = pod_c(_post_admin_login(client_ip, "198.51.100.252"))
        assert blocked.status_code == 403
        assert json.loads(blocked.content)["result"]["error_code"] == "LOGIN_IP_BLOCKED"
