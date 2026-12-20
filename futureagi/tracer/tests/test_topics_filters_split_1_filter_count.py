"""E44 POST /tracer/observe/filter-count/: the filter panel's live "N / M".

The count reads through ``instant_eval_users.count_view`` (the grids' own
count query), stubbed here so nothing reaches ClickHouse. The route is added
by the WIRING step (``tracer/urls.py``).
"""

from __future__ import annotations

import pytest
from django.core.cache import cache
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services import instant_eval_rows as rows_service
from tracer.views import observe_filters

pytestmark = pytest.mark.django_db

URL = "/tracer/observe/filter-count/"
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
STATUS = {
    "column_id": "status",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["ERROR"],
        "col_type": "SYSTEM_METRIC",
    },
}
MODEL = {
    "column_id": "model",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["gpt-4o"],
        "col_type": "SYSTEM_METRIC",
    },
}
TOTAL = 184_230
MATCHED = 1_204


class Counter:
    """count_view as the grids answer it: every row with no filter beyond
    the window, fewer with one."""

    def __init__(self, error=None, lower_bound=False):
        self.calls = []
        self.error = error
        self.lower_bound = lower_bound

    def __call__(self, project_id, unit, filters, **_):
        self.calls.append((project_id, unit, [dict(f) for f in filters]))
        if self.error is not None:
            raise self.error
        rows = TOTAL if len(filters) == 1 else MATCHED
        return rows_service.Population(rows, self.lower_bound, None, None, filters)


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


def _post(client, project, **body):
    return client.post(
        URL,
        {
            "project_id": str(project.id),
            "unit": "sessions",
            "start": START,
            "end": END,
            **body,
        },
        format="json",
    )


def test_counts_the_filtered_rows_of_the_rows_in_the_range(
    auth_client, observe_project, counter
):
    response = _post(auth_client, observe_project, filters=[STATUS])
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "matched": MATCHED,
        "total": TOTAL,
        "lower_bound": False,
    }
    # The total reads the window alone; the matched count reads the filters
    # with the window appended last.
    (_, total_unit, total_filters), (_, unit, filters) = counter.calls
    assert (total_unit, unit) == ("sessions", "sessions")
    assert total_filters == [WINDOW]
    assert filters[-1] == WINDOW
    assert [f["column_id"] for f in filters[:-1]] == ["status"]
    assert filters[0]["filter_config"]["filter_value"] == ["ERROR"]


def test_no_filters_count_once(auth_client, observe_project, counter):
    response = _post(auth_client, observe_project, filters=[])
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["matched"] == result["total"] == TOTAL
    assert len(counter.calls) == 1


def test_a_window_in_the_filters_is_replaced_by_start_and_end(
    auth_client, observe_project, counter
):
    other_window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["2025-01-01T00:00:00Z", "2025-02-01T00:00:00Z"],
        },
    }
    response = _post(auth_client, observe_project, filters=[other_window, STATUS])
    assert response.status_code == status.HTTP_200_OK
    _, _, filters = counter.calls[-1]
    windows = [f for f in filters if f["column_id"] == "created_at"]
    assert windows == [WINDOW]


def test_a_range_that_ends_before_it_starts_is_refused(
    auth_client, observe_project, counter
):
    response = _post(auth_client, observe_project, start=END, end=START)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "ends before it starts" in response.content.decode()
    assert counter.calls == []


def test_a_range_over_a_year_is_refused(auth_client, observe_project, counter):
    response = _post(
        auth_client, observe_project, start="2024-01-01T00:00:00Z", end=END
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert counter.calls == []


def test_filters_the_server_cant_count_say_so(
    auth_client, observe_project, monkeypatch
):
    fake = Counter(error=rows_service.PopulationUnavailable("Can't count these."))
    monkeypatch.setattr(observe_filters.users_service, "count_view", fake)
    response = _post(auth_client, observe_project, filters=[STATUS])
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "population_unavailable"


def test_a_failed_read_asks_to_retry(auth_client, observe_project, monkeypatch):
    fake = Counter(error=RuntimeError("clickhouse down"))
    monkeypatch.setattr(observe_filters.users_service, "count_view", fake)
    response = _post(auth_client, observe_project, filters=[STATUS])
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "Please retry" in response.content.decode()


def test_another_organizations_project_is_not_found(auth_client, user, counter):
    organization = Organization.objects.create(name="Filter count other org")
    workspace = Workspace.no_workspace_objects.create(
        name="Filter count other workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    other = Project.no_workspace_objects.create(
        name="Filter count other project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    response = _post(auth_client, other, filters=[STATUS])
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert counter.calls == []


def test_the_total_is_read_once_per_window(auth_client, observe_project, counter):
    first = _post(auth_client, observe_project, filters=[STATUS])
    assert first.status_code == status.HTTP_200_OK
    assert len(counter.calls) == 2
    # Another filter in the same window: only its matched count is read.
    second = _post(auth_client, observe_project, filters=[MODEL])
    assert second.status_code == status.HTTP_200_OK
    assert len(counter.calls) == 3
    _, _, filters = counter.calls[-1]
    assert [f["column_id"] for f in filters] == ["model", "created_at"]
    assert second.json()["result"]["total"] == TOTAL
    # The same filters again: both counts come from the cache.
    third = _post(auth_client, observe_project, filters=[MODEL])
    assert third.status_code == status.HTTP_200_OK
    assert len(counter.calls) == 3


def test_a_lower_bound_is_said_and_not_kept(auth_client, observe_project, monkeypatch):
    fake = Counter(lower_bound=True)
    monkeypatch.setattr(observe_filters.users_service, "count_view", fake)
    response = _post(auth_client, observe_project, unit="users", filters=[])
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["lower_bound"] is True
    _post(auth_client, observe_project, unit="users", filters=[])
    assert len(fake.calls) == 2


def test_a_users_count_refuses_a_field_the_users_list_cant_filter(
    auth_client, observe_project, counter
):
    dataset = {
        "column_id": "dataset",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": ["golden"],
            "col_type": "SYSTEM_METRIC",
        },
    }
    response = _post(auth_client, observe_project, unit="users", filters=[dataset])
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert counter.calls == []
