"""Tests for MCP Server rate limiter."""

import datetime
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from mcp_server import rate_limiter
from mcp_server.constants import RATE_LIMITS
from mcp_server.exceptions import RateLimitExceededError
from mcp_server.rate_limiter import (
    TIER_MAPPING,
    check_rate_limit,
    get_rate_limit_tier,
)


@pytest.mark.requires_ee
class TestGetRateLimitTier:
    """Tests for get_rate_limit_tier()."""

    @patch("ee.usage.models.usage.OrganizationSubscription")
    def test_returns_free_when_no_subscription(self, mock_cls):
        """Returns 'free' when no OrganizationSubscription exists."""

        class _DoesNotExist(Exception):
            pass

        mock_cls.DoesNotExist = _DoesNotExist
        mock_cls.objects.select_related.return_value.get.side_effect = _DoesNotExist()
        org = MagicMock()
        assert get_rate_limit_tier(org) == "free"

    @pytest.mark.parametrize("plan", ["enterprise", "free"])
    @patch("ee.usage.models.usage.OrganizationSubscription")
    def test_plan_with_free_subscription_tier(self, mock_cls, plan):
        mock_sub = mock_cls.objects.select_related.return_value.get.return_value
        mock_sub.plan = plan
        mock_sub.subscription_tier.name = "free"

        assert get_rate_limit_tier(MagicMock()) == plan

    @patch("ee.usage.models.usage.OrganizationSubscription")
    def test_returns_basic_for_basic_tier(self, _mock_cls):
        """Maps 'basic' subscription tier to 'basic' rate limit tier."""
        try:
            from ee.usage.models.usage import OrganizationSubscription
        except ImportError:
            OrganizationSubscription = None

        mock_sub = MagicMock()
        mock_sub.subscription_tier.name = "basic"
        OrganizationSubscription.objects.select_related.return_value.get.return_value = mock_sub
        org = MagicMock()
        assert get_rate_limit_tier(org) == "basic"

    @patch("ee.usage.models.usage.OrganizationSubscription")
    def test_returns_basic_for_basic_yearly_tier(self, _mock_cls):
        """Maps 'basic_yearly' subscription tier to 'basic' rate limit tier."""
        try:
            from ee.usage.models.usage import OrganizationSubscription
        except ImportError:
            OrganizationSubscription = None

        mock_sub = MagicMock()
        mock_sub.subscription_tier.name = "basic_yearly"
        OrganizationSubscription.objects.select_related.return_value.get.return_value = mock_sub
        org = MagicMock()
        assert get_rate_limit_tier(org) == "basic"

    @patch("ee.usage.models.usage.OrganizationSubscription")
    def test_returns_enterprise_for_custom_tier(self, _mock_cls):
        """Maps 'custom' subscription tier to 'enterprise' rate limit tier."""
        try:
            from ee.usage.models.usage import OrganizationSubscription
        except ImportError:
            OrganizationSubscription = None

        mock_sub = MagicMock()
        mock_sub.subscription_tier.name = "custom"
        OrganizationSubscription.objects.select_related.return_value.get.return_value = mock_sub
        org = MagicMock()
        assert get_rate_limit_tier(org) == "enterprise"

    @patch("ee.usage.models.usage.OrganizationSubscription")
    def test_returns_free_for_unknown_tier(self, _mock_cls):
        """Falls back to 'free' for unknown tier names."""
        try:
            from ee.usage.models.usage import OrganizationSubscription
        except ImportError:
            OrganizationSubscription = None

        mock_sub = MagicMock()
        mock_sub.subscription_tier.name = "unknown_tier"
        OrganizationSubscription.objects.select_related.return_value.get.return_value = mock_sub
        org = MagicMock()
        assert get_rate_limit_tier(org) == "free"


def test_returns_free_when_ee_absent(monkeypatch):
    """Runs on both lanes: with ee's subscription model unimportable, fall back to free."""
    monkeypatch.setitem(sys.modules, "ee.usage.models.usage", None)
    assert get_rate_limit_tier(MagicMock()) == "free"


