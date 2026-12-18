"""The connection cleanup after each test runs only where the test may use the database."""

import pytest

from tfc.temporal.experiments.tests.conftest import _has_db_access


def test_a_test_without_database_access_skips_the_cleanup(request):
    assert not _has_db_access(request)


@pytest.mark.django_db
def test_a_django_db_test_gets_the_cleanup(request):
    assert _has_db_access(request)


def test_a_test_with_the_db_fixture_gets_the_cleanup(db, request):
    assert _has_db_access(request)


def test_a_test_with_a_fixture_that_needs_the_db_gets_the_cleanup(
    organization, request
):
    assert _has_db_access(request)
