"""A before/after report keeps the two groups it compares.

A change explanation's Report starts a report on the days before and after
the change and names them as two groups (``scope.compare``): the days after
("Prompt v2.4") and the days before ("earlier versions"). The report and its
runs keep them with their scope, so the report page can show each
category's share in either group.

Run again and Edit send the scope without its groups: the saved ones are kept
when they still apply (a split while the project sees its version, date
groups only on days that cover both), and dropped otherwise.
"""

import copy
from datetime import UTC, datetime

import pytest
from rest_framework import status

from tracer.models.insights import InsightConfig, InsightRun
from tracer.services import insights_split
from tracer.services.insights_compare import keep_compare
from tracer.tests.test_insights_api import RUNS, new_run_body, population
from tracer.tests.test_insights_api import insight_enabled as insight_enabled
from tracer.tests.test_insights_scope import scope_view as scope_view

CONFIGS = "/tracer/insights/configs/"
AFTER = ["2026-11-24T22:00:00Z", "2026-12-02T00:00:00Z"]
BEFORE = ["2026-11-18T00:00:00Z", "2026-11-24T22:00:00Z"]
# A change explanation's report runs on the union of its groups' days.
BOTH = [BEFORE[0], AFTER[1]]
COMPARE = {
    "a": {"label": "Prompt v2.4", "window": AFTER},
    "b": {"label": "earlier versions", "window": BEFORE},
}
# The groups as they are saved.
KEPT = {
    "a": {
        "label": "Prompt v2.4",
        "window": ["2026-11-24T22:00:00+00:00", "2026-12-02T00:00:00+00:00"],
    },
    "b": {
        "label": "earlier versions",
        "window": ["2026-11-18T00:00:00+00:00", "2026-11-24T22:00:00+00:00"],
    },
}
BOTH_DAYS = (datetime(2026, 11, 18, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC))
SPLIT = {
    "a": {"label": "Prompt v2.4"},
    "b": {"label": "earlier versions"},
    "split": {
        "lane": "prompt",
        "value": "00000000-0000-4000-8000-0000000000a4",
        "window": list(KEPT["a"]["window"]),
    },
}


def _body(project, compare):
    body = new_run_body(project)
    body["scope"] = {**body["scope"], "compare": compare}
    return body


def _dates(window):
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": window,
        },
    }


