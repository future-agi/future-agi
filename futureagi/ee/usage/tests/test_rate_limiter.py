"""
Rate limiter tests — Redis sliding window, plan-aware.
"""

from unittest.mock import MagicMock, patch

import pytest

from ee.usage.services.rate_limiter import RateLimiter


@pytest.mark.unit
class TestRateLimiter:
    def test_unlimited_always_allowed(self):
        with patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent:
            mock_ent.get_limit.return_value = -1
            result = RateLimiter.check("org-1", "api")
            assert result.allowed is True

    def test_zero_limit_always_allowed(self):
        with patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent:
            mock_ent.get_limit.return_value = 0
            result = RateLimiter.check("org-1", "api")
            assert result.allowed is True

    def test_under_limit_allowed(self):
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_request_redis") as mock_redis,
        ):
            mock_ent.get_limit.return_value = 100
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.incr.return_value = 50
            result = RateLimiter.check("org-1", "api")
            assert result.allowed is True
            assert result.current == 50

    def test_over_limit_denied(self):
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_request_redis") as mock_redis,
        ):
            mock_ent.get_limit.return_value = 100
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.incr.return_value = 101
            result = RateLimiter.check("org-1", "api")
            assert result.allowed is False
            assert result.current == 101
            assert result.limit == 100
            assert "Rate limit exceeded" in result.reason

    def test_denied_has_retry_after(self):
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_request_redis") as mock_redis,
        ):
            mock_ent.get_limit.return_value = 100
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.incr.return_value = 150
            result = RateLimiter.check("org-1", "api")
            assert result.retry_after > 0
            assert result.retry_after <= 60

    def test_unknown_limit_type_allowed(self):
        result = RateLimiter.check("org-1", "unknown_type")
        assert result.allowed is True

    def test_redis_failure_fails_open(self):
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_request_redis") as mock_redis,
        ):
            mock_ent.get_limit.return_value = 100
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.incr.side_effect = ConnectionError("Redis down")
            result = RateLimiter.check("org-1", "api")
            assert result.allowed is True  # fail open
            mock_redis.assert_called_once()
            mock_r.incr.assert_called_once()

    def test_redis_failure_fails_open_when_overlay_patches_get_redis(self):
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_redis") as mock_redis,
        ):
            mock_ent.get_limit.return_value = 100
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.incr.side_effect = ConnectionError("Redis down")
            result = RateLimiter.check("org-1", "api")
            assert result.allowed is True  # fail open
            mock_redis.assert_called_once()
            mock_r.incr.assert_called_once()

    def test_ingestion_rate_limit(self):
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_request_redis") as mock_redis,
        ):
            mock_ent.get_limit.return_value = 5000
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.incr.return_value = 5001
            result = RateLimiter.check("org-1", "ingestion")
            assert result.allowed is False
            assert result.limit == 5000

    def test_sets_ttl_on_first_request(self):
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_request_redis") as mock_redis,
        ):
            mock_ent.get_limit.return_value = 100
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.incr.return_value = 1  # first request
            RateLimiter.check("org-1", "api")
            mock_r.expire.assert_called_once()

    def test_epoch_start_uses_entitlement_with_fallback_and_hourly_ttl(self):
        from datetime import UTC, datetime

        fixed_now = datetime(2026, 12, 10, 14, 45, 0, tzinfo=UTC)
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_request_redis") as mock_redis,
            patch("ee.usage.services.rate_limiter.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = fixed_now
            mock_ent.get_entitlement.return_value = None
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.incr.return_value = 1

            res = RateLimiter.check(
                "org-1", "epoch_start", consume=True, fallback_limit=30
            )

        assert res.allowed is True
        assert res.limit == 30
        assert res.current == 1
        mock_ent.get_entitlement.assert_called_once_with(
            "org-1", "epoch_start_rate_per_hour"
        )
        mock_r.incr.assert_called_once_with("rl:org-1:epoch_start:2026121014")
        mock_r.expire.assert_called_once_with("rl:org-1:epoch_start:2026121014", 7200)

    def test_epoch_start_peek_does_not_increment_and_computes_retry_after(self):
        from datetime import UTC, datetime

        fixed_now = datetime(2026, 12, 10, 14, 50, 0, tzinfo=UTC)
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_request_redis") as mock_redis,
            patch("ee.usage.services.rate_limiter.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = fixed_now
            mock_ent.get_entitlement.return_value = 3
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.get.return_value = "3"

            res = RateLimiter.check(
                "org-1", "epoch_start", consume=False, fallback_limit=30
            )

        assert res.allowed is False
        assert res.limit == 3
        assert res.current == 3
        assert res.retry_after == 600
        mock_r.incr.assert_not_called()
        mock_r.expire.assert_not_called()

    def test_epoch_start_zero_limit_denies_without_redis(self):
        with (
            patch("ee.usage.services.rate_limiter.Entitlements") as mock_ent,
            patch("ee.usage.services.rate_limiter.get_request_redis") as mock_redis,
        ):
            mock_ent.get_entitlement.return_value = 0
            res = RateLimiter.check(
                "org-1", "epoch_start", consume=True, fallback_limit=30
            )

        assert res.allowed is False
        assert res.limit == 0
        assert res.retry_after >= 1
        mock_redis.assert_not_called()
