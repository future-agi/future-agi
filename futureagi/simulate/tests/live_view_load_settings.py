"""Test-only Django settings for multi-worker ASGI Live View load runs (LV-Q4)."""

import os

from tfc.settings.test import *  # noqa: F403

_redis_url = os.environ["REDIS_URL"]
_redis_prefix = os.environ["LIVE_VIEW_LOAD_REDIS_PREFIX"]
_pg_db = os.environ["LIVE_VIEW_LOAD_PG_DB"]

# Production routes ASGI traffic through PgBouncer; use Django 5.1's built-in
# psycopg_pool locally so direct PostgreSQL requests reuse pooled connections
# instead of forking a new backend process per ASGI coroutine task.
DATABASES["default"]["NAME"] = _pg_db  # noqa: F405
DATABASES["default"]["CONN_MAX_AGE"] = 0  # noqa: F405
DATABASES["default"]["OPTIONS"] = {  # noqa: F405
    **DATABASES["default"].get("OPTIONS", {}),  # noqa: F405
    "pool": {"min_size": 2, "max_size": 6, "timeout": 10},
}
DATABASES["default_direct"]["NAME"] = _pg_db  # noqa: F405
DATABASES["default_direct"]["CONN_MAX_AGE"] = 0  # noqa: F405
DATABASES["default_direct"]["OPTIONS"] = {  # noqa: F405
    **DATABASES["default_direct"].get("OPTIONS", {}),  # noqa: F405
    "pool": {"min_size": 0, "max_size": 2, "timeout": 10},
}

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [_redis_url],
            "prefix": _redis_prefix,
            "expiry": 300,
            "capacity": 2500,
        },
    }
}

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": _redis_url,
        "KEY_PREFIX": _redis_prefix,
        "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
    }
}

SIMULATE_LIVE_VIEW_ENABLED = True
SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
LIVE_VIEW_WS_BATCH_PUBLISH_ENABLED = True
SOCKET_MEMBERSHIP_REVALIDATE_SECONDS = 300
STARTUP_SCHEMA_GUARD_ENABLED = False
EMBEDDED_TEMPORAL_WORKER_ENABLED = False