def _saved(auth_client, project, body):
    """A saved report whose first run is done, so the next one starts anew."""
    response = auth_client.post(RUNS, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    InsightRun.objects.filter(id=result["run_id"]).update(status="completed")
    return result


def _run_again(auth_client, project, first, **body):
    response = auth_client.post(
        RUNS,
        {"project_id": str(project.id), "config_id": first["config_id"], **body},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["run_id"] != first["run_id"]
    return (
        InsightRun.objects.get(id=result["run_id"]),
        InsightConfig.objects.get(id=first["config_id"]),
    )


@pytest.mark.django_db
def test_a_before_after_report_keeps_its_two_groups(auth_client, observe_project):
    response = auth_client.post(RUNS, _body(observe_project, COMPARE), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert InsightConfig.objects.get(id=result["config_id"]).scope["compare"] == KEPT
    assert InsightRun.objects.get(id=result["run_id"]).scope["compare"] == KEPT
    # The report page reads them with the run.
    detail = auth_client.get(f"{RUNS}{result['run_id']}/").json()["result"]
    assert detail["scope"]["compare"] == KEPT


@pytest.mark.django_db
@pytest.mark.parametrize(
    "compare, said",
    [
        (
            {**COMPARE, "a": {"label": "Prompt v2.4", "window": AFTER[::-1]}},
            "end before they start",
        ),
        (
            {**COMPARE, "b": {"label": "earlier", "window": ["soon", "later"]}},
            "ISO times",
        ),
        ({"a": COMPARE["a"]}, "required"),
    ],
)
def test_groups_that_cannot_be_read_are_refused(
    auth_client, observe_project, compare, said
):
    response = auth_client.post(RUNS, _body(observe_project, compare), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert said in response.content.decode()
    assert not InsightConfig.objects.filter(project=observe_project).exists()


@pytest.mark.django_db
def test_a_report_without_groups_keeps_none(auth_client, observe_project):
    response = auth_client.post(RUNS, new_run_body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    run = InsightRun.objects.get(id=response.json()["result"]["run_id"])
    assert "compare" not in run.scope


@pytest.mark.django_db
def test_run_again_on_the_same_days_keeps_the_two_groups(
    auth_client, observe_project, scope_view
):
    first = _saved(auth_client, observe_project, _body(observe_project, COMPARE))
    # What Run again sends: the saved filters with the Custom range as their
    # created_at item, and no groups.
    scope = {
        "filters": [_dates(BOTH)],
        "window": BOTH,
        "preset": "Custom",
        "label": "Custom range",
    }
    run, config = _run_again(auth_client, observe_project, first, scope=scope)
    # The scope's own rows were read, not rows handed over.
    assert scope_view["count"]
    assert run.scope["compare"] == KEPT
    assert config.scope["compare"] == KEPT
    assert config.scope["label"] == "Custom range"
    detail = auth_client.get(f"{RUNS}{run.id}/").json()["result"]
    assert detail["scope"]["compare"] == KEPT


@pytest.mark.django_db
def test_editing_the_label_on_the_same_days_keeps_the_two_groups(
    auth_client, observe_project
):
    first = _saved(auth_client, observe_project, _body(observe_project, COMPARE))
    scope = {"filters": [], "window": BOTH, "preset": "Custom", "label": "Renamed"}
    response = auth_client.patch(
        f"{CONFIGS}{first['config_id']}/", {"scope": scope}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    config = InsightConfig.objects.get(id=first["config_id"])
    assert config.scope["label"] == "Renamed"
    assert config.scope["compare"] == KEPT


@pytest.mark.django_db
@pytest.mark.parametrize("item", ["abc", 5, ["created_at"]])
def test_editing_with_a_filter_that_is_not_an_object_drops_the_groups(
    auth_client, observe_project, item
):
    first = _saved(auth_client, observe_project, _body(observe_project, COMPARE))
    scope = {"filters": [item], "window": BOTH, "preset": "Custom", "label": "Odd"}
    response = auth_client.patch(
        f"{CONFIGS}{first['config_id']}/", {"scope": scope}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    config = InsightConfig.objects.get(id=first["config_id"])
    assert config.scope["label"] == "Odd"
    assert "compare" not in config.scope


@pytest.mark.django_db
@pytest.mark.parametrize(
    "window",
    [
        # Days that hold neither group.
        ["2026-10-01T00:00:00Z", "2026-10-08T00:00:00Z"],
        # Days that hold the days after but only part of the days before.
        ["2026-11-20T00:00:00Z", "2026-12-02T00:00:00Z"],
    ],
)
def test_run_again_on_other_days_drops_date_groups(
    auth_client, observe_project, window
):
    first = _saved(auth_client, observe_project, _body(observe_project, COMPARE))
    run, config = _run_again(
        auth_client,
        observe_project,
        first,
        scope={"filters": [], "window": window, "preset": "Custom"},
        population=population(5),
    )
    assert "compare" not in run.scope
    assert "compare" not in config.scope


@pytest.mark.django_db
@pytest.mark.parametrize(
    "dates, window, kept",
    [
        # The date filter holds both groups; the window holds only one.
        (BOTH, AFTER, True),
        # The date filter holds only one group; the window holds both.
        (AFTER, BOTH, False),
    ],
)
def test_the_date_filter_decides_the_days_not_the_window(
    auth_client, observe_project, dates, window, kept
):
    first = _saved(auth_client, observe_project, _body(observe_project, COMPARE))
    run, config = _run_again(
        auth_client,
        observe_project,
        first,
        scope={"filters": [_dates(dates)], "window": window, "preset": "Custom"},
        population=population(5),
    )
    assert run.scope.get("compare") == (KEPT if kept else None)
    assert config.scope.get("compare") == (KEPT if kept else None)


@pytest.mark.django_db
def test_run_again_without_a_scope_keeps_the_saved_scope(auth_client, observe_project):
    first = _saved(auth_client, observe_project, _body(observe_project, COMPARE))
    saved = InsightConfig.objects.get(id=first["config_id"]).scope
    assert saved["compare"] == KEPT
    _, config = _run_again(
        auth_client, observe_project, first, population=population(5)
    )
    assert config.scope == saved


@pytest.mark.django_db
def test_run_again_of_a_report_without_groups_keeps_none(auth_client, observe_project):
    first = _saved(auth_client, observe_project, new_run_body(observe_project))
    run, config = _run_again(
        auth_client,
        observe_project,
        first,
        scope={"filters": [], "window": BOTH, "preset": "Custom"},
        population=population(5),
    )
    assert "compare" not in run.scope
    assert "compare" not in config.scope


# The rule itself, without a request. Date groups never ask for the project.
PROJECT = None


@pytest.fixture
def version(monkeypatch):
    """The split's prompt version, as the project sees it."""
    monkeypatch.setattr(
        insights_split, "candidate", lambda project, split: {"value": split["value"]}
    )


def test_a_compare_that_is_sent_wins():
    sent = {"a": {"label": "A", "window": AFTER}, "b": {"label": "B"}}
    scope = {"label": "Custom range", "compare": sent}
    assert keep_compare(scope, {"compare": KEPT}, BOTH_DAYS, PROJECT) == scope


def test_an_empty_scope_comes_back_unchanged():
    assert keep_compare({}, {"compare": KEPT}, BOTH_DAYS, PROJECT) == {}


@pytest.mark.parametrize(
    "days",
    [
        # Equal bounds are covered.
        BOTH_DAYS,
        (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 9, tzinfo=UTC)),
    ],
)
def test_days_that_cover_both_groups_keep_them(days):
    kept = keep_compare({"label": "Custom range"}, {"compare": KEPT}, days, PROJECT)
    assert kept == {"label": "Custom range", "compare": KEPT}


@pytest.mark.parametrize(
    "days",
    [
        (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 8, tzinfo=UTC)),
        # Part of the days before is left out.
        (datetime(2026, 11, 19, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)),
        # Part of the days after is left out.
        (datetime(2026, 11, 18, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC)),
    ],
)
def test_days_that_do_not_cover_both_groups_drop_them(days):
    kept = keep_compare({"label": "x"}, {"compare": KEPT}, days, PROJECT)
    assert kept == {"label": "x"}


def test_unknown_days_drop_date_groups():
    kept = keep_compare({"label": "x"}, {"compare": KEPT}, None, PROJECT)
    assert kept == {"label": "x"}


def test_a_saved_split_is_kept_without_known_days(version):
    kept = keep_compare({"label": "x"}, {"compare": SPLIT}, None, PROJECT)
    assert kept["compare"] == SPLIT


def test_a_carried_split_keeps_its_own_days(version):
    kept = keep_compare({"label": "x"}, {"compare": SPLIT}, BOTH_DAYS, PROJECT)
    assert kept["compare"]["split"]["window"] == SPLIT["split"]["window"]


def test_a_saved_split_whose_version_is_gone_is_dropped(monkeypatch):
    asked = []

    def candidate(project, split):
        asked.append((project, split["value"]))

    monkeypatch.setattr(insights_split, "candidate", candidate)
    kept = keep_compare({"label": "x"}, {"compare": SPLIT}, BOTH_DAYS, "project")
    assert kept == {"label": "x"}
    assert asked == [("project", SPLIT["split"]["value"])]


def test_a_stored_window_that_cannot_be_read_drops_the_groups():
    unreadable = {**KEPT, "b": {"label": "earlier versions", "window": ["soon", "x"]}}
    kept = keep_compare({"label": "x"}, {"compare": unreadable}, BOTH_DAYS, PROJECT)
    assert kept == {"label": "x"}


def test_the_saved_scope_is_not_changed(version):
    saved = {"label": "saved", "compare": copy.deepcopy(SPLIT)}
    before = copy.deepcopy(saved)
    kept = keep_compare({"label": "x"}, saved, None, PROJECT)
    kept["compare"]["split"]["window"][0] = "changed"
    kept["compare"]["a"]["label"] = "changed"
    assert saved == before
