"""E45 POST /tracer/observe/filter-value-counts/: the value picker's counts.

Each value is counted as the only filter, with the grids' own count query
(``instant_eval_users.count_view``, stubbed here). The route is added by the
WIRING step (``tracer/urls.py``).
"""

from __future__ import annotations

import pytest
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status

from tracer.services import instant_eval_rows as rows_service
from tracer.views import observe_filters

pytestmark = pytest.mark.django_db

URL = "/tracer/observe/filter-value-counts/"
START = "2026-10-01T00:00:00Z"
END = "2026-10-15T00:00:00Z"
WINDOW = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [START, END],
    },
}
ROWS = {"gpt-4o": 312, "gpt-4o-mini": 1240, "claude": 7}


class Counter:
    """count_view answering with each value's rows."""

    def __init__(self, error_at=None, error=None):
        self.calls = []
        self.error_at = error_at
        self.error = error

    def __call__(self, project_id, unit, filters, **_):
        self.calls.append((unit, [dict(f) for f in filters]))
        if self.error_at is not None and len(self.calls) - 1 >= self.error_at:
            raise self.error
        item = filters[-1]
        value = item["filter_config"]["filter_value"]
        value = value[0] if isinstance(value, list) else value
        return rows_service.Population(ROWS.get(str(value), 0), False, None, None, [])


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def counter(monkeypatch):
    fake = Counter()
    monkeypatch.setattr(observe_filters.users_service, "count_view", fake)
    return fake


def _post(client, project, prop, values, **body):
    return client.post(
        URL,
        {
            "project_id": str(project.id),
            "unit": "sessions",
            "property": prop,
            "values": values,
            "start": START,
            "end": END,
            **body,
        },
        format="json",
    )


def test_counts_each_value_as_the_only_filter(auth_client, observe_project, counter):
    response = _post(
        auth_client,
        observe_project,
        {"column_id": "model", "type": "string"},
        ["gpt-4o", "gpt-4o-mini"],
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {"counts": {"gpt-4o": 312, "gpt-4o-mini": 1240}}
    unit, filters = counter.calls[0]
    assert unit == "sessions"
    assert filters[0] == WINDOW
    assert filters[1]["column_id"] == "model"
    assert filters[1]["filter_config"]["filter_op"] == "in"
    assert filters[1]["filter_config"]["filter_value"] == ["gpt-4o"]
    assert filters[1]["filter_config"]["col_type"] == "SYSTEM_METRIC"


def test_an_attribute_key_reads_the_span_attribute(
    auth_client, observe_project, counter
):
    response = _post(
        auth_client,
        observe_project,
        {"attribute_key": "customer.plan", "type": "string"},
        ["business"],
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    _, filters = counter.calls[0]
    assert filters[1]["column_id"] == "customer.plan"
    assert filters[1]["filter_config"]["col_type"] == "SPAN_ATTRIBUTE"


def test_the_panels_own_operator_and_type_are_kept(
    auth_client, observe_project, counter
):
    response = _post(
        auth_client,
        observe_project,
        {
            "column_id": "status",
            "type": "categorical",
            "col_type": "SYSTEM_METRIC",
            "filter_type": "categorical",
            "filter_op": "equals",
        },
        ["ERROR"],
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    _, filters = counter.calls[0]
    config = filters[1]["filter_config"]
    assert config["filter_op"] == "equals"
    assert config["filter_type"] == "categorical"
    # A one-value equals sends the value itself, not a list.
    assert config["filter_value"] == "ERROR"


def test_more_than_a_hundred_values_are_refused(auth_client, observe_project, counter):
    response = _post(
        auth_client,
        observe_project,
        {"column_id": "model"},
        [f"model-{i}" for i in range(101)],
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert counter.calls == []


@pytest.mark.parametrize(
    "prop",
    [
        {"column_id": "model", "attribute_key": "customer.plan"},
        {"type": "string"},
        {"column_id": "", "attribute_key": ""},
    ],
)
def test_a_property_needs_exactly_one_identity(
    auth_client, observe_project, counter, prop
):
    response = _post(auth_client, observe_project, prop, ["x"])
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert counter.calls == []


@override_settings(OBSERVE_VALUE_COUNT_BUDGET_MS=0)
def test_values_past_the_time_budget_are_left_out(
    auth_client, observe_project, counter
):
    response = _post(
        auth_client,
        observe_project,
        {"column_id": "model"},
        ["gpt-4o", "gpt-4o-mini", "claude"],
    )
    assert response.status_code == status.HTTP_200_OK
    # The first value is always counted; the budget is spent after it.
    assert response.json()["result"]["counts"] == {"gpt-4o": 312}
    assert len(counter.calls) == 1


def test_a_value_counted_before_comes_from_the_cache(
    auth_client, observe_project, counter
):
    prop = {"column_id": "model"}
    _post(auth_client, observe_project, prop, ["gpt-4o"])
    assert len(counter.calls) == 1
    response = _post(auth_client, observe_project, prop, ["gpt-4o", "claude"])
    assert response.json()["result"]["counts"] == {"gpt-4o": 312, "claude": 7}
    # Only the new value is read.
    assert len(counter.calls) == 2
    assert counter.calls[-1][1][1]["filter_config"]["filter_value"] == ["claude"]


def test_a_count_that_did_not_finish_is_left_out(
    auth_client, observe_project, monkeypatch
):
    # A Users count can run out of time: its total is then a lower bound, 0
    # included, which the response would show as "no rows match".
    unfinished = {"gold": 0, "silver": 37}

    def count_view(project_id, unit, filters, **_):
        [value] = filters[-1]["filter_config"]["filter_value"]
        if value in unfinished:
            return rows_service.Population(unfinished[value], True, None, None, [])
        return rows_service.Population(5, False, None, None, [])

    monkeypatch.setattr(observe_filters.users_service, "count_view", count_view)
    prop = {"attribute_key": "customer.tier", "type": "string"}
    values = ["gold", "silver", "bronze"]

    response = _post(auth_client, observe_project, prop, values, unit="users")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {"counts": {"bronze": 5}}

    # Asking again carries on: a value is shown once its count is exact.
    del unfinished["gold"]
    response = _post(auth_client, observe_project, prop, values, unit="users")
    assert response.json()["result"] == {"counts": {"gold": 5, "bronze": 5}}


def test_values_the_server_cant_count_say_so(auth_client, observe_project, monkeypatch):
    fake = Counter(
        error_at=0, error=rows_service.PopulationUnavailable("Can't count these.")
    )
    monkeypatch.setattr(observe_filters.users_service, "count_view", fake)
    response = _post(auth_client, observe_project, {"column_id": "model"}, ["gpt-4o"])
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "population_unavailable"


def test_a_later_value_that_cant_be_counted_keeps_the_ones_before(
    auth_client, observe_project, monkeypatch
):
    fake = Counter(
        error_at=1, error=rows_service.PopulationUnavailable("Can't count these.")
    )
    monkeypatch.setattr(observe_filters.users_service, "count_view", fake)
    response = _post(
        auth_client, observe_project, {"column_id": "model"}, ["gpt-4o", "claude"]
    )
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["counts"] == {"gpt-4o": 312}


def test_a_number_that_isnt_one_is_not_counted(auth_client, observe_project, counter):
    response = _post(
        auth_client,
        observe_project,
        {"column_id": "total_cost", "type": "number"},
        ["not a number"],
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "can't be counted" in response.content.decode()
    assert counter.calls == []
