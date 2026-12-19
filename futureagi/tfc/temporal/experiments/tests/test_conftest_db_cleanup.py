"""The connection cleanup after each test runs only where the test may use the database."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from tfc.temporal.experiments.tests import conftest
from tfc.temporal.experiments.tests.conftest import _has_db_access


def test_a_test_without_database_access_skips_the_cleanup(request):
    assert not _has_db_access(request)


@pytest.mark.django_db
def test_a_django_db_test_gets_the_cleanup(request):
    assert _has_db_access(request)


def test_a_test_with_the_db_fixture_gets_the_cleanup(db, request):
    assert _has_db_access(request)


def test_a_test_with_the_transactional_db_fixture_gets_the_cleanup(
    transactional_db, request
):
    assert _has_db_access(request)


def test_a_test_with_a_fixture_that_needs_the_db_gets_the_cleanup(
    organization, request
):
    assert _has_db_access(request)


def _teardown_events(monkeypatch, *, marker=None, fixturenames=()):
    """Run cleanup_db_connections through its setup and teardown for a test
    shaped by ``marker`` and ``fixturenames``, and return what it did."""
    events = []

    class Blocker:
        @contextmanager
        def unblock(self):
            events.append("unblock")
            yield
            events.append("block")

    monkeypatch.setattr(
        conftest, "close_old_connections", lambda: events.append("close")
    )
    request = SimpleNamespace(
        node=SimpleNamespace(get_closest_marker=lambda name: marker),
        fixturenames=list(fixturenames),
    )
    fixture = conftest.cleanup_db_connections
    # pytest 8.4+ wraps fixture functions; older releases expose the function.
    wrapped = getattr(fixture, "_get_wrapped_function", None)
    function = wrapped() if wrapped else fixture.__pytest_wrapped__.obj
    steps = function(request, Blocker())
    next(steps)
    assert events == []
    with pytest.raises(StopIteration):
        next(steps)
    return events


def test_teardown_leaves_connections_alone_without_database_access(monkeypatch):
    assert _teardown_events(monkeypatch, fixturenames=["request"]) == []


@pytest.mark.parametrize(
    ("marker", "fixturenames"),
    [
        pytest.param(pytest.mark.django_db.mark, ["request"], id="django_db-mark"),
        pytest.param(None, ["db"], id="db"),
        pytest.param(None, ["transactional_db"], id="transactional_db"),
        pytest.param(None, ["organization", "db"], id="fixture-needing-db"),
    ],
)
def test_teardown_closes_connections_with_the_blocker_lifted(
    monkeypatch, marker, fixturenames
):
    assert _teardown_events(monkeypatch, marker=marker, fixturenames=fixturenames) == [
        "unblock",
        "close",
        "block",
    ]