class TestCheckRateLimit:
    """Tests for check_rate_limit()."""

    @pytest.fixture(autouse=True)
    def _cloud_plan_limits(self, monkeypatch):
        monkeypatch.setattr(rate_limiter, "_plan_rate_limit_applies", lambda: True)

    @patch("mcp_server.rate_limiter.cache")
    def test_allows_calls_within_limit(self, mock_cache):
        """Calls within rate limit should succeed without raising."""
        mock_cache.get.return_value = None  # No existing window / count
        # Should not raise
        check_rate_limit("org-123", "free")

    @patch("mcp_server.rate_limiter.cache")
    def test_allows_calls_up_to_limit_minus_one(self, mock_cache):
        """Calls right below the per-minute limit should succeed."""
        now = time.time()
        limit = RATE_LIMITS["free"]["per_minute"]
        timestamps = [now - i * 0.1 for i in range(limit - 1)]

        def side_effect(key, default=None):
            if "min" in key:
                return timestamps
            return 0  # day count

        mock_cache.get.side_effect = side_effect
        # Should not raise (19 < 20)
        check_rate_limit("org-123", "free")

    @patch("mcp_server.rate_limiter.cache")
    def test_raises_when_per_minute_exceeded(self, mock_cache):
        """Exceeding per-minute limit raises RateLimitExceededError."""
        now = time.time()
        limit = RATE_LIMITS["free"]["per_minute"]
        timestamps = [now - i * 0.1 for i in range(limit)]

        def side_effect(key, default=None):
            if "min" in key:
                return timestamps
            return 0  # day count

        mock_cache.get.side_effect = side_effect

        with pytest.raises(RateLimitExceededError) as exc_info:
            check_rate_limit("org-123", "free")

        assert f"{limit} calls/minute" in str(exc_info.value)
        assert exc_info.value.retry_after >= 1

    @patch("mcp_server.rate_limiter.cache")
    def test_raises_when_per_day_exceeded(self, mock_cache):
        """Exceeding per-day limit raises RateLimitExceededError."""

        def side_effect(key, default=None):
            if "min" in key:
                return []  # empty minute window
            return RATE_LIMITS["free"]["per_day"]

        mock_cache.get.side_effect = side_effect

        with pytest.raises(RateLimitExceededError) as exc_info:
            check_rate_limit("org-123", "free")

        assert f"{RATE_LIMITS['free']['per_day']} calls/day" in str(exc_info.value)
        assert exc_info.value.retry_after > 0

    @patch("mcp_server.rate_limiter.cache")
    def test_retry_after_is_reasonable_per_minute(self, mock_cache):
        """retry_after for per-minute limit should be between 1 and 61 seconds."""
        now = time.time()
        timestamps = [now - i * 0.1 for i in range(RATE_LIMITS["free"]["per_minute"])]

        def side_effect(key, default=None):
            if "min" in key:
                return timestamps
            return 0

        mock_cache.get.side_effect = side_effect

        with pytest.raises(RateLimitExceededError) as exc_info:
            check_rate_limit("org-123", "free")

        assert 1 <= exc_info.value.retry_after <= 61

    @patch("mcp_server.rate_limiter.cache")
    def test_records_call_in_cache(self, mock_cache):
        """Successful calls should update both minute window and day counter."""
        mock_cache.get.return_value = None

        check_rate_limit("org-123", "free")

        # Should have called cache.set twice (minute window + day counter)
        assert mock_cache.set.call_count == 2
        # First call: minute window with 120s timeout
        minute_call = mock_cache.set.call_args_list[0]
        assert "min" in minute_call[0][0]
        assert minute_call[1]["timeout"] == 120 or minute_call[0][2] == 120
        # Second call: day counter with 86400s timeout
        day_call = mock_cache.set.call_args_list[1]
        assert "day" in day_call[0][0]

    @patch("mcp_server.rate_limiter.cache")
    def test_expired_timestamps_are_pruned(self, mock_cache):
        """Timestamps older than 60 seconds should be pruned from the window."""
        now = time.time()
        # Mix of recent and old timestamps
        timestamps = [now - 10, now - 20, now - 70, now - 80]  # 2 recent, 2 expired

        def side_effect(key, default=None):
            if "min" in key:
                return timestamps
            return 0

        mock_cache.get.side_effect = side_effect

        # Should not raise (only 2 valid timestamps, well under limit)
        check_rate_limit("org-123", "free")

    @patch("mcp_server.rate_limiter.cache")
    def test_falls_back_to_free_for_unknown_tier(self, mock_cache):
        """Unknown tier falls back to free tier limits."""
        now = time.time()
        timestamps = [now - i * 0.1 for i in range(RATE_LIMITS["free"]["per_minute"])]

        def side_effect(key, default=None):
            if "min" in key:
                return timestamps
            return 0

        mock_cache.get.side_effect = side_effect

        # "unknown" tier falls back to free, so a full free window should raise
        with pytest.raises(RateLimitExceededError):
            check_rate_limit("org-123", "unknown")


