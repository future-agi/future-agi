"""Unit tests for the multi-process LocMemCache startup warning."""

from unittest.mock import MagicMock

import pytest

from tfc.utils.cache_startup import LOCMEM_BACKEND, check_default_cache_setting

_LOCMEM_CACHES = {
    "default": {
        "BACKEND": LOCMEM_BACKEND,
        "LOCATION": "futureagi-local-cache",
    }
}
_REDIS_CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": "redis://localhost:6379/1",
    }
}


@pytest.mark.parametrize(
    ("env", "cloud", "expected_reason"),
    [
        ({}, "us", "CLOUD_DEPLOYMENT=us"),
        ({"SERVICE_TYPE": "backend"}, "eu", "CLOUD_DEPLOYMENT=eu"),
        ({"GRANIAN_WORKERS": "4"}, "", "GRANIAN_WORKERS=4"),
        ({"SERVICE_TYPE": "backend", "GRANIAN_WORKERS": "2"}, "", "GRANIAN_WORKERS=2"),
        ({"SERVICE_TYPE": "worker"}, "", "SERVICE_TYPE=worker"),
        ({"SERVICE_TYPE": "beat"}, "", "SERVICE_TYPE=beat"),
        ({"SERVICE_TYPE": "temporal-worker"}, "", "SERVICE_TYPE=temporal-worker"),
    ],
)
def test_locmem_multiprocess_logs_one_actionable_warning(env, cloud, expected_reason):
    logger = MagicMock()
    ok = check_default_cache_setting(_LOCMEM_CACHES, cloud, logger, env=env)
    assert ok is False
    assert logger.warning.call_count == 1
    args, kwargs = logger.warning.call_args
    assert args[0] == "default_cache_locmem_multiprocess"
    assert kwargs["reason"] == expected_reason
    detail = kwargs["detail"]
    assert "prompt run results" in detail
    assert "rate limits" in detail
    assert "OAuth" in detail
    assert "DJANGO_CACHE_BACKEND" in detail


@pytest.mark.parametrize(
    ("caches", "env", "cloud"),
    [
        (_LOCMEM_CACHES, {}, ""),
        (_LOCMEM_CACHES, {"SERVICE_TYPE": "backend", "GRANIAN_WORKERS": "1"}, ""),
        (_LOCMEM_CACHES, {"SERVICE_TYPE": "bootstrap"}, "us"),
        (_LOCMEM_CACHES, {"SERVICE_TYPE": "migrate"}, "us"),
        (_REDIS_CACHES, {"GRANIAN_WORKERS": "4"}, "us"),
        (_REDIS_CACHES, {"SERVICE_TYPE": "worker"}, ""),
        (_REDIS_CACHES, {"SERVICE_TYPE": "temporal-worker"}, "eu"),
    ],
)
def test_single_process_redis_or_oneshot_logs_nothing(caches, env, cloud):
    logger = MagicMock()
    ok = check_default_cache_setting(caches, cloud, logger, env=env)
    assert ok is True
    logger.warning.assert_not_called()
