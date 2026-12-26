"""The savings of the response cache are what the cached answers had cost.

They were the average cost of all other requests times the hits. An organization whose
long questions are never cached read many times what the cache had saved it.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from agentcc.models import AgentccRequestLog, AgentccRequestMetricBucket
from agentcc.services.analytics import get_cache_savings

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
START = NOW - timedelta(days=7)
SMALL = {"input_tokens": 10, "output_tokens": 5}
LARGE = {"input_tokens": 90_000, "output_tokens": 4_000}
NO_AVERAGE = {"averaged_hits": 0}

pytestmark = pytest.mark.django_db


@pytest.fixture
def org(user):
    return user.organization


def _log(org, count=1, **fields):
    for _ in range(count):
        AgentccRequestLog.no_workspace_objects.create(
            **{
                "organization": org,
                "request_id": f"req-{uuid.uuid4().hex[:12]}",
                "model": "small-model",
                "provider": "openai",
                "status_code": 200,
                "cost": Decimal("0"),
                "started_at": NOW - timedelta(hours=1),
                **fields,
            }
        )


def _hits(org, count=1, **fields):
    _log(org, count, cache_hit=True, metadata={"cost_source": "cache_hit"}, **fields)


def _savings(org):
    return get_cache_savings(
        AgentccRequestLog.no_workspace_objects.filter(organization=org),
        START,
        NOW,
        metric_buckets=AgentccRequestMetricBucket.no_workspace_objects.filter(
            organization=org
        ),
    )["cache_savings"]


def test_dear_requests_that_are_never_cached_do_not_count(org):
    _log(org, cost="0.000100", **SMALL)
    _log(org, 5, cost="2.000000", **LARGE)
    _log(org, model="dear-model", cost="0.900000", **SMALL)
    _hits(org, 20, **SMALL)

    assert _savings(org) == {
        "value": "0.002000",
        "hits": 20,
        "uncounted_hits": 0,
        **NO_AVERAGE,
    }


def test_each_answer_counts_with_its_own_cost(org):
    _log(org, cost="0.000100", **SMALL)
    _log(org, cost="0.000300", **SMALL)  # the same size, twice paid: their average
    _log(org, model="dear-model", cost="0.500000", **LARGE)
    _hits(org, 3, **SMALL)
    _hits(org, 2, model="dear-model", **LARGE)

    assert _savings(org) == {
        "value": "1.000600",
        "hits": 5,
        "uncounted_hits": 0,
        "averaged_hits": 3,
    }


@pytest.mark.parametrize(
    "paid",
    [
        None,
        {"cost": "0.1", "started_at": START - timedelta(minutes=1)},
        {"cost": "0", "metadata": {"cost_source": "unpriced"}},
        {"cost": "0", "is_error": True, "status_code": 500},
        {"cost": "0.1", "model": "other-model"},
    ],
    ids=["none", "before the period", "without a price", "failed", "other model"],
)
def test_a_hit_without_a_paid_request_is_not_guessed(org, paid):
    if paid:
        _log(org, **{**SMALL, **paid})
    _hits(org, 2, **SMALL)
    assert _savings(org) == {
        "value": None,
        "hits": 2,
        "uncounted_hits": 2,
        **NO_AVERAGE,
    }

    _log(org, cost="0.250000", **LARGE)
    _hits(org, **LARGE)
    assert _savings(org) == {
        "value": "0.250000",
        "hits": 3,
        "uncounted_hits": 2,
        **NO_AVERAGE,
    }


def test_what_a_check_withheld_was_paid_for(org):
    refused = {"is_error": True, "status_code": 403}
    _log(org, cost="0.010000", **refused, **SMALL)
    _hits(org, 2, **refused, **SMALL)

    assert _savings(org) == {
        "value": "0.020000",
        "hits": 2,
        "uncounted_hits": 0,
        **NO_AVERAGE,
    }


def test_hits_whose_log_is_not_stored_are_counted_and_not_guessed(org):
    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=org,
        bucket_start=NOW - timedelta(hours=1),
        model="small-model",
        provider="openai",
        request_count=9,
        cache_hit_count=4,
        cost=Decimal("3"),
    )
    assert _savings(org) == {
        "value": None,
        "hits": 4,
        "uncounted_hits": 4,
        **NO_AVERAGE,
    }


def test_a_free_model_and_an_answer_without_tokens(org):
    _log(org, model="own-model", cost="0", **SMALL)
    _hits(org, model="own-model", **SMALL)
    assert _savings(org) == {
        "value": "0.000000",
        "hits": 1,
        "uncounted_hits": 0,
        **NO_AVERAGE,
    }

    _log(org, model="image-model", cost="0.04")
    _hits(org, model="image-model")
    assert _savings(org) == {
        "value": "0.000000",
        "hits": 2,
        "uncounted_hits": 1,
        **NO_AVERAGE,
    }


def test_the_overview_answers_it_alone_and_only_when_asked(org, auth_client):
    _log(org, cost="0.100000", **SMALL)
    _hits(org, **SMALL)
    period = {"start": START.isoformat(), "end": NOW.isoformat()}

    def read(**asked):
        answer = auth_client.get("/agentcc/analytics/overview/", {**period, **asked})
        assert answer.status_code == 200, answer.content
        return answer.json()["result"]

    asked = read(cache_savings="true")
    # Nothing of the overview is worked out a second time.
    assert set(asked) == {"cache_savings", "period_start", "period_end"}
    assert asked["cache_savings"] == {
        "value": "0.100000",
        "hits": 1,
        "uncounted_hits": 0,
        "averaged_hits": 0,
    }
    assert "cache_savings" not in read()
    assert "cache_savings" not in read(cache_savings="false")


def test_no_hits_save_nothing(org):
    _log(org, cost="0.1", **SMALL)
    assert _savings(org) == {
        "value": "0.000000",
        "hits": 0,
        "uncounted_hits": 0,
        **NO_AVERAGE,
    }


def test_what_was_paid_twice_at_one_cost_is_no_average(org):
    _log(org, 2, cost="0.000100", **SMALL)
    _hits(org, 2, **SMALL)
    # Two costs of a size without a hit do not make the figure an average either.
    _log(org, cost="0.1", **LARGE)
    _log(org, cost="0.2", **LARGE)

    assert _savings(org) == {
        "value": "0.000200",
        "hits": 2,
        "uncounted_hits": 0,
        **NO_AVERAGE,
    }