def _mock_windows(mock_cache, minute_calls, day_count=0):
    """Serve `minute_calls` recent timestamps and a fixed day count."""
    now = time.time()
    timestamps = [now - i * 0.1 for i in range(minute_calls)]

    def side_effect(key, default=None):
        if "min" in key:
            return list(timestamps)
        return day_count

    mock_cache.get.side_effect = side_effect


@pytest.mark.parametrize("plan", ["basic", "basic_yearly"])
class TestBasicPlanParity:
    """Basic and Basic Yearly get the same per-minute allowance as Free."""

    @pytest.fixture(autouse=True)
    def _cloud_plan_limits(self, monkeypatch):
        monkeypatch.setattr(rate_limiter, "_plan_rate_limit_applies", lambda: True)

    def test_minute_allowance_matches_free(self, plan):
        tier = TIER_MAPPING[plan]
        free_per_minute = RATE_LIMITS["free"]["per_minute"]
        assert RATE_LIMITS[tier]["per_minute"] == free_per_minute == 200

    @patch("mcp_server.rate_limiter.cache")
    def test_admits_the_last_call_free_admits(self, mock_cache, plan):
        """From identical windows one call short of Free's limit, both admit."""
        free_per_minute = RATE_LIMITS["free"]["per_minute"]
        _mock_windows(mock_cache, free_per_minute - 1)

        check_rate_limit("org-free", "free")
        check_rate_limit("org-basic", TIER_MAPPING[plan])

    @patch("mcp_server.rate_limiter.cache")
    def test_rejects_once_the_free_limit_is_reached(self, mock_cache, plan):
        _mock_windows(mock_cache, RATE_LIMITS["free"]["per_minute"])

        with pytest.raises(RateLimitExceededError) as exc_info:
            check_rate_limit("org-basic", TIER_MAPPING[plan])

        assert "200 calls/minute" in str(exc_info.value)

    @patch("mcp_server.rate_limiter.cache")
    def test_daily_limit_stays_at_ten_thousand(self, mock_cache, plan):
        tier = TIER_MAPPING[plan]
        assert RATE_LIMITS[tier]["per_day"] == 10_000

        _mock_windows(mock_cache, 0, day_count=9_999)
        check_rate_limit("org-basic", tier)

        _mock_windows(mock_cache, 0, day_count=10_000)
        with pytest.raises(RateLimitExceededError, match="10000 calls/day"):
            check_rate_limit("org-basic", tier)


def test_rate_limits_are_monotonic_across_tiers():
    """Paying tiers must never have lower limits than lower tiers."""
    tier_order = ("free", "basic", "pro", "enterprise")
    for lower, higher in zip(tier_order[:-1], tier_order[1:], strict=True):
        assert RATE_LIMITS[lower]["per_minute"] <= RATE_LIMITS[higher]["per_minute"]
        assert RATE_LIMITS[lower]["per_day"] <= RATE_LIMITS[higher]["per_day"]
        low_sessions = RATE_LIMITS[lower]["concurrent_sessions"]
        high_sessions = RATE_LIMITS[higher]["concurrent_sessions"]
        if high_sessions is not None:
            assert low_sessions is not None and low_sessions <= high_sessions


def test_other_plan_limits_are_unchanged():
    assert RATE_LIMITS["free"] == {
        "per_minute": 200,
        "per_day": 5000,
        "concurrent_sessions": 5,
    }
    assert RATE_LIMITS["pro"] == {
        "per_minute": 200,
        "per_day": 10_000,
        "concurrent_sessions": 5,
    }
    assert RATE_LIMITS["enterprise"] == {
        "per_minute": 500,
        "per_day": 100_000,
        "concurrent_sessions": None,
    }
    assert TIER_MAPPING["free"] == "free"
    assert TIER_MAPPING["custom"] == "enterprise"


LIMIT = 10
_CONCURRENT_LIMITS = {"free": {"per_minute": LIMIT, "per_day": 10_000}}


