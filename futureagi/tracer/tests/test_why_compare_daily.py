# ruff: noqa: F811 -- imported pytest fixture
"""Each group's own days in a comparison: the value of each group on each
same day, oldest first and stamped at the day's UTC midnight, with a group's
day of too few traces left out of that group's days only; the helper reading
only the columns hand-built cells carry; and a run's snapshot keeping both
groups' days through every later stage."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from tracer.services.clickhouse.v2.query_builders import why_compare as sql
from tracer.services.why import compare, explanations
from tracer.tests import test_why_explanations as run_harness
from tracer.tests.test_why_compare import (
    DAY1,
    DAY2,
    PROMPT,
    cell,
    run_compare,
    sessions,
)
from tracer.tests.test_why_explanations import services  # noqa: F401 -- fixture

DAY3 = DAY2 + timedelta(days=1)
MIDNIGHT1 = "2026-11-24T00:00:00+00:00"
MIDNIGHT2 = "2026-11-25T00:00:00+00:00"


def point(t, value, n, items=None):
    return {
        "t": t,
        "value": pytest.approx(value),
        "n": n,
        "items": n if items is None else items,
    }


def test_each_group_keeps_its_value_on_each_same_day():
    cells = [
        # The change on the first day, over two models.
        cell(DAY1, True, 40, 10, model_set="a"),
        cell(DAY1, True, 5, 5, model_set="b"),
        cell(DAY1, False, 18, 2, model_set="a"),
        cell(DAY2, True, 30, 20, model_set="a"),
        cell(DAY2, False, 27, 3, model_set="a"),
        # A day only the change ran on, traces in neither group, and eval
        # rows with no trace: none of them is a group's day.
        cell(DAY3, True, 0, 40, model_set="a"),
        cell(DAY1, False, 0, 50, member=False, model_set="a"),
        sessions(DAY1, 0, 30),
    ]
    result, _ = run_compare(cells, dims=[sql.DAY, sql.MODEL], candidate=PROMPT)
    got, other = result["with"], result["without"]
    assert got["daily"] == [point(MIDNIGHT1, 75.0, 60), point(MIDNIGHT2, 60.0, 50)]
    assert other["daily"] == [point(MIDNIGHT1, 90.0, 20), point(MIDNIGHT2, 90.0, 30)]
    # Weighted by items, each group's days average to the group's value.
    for side in (got, other):
        items = sum(day["items"] for day in side["daily"])
        mean = sum(day["value"] * day["items"] for day in side["daily"]) / items
        assert items == side["items"]
        assert mean == pytest.approx(side["value"])
    assert got["value"] == pytest.approx(7500 / 110)


def test_a_groups_thin_day_is_left_out_of_its_days():
    cells = [
        cell(DAY1, True, 40, 10),
        cell(DAY1, False, 45, 5),
        # Ten traces with the change are enough to draw; five without are not.
        cell(DAY2, True, 6, 4),
        cell(DAY2, False, 5, 0),
    ]
    result, _ = run_compare(cells)
    assert result["with"]["daily"] == [
        point(MIDNIGHT1, 80.0, 50),
        point(MIDNIGHT2, 60.0, 10),
    ]
    assert result["without"]["daily"] == [point(MIDNIGHT1, 90.0, 50)]
    # The group's own value still counts the day its line leaves out.
    assert result["without"]["n"] == 55
    assert result["without"]["value"] == pytest.approx(5000 / 55)


def test_days_are_read_from_hand_built_cells_in_utc():
    # The shape a demo seed builds: a bool for the group, aware days, whole
    # numbers, and no member, session or level columns.
    def built(day, had, traces, won):
        return {
            "day": day,
            "had": had,
            "traces": traces,
            "m_sum": traces,
            "y_sum": won,
        }

    east = timezone(timedelta(hours=5))
    cells = [
        # Given newest first; a day's cells are summed.
        built(datetime(2026, 11, 25, tzinfo=UTC), True, 40, 2000),
        built(datetime(2026, 11, 24, tzinfo=UTC), True, 30, 1500),
        built(datetime(2026, 11, 24, 12, tzinfo=UTC), True, 10, 1000),
        # 03:00 on Nov 25 five hours east of UTC is 22:00 on Nov 24 in UTC.
        built(datetime(2026, 11, 25, 3, tzinfo=east), False, 20, 1800),
        # A naive time, as ClickHouse returns it, is read as UTC.
        built(datetime(2026, 11, 25), False, 20, 1600),
        # No items: left out even with enough traces.
        built(datetime(2026, 11, 26, tzinfo=UTC), False, 12, 0) | {"m_sum": 0},
    ]
    daily = compare.daily_sides(cells)
    assert daily == {
        True: [
            {"t": MIDNIGHT1, "value": 62.5, "n": 40, "items": 40},
            {"t": MIDNIGHT2, "value": 50.0, "n": 40, "items": 40},
        ],
        False: [
            {"t": MIDNIGHT1, "value": 90.0, "n": 20, "items": 20},
            {"t": MIDNIGHT2, "value": 80.0, "n": 20, "items": 20},
        ],
    }
    assert compare.daily_sides([]) == {True: [], False: []}


def test_a_days_items_are_rounded_and_too_few_traces_draw_no_day():
    def built(traces, items, total):
        return {
            "day": DAY1,
            "had": 1,
            "traces": traces,
            "m_sum": items,
            "y_sum": total,
        }

    # Spans as items: 10 traces with 25.4 spans' worth of weight.
    assert compare.daily_sides([built(10, 25.4, 508.0)])[True] == [
        {"t": MIDNIGHT1, "value": pytest.approx(20.0), "n": 10, "items": 25}
    ]
    assert compare.daily_sides([built(compare.MIN_TRACES - 1, 9.0, 900.0)]) == {
        True: [],
        False: [],
    }


# What the compare stage saves for the prompt change, with both groups' days.
WITH_DAYS = [
    {"t": "2026-11-03T00:00:00+00:00", "value": 29.0, "n": 240, "items": 240},
    {"t": "2026-11-04T00:00:00+00:00", "value": 31.0, "n": 260, "items": 260},
]
WITHOUT_DAYS = [
    {"t": "2026-11-03T00:00:00+00:00", "value": 10.5, "n": 250, "items": 250},
    {"t": "2026-11-04T00:00:00+00:00", "value": 9.5, "n": 250, "items": 250},
]


@pytest.mark.django_db
def test_a_run_saves_each_groups_days_in_its_snapshot(
    observe_project, services, monkeypatch
):
    base = run_harness.COMPARISON
    monkeypatch.setattr(
        run_harness,
        "COMPARISON",
        {
            **base,
            "with": {**base["with"], "daily": WITH_DAYS},
            "without": {**base["without"], "daily": WITHOUT_DAYS},
        },
    )
    explanation = run_harness._explanation(observe_project)
    event_id = run_harness.PROMPT_EVENT["id"]
    for run in run_harness.RUNS:
        run(str(explanation.id))
        # Reloaded between stages: what one stage keeps goes through JSON.
        explanation.refresh_from_db()
        if run is explanations.compare_candidates:
            stored = explanation.result["comparisons"][event_id]
            assert stored["with"]["daily"] == WITH_DAYS
            assert stored["without"]["daily"] == WITHOUT_DAYS
    assert len(services["compare"]) == 1
    # Every later stage keeps them in the saved snapshot.
    saved = explanation.result["comparisons"][event_id]
    assert saved["with"]["daily"] == WITH_DAYS
    assert saved["without"]["daily"] == WITHOUT_DAYS
    assert saved["with"]["value"] == base["with"]["value"]
