"""Hub filters that keep no unit.

A filter set can match nothing: an exact attribute no unit holds, an eval
value with no results, a call filter on a project without calls, a filter
carried to a project that never sees its value. Each resolves to no unit
(``scope.matching_unit_ids`` answers an empty set), and every Topics read
then answers its empty result, which the hub draws as "No matching
sessions": the Topics list on each lens, the change cards, Split by and its
suggestions, a topic page, All projects and the Explore views.

The list's users, Split by and Who is hit hardest (with its grid) wrap the
units' queryset in grouped SQL of their own. Compiled with
``query.sql_with_params()``, a queryset of no unit (``unit_id IN ()``)
raised EmptyResultSet, and the overview, the change cards and Split by
answered 500. They compile through ``store.sql_of`` now.
"""

from __future__ import annotations

import json

import pytest
from django.core.cache import cache
from django.db import connection
from rest_framework import status

from tracer.services import instant_eval_rows as rows_service
from tracer.services.topics import (
    analytics,
    changes,
    explore,
    org_overview,
    scope,
    split,
    store,
    topic_detail,
)
from tracer.tests._topics import switch_on
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_topics_overview_2_reads import EVAL_ID, WINDOW, overview
from tracer.tests.test_topics_overview_2_reads import world as world

pytestmark = pytest.mark.django_db

# The filter shapes the hub sends that matched nothing on the demo.
EXACT_ATTRIBUTE = {
    "column_id": "metadata.plan_tier",
    "property_id": "custom_attribute:metadata.plan_tier",
    "display_name": "metadata.plan_tier",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["pro"],
        "col_type": "SPAN_ATTRIBUTE",
    },
}
EVAL_VALUE = {
    "column_id": "08dc9f1f-cb7f-55c6-9fe8-ad1d61f0c29e",
    "property_id": "eval_config:08dc9f1f-cb7f-55c6-9fe8-ad1d61f0c29e",
    "display_name": "Was the customer's refund status request resolved?",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["Yes"],
        "col_type": "EVAL_METRIC",
    },
}
CALL_STATUS = {
    "column_id": "call_status",
    "property_id": "system_attribute:voice_calls:call_status",
    "display_name": "Status",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["completed", "in-progress"],
        "col_type": "SYSTEM_METRIC",
    },
}
CARRIED_MODEL = {
    "column_id": "model",
    "property_id": "system_attribute:traces:model",
    "display_name": "Model",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["gpt-5.1-mini"],
        "col_type": "SYSTEM_METRIC",
    },
}
SHAPES = {
    "exact_attribute": EXACT_ATTRIBUTE,
    "eval_value": EVAL_VALUE,
    "call_status": CALL_STATUS,
    "carried_model": CARRIED_MODEL,
}
FILTERS = [CARRIED_MODEL]
NO_UNIT: set[str] = set()
EVAL_SPLIT = {"key": EVAL_ID, "type": "eval", "value_type": "string", "label": "Eval"}
PLAN_SPLIT = {"key": "plan_tier", "type": "attribute", "value_type": "string"}


@pytest.fixture
def nothing_matches(monkeypatch):
    """Every filter read keeps no unit, in any window."""
    calls = []

    def matching(project_id, unit, filters, window, limit=50000):
        calls.append(window)
        return set()

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    return calls


# ── The SQL the grouped reads wrap ──────────────────────────────────────────
def test_a_queryset_of_no_unit_compiles_to_sql_that_reads_no_row(world):
    project = world["project"]
    every = store.assignments(project, "want", window=WINDOW).order_by()
    none = store.assignments(project, "want", window=WINDOW, unit_ids=NO_UNIT)

    def rows(qs) -> int:
        sql, params = store.sql_of(qs.order_by().values("topic_id"))
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM ({sql}) AS s", params)
            return cursor.fetchone()[0]

    assert rows(every) == every.count() > 0
    assert rows(none) == 0


def test_the_lists_users_of_no_unit_are_none(world):
    project = world["project"]
    qs = store.assignments(project, "want", window=WINDOW, unit_ids=NO_UNIT)
    assert analytics._users_by_topic(qs, project, WINDOW) == {}


# ── Every read on no unit ───────────────────────────────────────────────────
@pytest.mark.parametrize("lens", ["want", "short"])
def test_the_list_counts_no_unit_on_every_topic(world, nothing_matches, lens):
    unfiltered = overview(world, lens=lens)
    result = overview(world, lens=lens, unit_ids=NO_UNIT, filters=FILTERS)

    assert result["totals"]["matched_sessions"] == 0
    # The period still has its units: the hub says "0 of 16".
    assert result["totals"]["sessions"] == unfiltered["totals"]["sessions"] == 16
    assert result["topics"], "the topics stay listed, each at 0"
    assert all(row["sessions"] == 0 for row in result["topics"])
    assert all(row["users"] == 0 for row in result["topics"])
    assert result["other"]["sessions"] == 0
    if lens == "short":
        assert result["no_problem"] == {"sessions": 0, "share": 0.0}


