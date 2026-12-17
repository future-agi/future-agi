"""Faster pytest-xdist workers. pytest.ini loads this as a plugin.

Only on an xdist worker (``config.workerinput``; a pytest a test starts
inherits the worker's env but not that), it registers:

- ``db_template``: a ``django_db_setup`` that clones a missing worker test DB
  from one migrated template instead of migrating it again;
- ``mem_trim``: freed heap returned to the OS after each module (glibc only).

Serial runs are unchanged: pytest-django's own ``django_db_setup`` is used.
"""

import os

import pytest


def _check_redis_db() -> None:
    """Fail clearly when the test Redis has no db for this worker."""
    from tfc.settings.xdist_isolation import BASE_REDIS_DBS, xdist_worker_index

    url = os.environ.get("REDIS_URL")
    index = xdist_worker_index()
    if not url or index is None or index + 2 < BASE_REDIS_DBS:
        return
    import redis

    try:
        redis.Redis.from_url(url, socket_connect_timeout=2).ping()
    except redis.ResponseError as exc:
        raise pytest.UsageError(
            f"xdist worker gw{index} needs Redis db {index + 2} ({url}): {exc}. "
            "Start the test Redis with more --databases "
            "(docker-compose.test.yml) or run fewer workers."
        ) from exc
    except redis.RedisError:
        pass  # unreachable Redis fails the tests that need it, as serially


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    if not getattr(config, "workerinput", None):
        return
    from tfc.tests import db_template, mem_trim

    # Registered after pytest-django, so its django_db_setup takes precedence.
    config.pluginmanager.register(db_template, "fi-xdist-db-template")
    if mem_trim.available():
        config.pluginmanager.register(mem_trim, "fi-xdist-mem-trim")
    _check_redis_db()
