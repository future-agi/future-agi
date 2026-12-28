"""A measure only some sessions have: a thumbs-down vote, an eval's result, a
feeling, a cost, a score.

A change of it is told from noise, a minimum size is met and a rate is shown
by the sessions that have a reading of it, not by all there are: on the
Topics list, its change cards, a topic's page, What moved, Split by and Who is
hit hardest. Each rule is pinned both ways: it says nothing on few readings
among many sessions, and still speaks up on enough of them.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from tracer.models.topics import TopicStatus
from tracer.services.topics import (
    analytics,
    changes,
    hour_counts,
    measures,
    split,
    store,
    topic_detail,
)
from tracer.services.topics.explore import hurt, moved
from tracer.tests._topics import live, topic
from tracer.tests.test_topics_overview_1_changes import (
    LAST_WEEK,
    THIS_WEEK,
    WINDOW,
    fact,
)

pytestmark = pytest.mark.django_db

EVAL_ID = "8f9c2a4e-1b3d-4c5e-9f6a-7b8c9d0e1f2a"
OLD = WINDOW[0] - timedelta(days=60)


@pytest.fixture(autouse=True)
def alone(monkeypatch):
    """No split suggestions and no why lookup: the changes alone."""
    monkeypatch.setattr(split, "suggest", lambda *args, **kwargs: [])
    monkeypatch.setattr(analytics, "why_refs", lambda *args: {})


@pytest.fixture
def refunds(observe_project):
    live(observe_project)
    return topic(observe_project, "Refunds", first_seen_at=OLD)


def sessions(owner, n, readings, *, week=THIS_WEEK, **fields):
    """``n`` sessions of the topic, the first of them with a reading each."""
    attrs = fields.pop("attrs", {})
    for index in range(n):
        reading = dict(readings[index]) if index < len(readings) else {}
        fact(
            owner.project,
            owner,
            started_at=week,
            attrs={**attrs, **reading.pop("attrs", {})},
            **{**fields, **reading},
        )


# How a session holds the bad answer or the good one of each rate.
RATES = {
    "thumbs_down_rate": lambda bad: {"attrs": {"thumbs_down": bad}},
    f"eval:{EVAL_ID}": lambda bad: {"evals": {EVAL_ID: {"passed": not bad}}},
    "frustrated_share": lambda bad: {"feeling": "frustrated" if bad else "neutral"},
}
# And of each number: twice as bad or not.
NUMBERS = {
    "cost_per_session": lambda bad: {"metrics": {"cost_usd": 0.4 if bad else 0.2}},
    "latency_p95": lambda bad: {"metrics": {"latency_ms": 4000 if bad else 2000}},
    "sentiment_avg": lambda bad: {"sentiment": 2 if bad else 4},
    "attr:retry_seconds": lambda bad: {"attrs": {"retry_seconds": 8 if bad else 4}},
}


def rated(measure, bad, n):
    return [RATES[measure](index < bad) for index in range(n)]


def overview(project, measure):
    return analytics.overview(
        project,
        "want",
        window=WINDOW,
        compare="prev7",
        measure_id=measure,
        unit_ids=None,
        sort=None,
        with_why=False,
    )


def page(owner, measure):
    return topic_detail.detail(
        owner.project,
        owner,
        window=WINDOW,
        compare="prev7",
        measure_id=measure,
        unit_ids=None,
    )


def told(owner, measure) -> dict:
    """Where the topic's change is called one: its row and chip on the list,
    its card, and the number strip of its page."""
    project = owner.project
    [row] = [r for r in overview(project, measure)["topics"] if r["name"] == owner.name]
    shown = changes.cards(
        project,
        "want",
        window=WINDOW,
        compare="prev7",
        measure_id=measure,
        unit_ids=None,
        filters=[],
    )["cards"]
    cells = {cell["id"]: cell for cell in page(owner, measure)["metrics"]}
    return {
        "row": row["measure"]["significant"],
        "chip": "got_worse" in row["chips"],
        "card": any(
            card["topic_id"] == str(owner.id) and card["kind"] == "regression"
            for card in shown
        ),
        "page": cells["measure"]["significant"],
    }


def everywhere(value: bool) -> dict:
    return dict.fromkeys(("row", "chip", "card", "page"), value)


# ── A change told from noise ────────────────────────────────────────────────
@pytest.mark.parametrize("measure", RATES)
@pytest.mark.parametrize(
    "now, before, real",
    [
        # 40% against 10%, on 20 readings a week of 60 sessions.
        ((8, 20), (2, 20), False),
        # 25% against 20%, a quarter more, on 60 of them: the usual ups and downs.
        ((15, 60), (12, 60), False),
        # 60% against 20% on 40 readings a week.
        ((24, 40), (8, 40), True),
    ],
    ids=["few", "noise", "real"],
)
def test_a_rate_moves_by_the_sessions_that_have_it(refunds, measure, now, before, real):
    sessions(refunds, 60, rated(measure, *now))
    sessions(refunds, 60, rated(measure, *before), week=LAST_WEEK)
    assert told(refunds, measure) == everywhere(real)


@pytest.mark.parametrize("measure", NUMBERS)
@pytest.mark.parametrize("now, before, shown", [(30, 29, False), (30, 30, True)])
def test_a_number_is_never_called_worse(refunds, measure, now, before, shown):
    """Twice as bad on every reading: nothing tests that against chance, so no
    page calls it a change. On thirty readings a week it has a card, which
    says that it is not tested."""
    sessions(refunds, 40, [NUMBERS[measure](True)] * now)
    sessions(refunds, 40, [NUMBERS[measure](False)] * before, week=LAST_WEEK)
    assert told(refunds, measure) == {**everywhere(False), "card": shown}


def test_an_eval_read_by_its_score_is_never_called_worse(refunds):
    measure = f"eval:{EVAL_ID}"
    low, high = ({"evals": {EVAL_ID: {"score": score}}} for score in (0.2, 0.8))
    sessions(refunds, 40, [low] * 30)
    sessions(refunds, 40, [high] * 30, week=LAST_WEEK)
    assert told(refunds, measure) == everywhere(False)


def test_topics_counted_as_one_add_up_their_readings(refunds):
    """A topic merged into another: their votes and costs are tested together,
    and a day's rate is over the day's votes, whichever topic they came from."""
    project = refunds.project
    merged = topic(
        project, "Money back", status=TopicStatus.MERGED, merged_into=refunds
    )
    cost = NUMBERS["cost_per_session"]
    for week, down in ((THIS_WEEK, 12), (LAST_WEEK, 2)):
        votes = rated("thumbs_down_rate", down, 20)
        bad = week is THIS_WEEK
        for owner in (refunds, merged):
            sessions(owner, 25, [{**vote, **cost(bad)} for vote in votes], week=week)
    # On one more day: one vote in many sessions, and four in as many.
    day = THIS_WEEK - timedelta(days=2)
    sessions(refunds, 20, rated("thumbs_down_rate", 1, 1), week=day)
    sessions(merged, 20, rated("thumbs_down_rate", 0, 4), week=day)
    assert told(refunds, "thumbs_down_rate")["row"] is True
    # Twenty costs a week in either: enough for a card only together.
    assert told(refunds, "cost_per_session")["card"] is True
    days = analytics.daily(
        project,
        "want",
        [str(refunds.id)],
        window=WINDOW,
        measure_id="thumbs_down_rate",
        unit_ids=None,
    )[str(refunds.id)]
    [point] = [p for p in days if p["date"] == day.date().isoformat()]
    assert (point["sessions"], point["measure"]) == (40, pytest.approx(1 / 5))


def test_a_sub_topic_is_worse_on_thirty_sessions_that_have_it(refunds):
    project = refunds.project
    few = topic(project, "Few votes", parent=refunds, first_seen_at=OLD)
    many = topic(project, "Many votes", parent=refunds, first_seen_at=OLD)
    for sub, votes in ((few, 29), (many, 30)):
        for index in range(40):
            vote = {"thumbs_down": True} if index < votes else {}
            _move(fact(project, refunds, attrs=vote), refunds, sub)
    sessions(refunds, 100, rated("thumbs_down_rate", 0, 100))
    found = {sub["name"]: sub for sub in page(refunds, "thumbs_down_rate")["subtopics"]}
    assert [found[n]["measure"]["value"] for n in ("Few votes", "Many votes")] == [1, 1]
    assert found["Few votes"]["worse"] is False
    assert found["Many votes"]["worse"] is True


def _move(made, owner, sub):
    store.assign(
        owner.project,
        "want",
        made,
        str(owner.id),
        sub_topic_id=str(sub.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )


def test_a_cheaper_model_is_known_by_thirty_costs(observe_project):
    """What a unit costs on a model is over the units whose cost is known."""
    live(observe_project)
    status = topic(observe_project, "Order status", first_seen_at=OLD)
    cost = [{"metrics": {"cost_usd": 0.04}}]
    asked = (observe_project, "want", str(status.id), WINDOW, None, 1.0, 0.1)
    sessions(status, 40, cost * 29, attrs={"model": "small"})
    assert changes.cheaper_model(*asked) is None
    sessions(status, 1, cost, attrs={"model": "small"})
    assert changes.cheaper_model(*asked)["model"] == "small"


@pytest.mark.parametrize("known, shown", [(29, False), (30, True)])
def test_the_cost_card_needs_thirty_known_costs(observe_project, known, shown):
    live(observe_project)
    status = topic(observe_project, "Order status", first_seen_at=OLD)
    # The model it would run on, whose cost is known for that many.
    for model, cost, n in (("big", 0.1, 40), ("small", 0.04, known)):
        costs = [{"metrics": {"cost_usd": cost}}] * n
        sessions(status, 50, costs, attrs={"model": model})
    found = changes.cards(
        observe_project,
        "want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        filters=[],
    )["cards"]
    assert ("cost" in [card["kind"] for card in found]) is shown


# ── One rate for one topic ──────────────────────────────────────────────────
@pytest.mark.parametrize("counted", [False, True], ids=["units", "hour counts"])
@pytest.mark.parametrize(
    "measure",
    ["thumbs_down_rate", f"eval:{EVAL_ID}", "cost_per_session", "sentiment_avg"],
)
def test_what_moved_starts_and_ends_at_the_lists_numbers(refunds, measure, counted):
    """The two ends of What moved are the topic's row (its sub-topics' steps)
    and the page's total (every topic's), though a part with few of the
    readings has most of the sessions."""
    project = refunds.project
    parts = [
        topic(project, name, parent=refunds, first_seen_at=OLD)
        for name in ("Partial", "Full")
    ]
    billing = topic(project, "Billing", first_seen_at=OLD)
    how = {**RATES, **NUMBERS}[measure]
    # Sessions, readings and bad ones, of each part and of Billing.
    weeks = {
        THIS_WEEK: ((30, 3, 3), (6, 6, 1), (20, 4, 2)),
        LAST_WEEK: ((5, 5, 1), (25, 2, 2), (10, 9, 0)),
    }
    for week, (partial, full, other) in weeks.items():
        for owner, sub, (n, read, bad) in (
            (refunds, parts[0], partial),
            (refunds, parts[1], full),
            (billing, None, other),
        ):
            for index in range(n):
                fields = how(index < bad) if index < read else {}
                made = fact(project, owner, started_at=week, **fields)
                if sub is not None:
                    _move(made, owner, sub)
    if counted:
        hour_counts.roll_up(project.id)

    def ends(topic_id=None):
        found = moved.compute(
            project,
            lens="want",
            window=WINDOW,
            compare="prev7",
            measure_id=measure,
            unit_ids=None,
            topic_id=topic_id,
            params={},
            source="live",
        )
        assert found["extra"]["mode"] == "compare"
        return found["extra"]["start"]["value"], found["extra"]["end"]["value"]

    listed = overview(project, measure)
    [row] = [r for r in listed["topics"] if r["name"] == "Refunds"]
    for shown, (start, end) in (
        (row["measure"], ends(str(refunds.id))),
        (listed["totals"]["measure"], ends()),
    ):
        # As the card rounds its two ends: a tenth of a point on a rate.
        near = {"cost_per_session": 0.000051, "sentiment_avg": 0.0051}
        rounded = near.get(measure, 0.00051)
        assert start == pytest.approx(shown["previous"], abs=rounded)
        assert end == pytest.approx(shown["value"], abs=rounded)


# ── Split by and Who is hit hardest ─────────────────────────────────────────
def by_plan(project, measure="thumbs_down_rate"):
    result = split.split(
        project,
        lens="want",
        prop={
            "key": "plan",
            "type": "attribute",
            "value_type": "string",
            "label": "Plan",
        },
        measure_id=measure,
        window=WINDOW,
        unit_ids=None,
        topic_ids=None,
        source="live",
        run_id=None,
        filters=[],
    )
    [row] = result["rows"]
    return row, {cell["v"]: cell for cell in row["cells"]}


def hit(project):
    result = hurt.compute(
        project,
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="thumbs_down_rate",
        unit_ids=None,
        topic_id=None,
        params={"attributes": ["plan"]},
        source="live",
    )
    return [item for item in result["items"] if item.get("clear")]


@pytest.mark.parametrize("votes, worse", [(29, False), (30, True)])
def test_a_group_is_worse_on_thirty_sessions_that_have_it(refunds, votes, worse):
    """Pro has many sessions and few votes, all down; Team has more sessions
    than both and one vote, which weighs as one in the rest of the topic."""
    project = refunds.project
    rate = "thumbs_down_rate"
    sessions(refunds, 50, rated(rate, votes, votes), attrs={"plan": "pro"})
    sessions(refunds, 45, rated(rate, 4, 40), attrs={"plan": "free"})
    sessions(refunds, 90, rated(rate, 1, 1), attrs={"plan": "team"})
    row, cells = by_plan(project)
    pro = cells["pro"]
    assert (pro["sessions"], pro["measured"], pro["value"]) == (50, votes, 1.0)
    assert (pro["too_few"], pro["worse"]) == (not worse, worse)
    assert (cells["team"]["measured"], cells["team"]["too_few"]) == (1, True)
    found = hit(project)
    assert [item["v"] for item in found] == (["pro"] if worse else [])
    if worse:
        # The rest of the topic: 5 of its 41 votes, not a mean by sessions.
        assert row["gap"] == pytest.approx(-(1 - 5 / 41), abs=1e-4)
        [item] = found
        # Which groups, on the topic's own page, says the same two numbers.
        groups = topic_detail.concentration_card(
            project,
            refunds,
            prop={"key": "plan", "type": "attribute", "value_type": "string"},
            kind="measure",
            window=WINDOW,
            measure_id=rate,
            unit_ids=None,
            filters=[],
        )
        assert groups["worst"]["label"] == "pro"
        assert (groups["worst"]["value"], groups["worst"]["rest"]) == (
            item["value"],
            item["rest"],
        )
        assert item["rest"] == pytest.approx(5 / 41, abs=1e-4)
        assert (item["sessions"], item["measured"]) == (50, 30)
        assert item["hurt"] == 30


def test_a_value_is_better_than_the_votes_beside_it():
    """Green only where a value beats the others' votes: one of many sessions
    with a single vote does not make the rest look worse than they are."""
    measure = split._measure("resolution_rate", split.LIVE)
    good = {"trusted": True, "worse": False, "gap": 0.3, "value": 0.9}
    others = [
        {"worse": False, "value": 0.85, "sessions": 100, "measured": 100},
        {"worse": False, "value": 0.1, "sessions": 10_000, "measured": 1},
    ]
    assert split._better(good, [good, *others], measure, 3) is False
    others[1]["measured"] = 100
    assert split._better(good, [good, *others], measure, 3) is True


def test_a_suggested_split_is_ranked_by_the_sessions_that_have_it():
    """What a property's values explain is over their votes: one vote in 200
    sessions counts for one."""
    measure = split._measure("attr:thumbs_down", split.LIVE)
    votes = {"pro": [1.0] * 30, "free": [0.0] * 40, "team": [1.0]}
    size = {"pro": 40, "free": 40, "team": 200}
    units = [
        {"topic_id": "t", "raw": plan, "m": m}
        for plan, read in votes.items()
        for m in [*read, *[None] * (size[plan] - len(read))]
    ]
    found = split._score(
        "plan", "attribute", "string", units, measure, split._value_fn(measure)
    )
    gaps = {"pro": 1 - 1 / 41, "free": 1.0, "team": 1 - 30 / 70}
    expected = sum(len(votes[plan]) * gap**2 for plan, gap in gaps.items()) / 71
    assert found["score"] == pytest.approx(expected)
    assert found["best"][2]["v"] == "pro"


# ── Why's charts ────────────────────────────────────────────────────────────
def test_a_why_point_counts_the_sessions_that_have_it(refunds):
    """Why tells a step from noise by how many each point of its line is over:
    20 costs among 50 sessions are 20, on the topic's line and on the
    project's."""
    from tracer.services.why import lookup, topic_series

    project = refunds.project
    sessions(refunds, 50, [{"metrics": {"cost_usd": 0.2}}] * 20)
    metric = {
        "type": "topic_measure",
        "id": "cost_per_session",
        "topic_id": str(refunds.id),
        "lens": "want",
        "unit": "sessions",
    }
    [point] = topic_series.build(project, metric, *WINDOW, "day")["points"]
    assert (point["n"], point["value"]) == (20, pytest.approx(0.2))
    plan = {"start": WINDOW[0], "end": WINDOW[1]}
    [point] = lookup._overall(project, "cost_per_session", plan)
    assert (point["n"], point["value"]) == (20, pytest.approx(0.2))


# ── The count itself ────────────────────────────────────────────────────────
def test_a_reading_is_a_value_the_measure_can_read(refunds):
    """A key that holds something else is no reading, and an attribute is a
    rate only where every reading of it answers yes or no."""
    project = refunds.project
    values = [True, False, True, "yes", None, 7]
    for value in values:
        fact(project, refunds, attrs={"flag": value})
    facts = store.facts(project, window=WINDOW)
    row = facts.order_by().aggregate(**measures.aggregates("attr:flag"))
    assert measures.readings("attr:flag", row) == 4
    assert measures.rate_counts("attr:flag", row) is None
    flags = facts.exclude(attrs__flag=7)
    row = flags.order_by().aggregate(**measures.aggregates("attr:flag"))
    assert measures.rate_counts("attr:flag", row) == (2, 3)
    assert measures.reading("attr:flag", flags) == (pytest.approx(2 / 3), 3)
    # A copy kept before the count was: no reading to test a change on.
    assert measures.readings("attr:flag", {"n": 500, "m_v": 0.2}) == 0
    assert measures.rate_counts("attr:flag", {"n": 500, "m_v": 0.2}) is None