def test_the_change_cards_on_no_unit_are_none(world, nothing_matches):
    result = changes.cards(
        world["project"],
        "want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=NO_UNIT,
        filters=FILTERS,
    )
    assert result["cards"] == []
    assert result["hero_id"] is None


@pytest.mark.parametrize("prop", [EVAL_SPLIT, PLAN_SPLIT], ids=["eval", "attribute"])
def test_split_by_on_no_unit_has_no_group(world, nothing_matches, prop):
    result = split.split(
        world["project"],
        lens="want",
        prop=prop,
        measure_id="resolution_rate",
        window=WINDOW,
        unit_ids=NO_UNIT,
        topic_ids=None,
        source="live",
        run_id=None,
        filters=FILTERS,
    )
    assert result["sessions_total"] == 0
    assert result["rows"] == []
    assert result["values"] == []


def test_split_suggestions_on_no_unit_are_none(world, nothing_matches):
    assert (
        split.suggest(
            world["project"],
            lens="want",
            measure_id="resolution_rate",
            window=WINDOW,
            unit_ids=NO_UNIT,
            source="live",
            run_id=None,
            topic_id=None,
        )
        == []
    )


def test_a_topic_page_on_no_unit_counts_none(world, nothing_matches):
    result = topic_detail.detail(
        world["project"],
        world["refunds"],
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=NO_UNIT,
    )
    assert result["topic"]["sessions"] == 0


def test_all_projects_on_no_unit_count_none(world, nothing_matches):
    result = org_overview.overview(
        [world["project"]], window=WINDOW, compare="prev7", filters=FILTERS
    )
    assert result["total"] == {"sessions": 16, "matched_sessions": 0}
    (row,) = result["projects"]
    assert row["sessions"] == 0


def _explore(world, view, unit_ids, *, grid=False):
    return explore.run(
        view,
        world["project"],
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=unit_ids,
        topic_id=None,
        params={
            "run_id": None,
            "run": None,
            "signal": None,
            "eval_id": None,
            "attributes": None,
            "split": None,
            "grid": grid,
            "filters": FILTERS if unit_ids is not None else [],
            "rows_lens": "want",
            "unit": "sessions",
        },
        source="live",
    )


@pytest.mark.parametrize(
    "view, grid",
    [(view, False) for view in explore.VIEWS] + [("hurt", True)],
    ids=[*explore.VIEWS, "hurt-grid"],
)
def test_each_explore_view_draws_no_unit(world, nothing_matches, view, grid):
    """A view that draws the whole week answers the filtered one too, with
    no item: drawn, or saying why there is nothing to draw ("No cost
    recorded for these sessions"), never failing ("could not be drawn" has
    no answer)."""
    drawn = _explore(world, view, None, grid=grid)
    cache.clear()
    result = _explore(world, view, NO_UNIT, grid=grid)

    if drawn["state"] != "cannot_draw":
        assert result["state"] != "cannot_draw" or result["answer"], result
    assert result["items"] == []


# ── The API, for each filter shape that keeps nothing ───────────────────────
@pytest.fixture
def api_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    cache.clear()


@pytest.fixture
def observe_finds_nothing(monkeypatch):
    """The Observe builders read each filter for real and find no row (the
    ClickHouse read stood in)."""
    read = []

    def pick(project_id, unit, filters, *, n, after, **kwargs):
        read.append(filters)
        return []

    def lean(sql, params):
        # The Sessions ids read with the grid's count statement, where the
        # filters allow it (scope._session_ids_sql).
        read.append(sql)
        return []

    monkeypatch.setattr(rows_service, "pick_rows", pick)
    monkeypatch.setattr(rows_service, "_ch", lean)
    return read


def _when(window) -> dict:
    return {"start": window[0].isoformat(), "end": window[1].isoformat()}


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_each_shape_that_keeps_nothing_reads_as_no_match(
    api_on, auth_client, world, observe_finds_nothing, shape
):
    project = world["project"]
    filters = [SHAPES[shape]]
    query = {
        "project_id": str(project.id),
        "lens": "want",
        "measure": "resolution_rate",
        "compare": "prev7",
        "filters": json.dumps(filters),
        **_when(WINDOW),
    }

    listed = auth_client.get("/tracer/topics/overview/", query)
    assert listed.status_code == status.HTTP_200_OK, listed.content
    totals = listed.json()["result"]["totals"]
    assert totals["matched_sessions"] == 0
    assert totals["sessions"] == 16

    cards = auth_client.get("/tracer/topics/changes/", query)
    assert cards.status_code == status.HTTP_200_OK, cards.content
    assert cards.json()["result"]["cards"] == []

    split_body = {
        "project_id": str(project.id),
        "lens": "want",
        "measure": "resolution_rate",
        "property": PLAN_SPLIT,
        "filters": filters,
        **_when(WINDOW),
    }
    grouped = auth_client.post("/tracer/topics/split/", split_body, format="json")
    assert grouped.status_code == status.HTTP_200_OK, grouped.content
    assert grouped.json()["result"]["sessions_total"] == 0

    assert observe_finds_nothing, "the filters were read"