class _SlowCache:
    """Widens the read-modify-write window the way a network cache does.

    Against an in-process locmem cache the GIL hides the race, so a bare
    thread race would pass even with the serialization removed. Delaying the
    read reproduces the interleaving a real Redis round trip allows.
    """

    def __init__(self, inner, delay=0.002):
        self._inner = inner
        self._delay = delay

    def get(self, *args, **kwargs):
        time.sleep(self._delay)
        return self._inner.get(*args, **kwargs)

    def set(self, *args, **kwargs):
        return self._inner.set(*args, **kwargs)

    def incr(self, *args, **kwargs):
        return self._inner.incr(*args, **kwargs)


def _race(organization_id, callers, slow=True):
    """Fire `callers` threads at the limiter simultaneously; count the winners."""
    barrier = Barrier(callers)

    def attempt(_):
        barrier.wait()
        try:
            check_rate_limit(organization_id, "free")
            return True
        except RateLimitExceededError:
            return False

    patched = _SlowCache(cache) if slow else cache
    with patch.object(rate_limiter, "cache", patched):
        with ThreadPoolExecutor(max_workers=callers) as pool:
            return sum(pool.map(attempt, range(callers)))


class TestConcurrentLimitBoundary:
    """A stateless transport serves one organization's calls concurrently.

    Each request now runs in its own ThreadSensitiveContext, so a read-modify-
    write over the cache lets simultaneous callers overwrite each other's count
    and sail past the limit. Counting must be atomic at the boundary.
    """

    @pytest.fixture(autouse=True)
    def _cloud_plan_limits(self, monkeypatch):
        monkeypatch.setattr(rate_limiter, "_plan_rate_limit_applies", lambda: True)

    def test_locked_fallback_admits_exactly_the_limit(self):
        organization_id = f"race-locmem-{uuid.uuid4().hex}"
        with patch.object(rate_limiter, "RATE_LIMITS", _CONCURRENT_LIMITS):
            admitted = _race(organization_id, LIMIT * 4)

        assert admitted == LIMIT

    def test_the_race_reproduces_without_serialization(self):
        """Guards the test above: with the lock removed the same workload must
        over-admit, otherwise it proves nothing about the serialization."""

        class _NoLock:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        organization_id = f"race-unguarded-{uuid.uuid4().hex}"
        with (
            patch.object(rate_limiter, "RATE_LIMITS", _CONCURRENT_LIMITS),
            patch.object(rate_limiter, "_fallback_lock", _NoLock()),
        ):
            admitted = _race(organization_id, LIMIT * 4)

        assert admitted > LIMIT

    def test_locked_fallback_keeps_rejecting_after_the_race(self):
        organization_id = f"race-after-{uuid.uuid4().hex}"
        with patch.object(rate_limiter, "RATE_LIMITS", _CONCURRENT_LIMITS):
            _race(organization_id, LIMIT * 4)
            with pytest.raises(RateLimitExceededError, match="calls/minute"):
                check_rate_limit(organization_id, "free")

    def test_day_counter_is_incremented_rather_than_re_expired(self):
        """The old counter re-set an 86400s TTL on every call, so an active
        organization's daily window never actually reset. Only the first call
        of the day sets an expiry; the rest increment in place."""
        organization_id = f"ttl-{uuid.uuid4().hex}"
        fixed_now = datetime.datetime(2026, 6, 15, 12, 0, 0, tzinfo=datetime.UTC)
        day_key = rate_limiter._day_key(organization_id, fixed_now)
        with (
            patch.object(rate_limiter, "RATE_LIMITS", _CONCURRENT_LIMITS),
            patch.object(rate_limiter.datetime, "datetime") as mock_dt,
        ):
            mock_dt.now.return_value = fixed_now
            check_rate_limit(organization_id, "free")
            assert cache.get(day_key) == 1

            with patch.object(rate_limiter, "cache", wraps=cache) as spied:
                check_rate_limit(organization_id, "free")

        assert spied.incr.call_args_list == [((day_key,),)]
        assert not [call for call in spied.set.call_args_list if call[0][0] == day_key]
        assert cache.get(day_key) == 2

    def test_daily_quota_resets_across_utc_midnight(self):
        """An org that exhausts its daily quota before UTC midnight is
        immediately admitted on the next UTC calendar day."""
        organization_id = f"midnight-{uuid.uuid4().hex}"
        day_one = datetime.datetime(2026, 6, 15, 23, 59, 30, tzinfo=datetime.UTC)
        day_two = datetime.datetime(2026, 6, 16, 0, 0, 5, tzinfo=datetime.UTC)
        tight_limits = {"free": {"per_minute": 10, "per_day": 1}}

        with (
            patch.object(rate_limiter, "RATE_LIMITS", tight_limits),
            patch.object(rate_limiter.datetime, "datetime") as mock_dt,
        ):
            mock_dt.now.return_value = day_one
            check_rate_limit(organization_id, "free")
            with pytest.raises(RateLimitExceededError, match="1 calls/day") as exc_info:
                check_rate_limit(organization_id, "free")
            assert exc_info.value.retry_after == 30

            # Crossing UTC midnight switches to the next calendar day's key.
            mock_dt.now.return_value = day_two
            check_rate_limit(organization_id, "free")
            assert cache.get(rate_limiter._day_key(organization_id, day_two)) == 1


