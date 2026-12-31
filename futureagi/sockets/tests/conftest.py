"""Shared pytest fixtures for sockets unit tests."""

from __future__ import annotations

import pytest

_DB_FIXTURES = frozenset(
    {"db", "transactional_db", "django_db_reset_sequences", "django_db_setup"}
)


def _uses_django_db(request: pytest.FixtureRequest) -> bool:
    if request.node.get_closest_marker("django_db") is not None:
        return True
    if _DB_FIXTURES.intersection(request.fixturenames):
        return True
    cls = getattr(request, "cls", None)
    if cls is None:
        return False
    try:
        from django.test import SimpleTestCase
    except ImportError:
        return False
    return issubclass(cls, SimpleTestCase)


@pytest.fixture(autouse=True)
def bypass_channels_db_cleanup_for_non_db_socket_tests(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep non-``django_db`` socket unit tests isolated from stale worker threads.

    An earlier async ``django_db`` test on the same pytest worker can leave an
    open Django connection on ``asgiref.sync.SyncToAsync.single_thread_executor``.
    When a later non-DB socket unit test awaits any ``@database_sync_to_async``
    helper (such as ``check_socket_org_2fa``), Channels calls
    ``channels.db.close_old_connections()`` before entering the wrapped function,
    which triggers ``conn.get_autocommit()`` -> ``ensure_connection()`` and fails
    under pytest-django's DB blocker even though the wrapped function never
    touches the database.

    Skipping only ``channels.db.close_old_connections`` for non-DB tests keeps
    pytest-django's DB blocker armed (any real ORM query still fails loudly)
    while leaving all ``django_db`` tests completely untouched.
    """
    if _uses_django_db(request):
        return
    try:
        import channels.db
    except ImportError:
        return
    if hasattr(channels.db, "close_old_connections"):
        monkeypatch.setattr(
            channels.db, "close_old_connections", lambda **_kwargs: None
        )
