"""``GET /api/health/trajectdb/``: what the public and what a monitor get to see.

The probes behind it are tested on a real server in
``trajectdb/tests/test_cdc_bootstrap_consistency.py``; here they are given.
"""

from unittest.mock import Mock

import pytest
from rest_framework.test import APIRequestFactory

from tracer.services.trajectdb.consistency import CdcHealth, MirrorProgress
from tracer.services.trajectdb.health import PgMirrorHealth, TrajectDbHealth
from tracer.views import trajectdb_health

pytestmark = pytest.mark.unit

SECRET = "test-internal-monitoring-secret"
UP = TrajectDbHealth(status="healthy", alive=True, ready=True, query_ok=True)
DOWN = TrajectDbHealth(
    status="unhealthy",
    alive=False,
    ready=False,
    query_ok=False,
    error_type="TrajectDbConnectionError",
)


@pytest.fixture
def ask(monkeypatch, settings):
    """``ask(store, cdc_status, bearer)`` on an empty probe cache."""
    settings.INTERNAL_API_SECRET = SECRET
    trajectdb_health._result.clear()
    store = Mock(return_value=UP)
    monkeypatch.setattr(
        trajectdb_health, "TrajectDbHealthClient", lambda: Mock(check=store)
    )

    def ask(health=UP, cdc="healthy", *, bearer=None):
        store.return_value = health
        monkeypatch.setattr(
            trajectdb_health,
            "check_cdc_health",
            lambda: CdcHealth(
                status=cdc,
                problems=(),
                mirror=PgMirrorHealth(status=cdc),
                progress=MirrorProgress(dlq_rows_total=3),
                missing_tables=("pg_model_hub_score",) if cdc == "degraded" else (),
            ),
        )
        headers = {"HTTP_AUTHORIZATION": f"Bearer {bearer}"} if bearer else {}
        request = APIRequestFactory().get("/api/health/trajectdb/", **headers)
        return trajectdb_health.TrajectDbHealthView.as_view()(request)

    ask.probes = store
    yield ask
    trajectdb_health._result.clear()


def test_the_public_gets_the_status_only(ask):
    response = ask()

    assert response.status_code == 200
    assert response.data == {"status": "healthy"}


def test_a_monitor_gets_the_checks_and_the_mirror(ask):
    response = ask(bearer=SECRET)

    assert response.status_code == 200
    assert response.data["query_ok"] is True
    assert response.data["pg_mirror"]["status"] == "healthy"
    assert response.data["cdc"]["dead_lettered_rows"] == 3


def test_a_mirror_that_is_behind_degrades_a_store_that_answers(ask):
    assert ask(cdc="degraded").data == {"status": "degraded"}


def test_an_install_without_a_mirror_is_healthy(ask):
    assert ask(cdc="disabled").data == {"status": "healthy"}


@pytest.mark.parametrize("bearer", [None, SECRET])
def test_a_store_that_does_not_answer_is_a_503(ask, bearer):
    response = ask(DOWN, bearer=bearer)

    assert response.status_code == 503
    assert response.data["health_status"] == "unhealthy"
    # Which part is down is for the monitor.
    assert ("error_type" in response.data) == (bearer is not None)


def test_a_wrong_secret_learns_nothing_more_than_the_public(ask):
    response = ask(bearer="wrong")

    assert "pg_mirror" not in (response.data or {})


def test_requests_within_a_few_seconds_share_one_probe(ask):
    for _ in range(3):
        ask()

    assert ask.probes.call_count == 1