class TestDeploymentModePlanRateLimits:
    """Per-plan MCP call quotas apply only on Cloud deployments."""

    def test_skips_plan_rate_limits_when_ee_absent(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "ee.usage.deployment", None)
        assert rate_limiter._plan_rate_limit_applies() is False

        with patch("mcp_server.rate_limiter.cache") as mock_cache:
            _mock_windows(
                mock_cache,
                RATE_LIMITS["free"]["per_minute"],
                day_count=RATE_LIMITS["free"]["per_day"],
            )
            check_rate_limit("org-oss", "free")
            mock_cache.set.assert_not_called()
            mock_cache.incr.assert_not_called()

    @pytest.mark.requires_ee
    def test_skips_plan_rate_limits_on_self_hosted(self):
        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
            patch("mcp_server.rate_limiter.cache") as mock_cache,
        ):
            assert rate_limiter._plan_rate_limit_applies() is False
            _mock_windows(
                mock_cache,
                RATE_LIMITS["free"]["per_minute"],
                day_count=RATE_LIMITS["free"]["per_day"],
            )
            check_rate_limit("org-selfhosted", "free")
            mock_cache.set.assert_not_called()
            mock_cache.incr.assert_not_called()

    @pytest.mark.requires_ee
    def test_enforces_free_tier_limits_on_cloud(self):
        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch("mcp_server.rate_limiter.cache") as mock_cache,
        ):
            assert rate_limiter._plan_rate_limit_applies() is True
            _mock_windows(mock_cache, RATE_LIMITS["free"]["per_minute"], day_count=0)
            with pytest.raises(RateLimitExceededError, match="200 calls/minute"):
                check_rate_limit("org-cloud", "free")

            _mock_windows(mock_cache, 0, day_count=RATE_LIMITS["free"]["per_day"])
            with pytest.raises(RateLimitExceededError, match="5000 calls/day"):
                check_rate_limit("org-cloud", "free")


@pytest.mark.skipif(
    not os.environ.get("REDIS_URL"), reason="needs a Redis for the atomic path"
)
class TestRedisAtomicWindow:
    """Exercise the Lua path against a real Redis when one is available.

    The cache backend is locmem under the test settings, so the script is run
    through a directly-opened client rather than the Django cache.
    """

    @pytest.fixture
    def redis_script(self):
        import redis

        try:
            client = redis.Redis.from_url(os.environ["REDIS_URL"])
            client.ping()
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"Redis unavailable: {exc}")
        return client.register_script(rate_limiter._SLIDING_WINDOW_LUA)

    def test_script_admits_exactly_the_limit_under_concurrency(self, redis_script):
        organization_id = f"race-redis-{uuid.uuid4().hex}"
        keys = [f"mcp_rl:min:{organization_id}", f"mcp_rl:day:{organization_id}"]
        callers = LIMIT * 4
        barrier = Barrier(callers)

        def attempt(_):
            barrier.wait()
            verdict, _detail = redis_script(
                keys=keys,
                args=[time.time(), LIMIT, 10_000, 3600, uuid.uuid4().hex],
            )
            return int(verdict) == rate_limiter._ALLOWED

        with ThreadPoolExecutor(max_workers=callers) as pool:
            admitted = sum(pool.map(attempt, range(callers)))

        assert admitted == LIMIT

    def test_script_reports_the_day_limit_separately(self, redis_script):
        organization_id = f"day-redis-{uuid.uuid4().hex}"
        keys = [f"mcp_rl:min:{organization_id}", f"mcp_rl:day:{organization_id}"]

        verdict, _ = redis_script(
            keys=keys, args=[time.time(), LIMIT, 0, 3600, uuid.uuid4().hex]
        )
        assert int(verdict) == rate_limiter._DAY_EXCEEDED
