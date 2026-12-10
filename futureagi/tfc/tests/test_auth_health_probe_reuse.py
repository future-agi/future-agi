"""GET /health/auth/ shares one probe result across a burst of requests.

The endpoint is public and unthrottled. For a few seconds after a probe,
further requests to the same process get the same answer without running
the cache, database and token probes again.
"""

from unittest.mock import Mock, patch

import pytest
from rest_framework.test import APIClient

from tfc.views import health as health_view

URL = "/health/auth/"
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_earlier_probe():
    health_view._auth_probe_result.clear()
    yield
    health_view._auth_probe_result.clear()


def _probes(cache=True, database=True, token_crypto=True):
    """Stand-ins for the three probes, each answering the given value."""
    return {
        "cache": Mock(return_value=cache),
        "database": Mock(return_value=database),
        "token_crypto": Mock(return_value=token_crypto),
    }


def _statuses(probes, requests):
    client = APIClient()
    with patch.object(health_view, "_AUTH_STACK_PROBES", tuple(probes.items())):
        return [client.get(URL).status_code for _ in range(requests)]


def _age_the_last_probe():
    seconds = health_view._AUTH_PROBE_RESULT_SECONDS
    health_view._auth_probe_result["checked_at"] -= seconds + 1


def test_a_burst_of_requests_runs_the_probes_once():
    probes = _probes()

    assert _statuses(probes, 5) == [200] * 5
    assert [probe.call_count for probe in probes.values()] == [1, 1, 1]


def test_a_failed_probe_answers_the_burst_without_probing_again():
    probes = _probes(database=False)

    assert _statuses(probes, 5) == [503] * 5
    # The probes stop at the first failure.
    assert [probe.call_count for probe in probes.values()] == [1, 1, 0]


def test_the_probes_run_again_once_the_last_result_is_too_old():
    down = _probes(database=False)
    assert _statuses(down, 1) == [503]

    _age_the_last_probe()
    up = _probes()

    assert _statuses(up, 2) == [200, 200]
    assert [probe.call_count for probe in up.values()] == [1, 1, 1]
