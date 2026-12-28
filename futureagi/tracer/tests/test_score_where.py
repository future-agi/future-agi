# ruff: noqa: F811 -- the fixtures of test_score_analytics
"""Where a score differs: its result by the attributes of the scored traces.

The attributes come from a ClickHouse read of its own, which
``test_trace_properties_ch25`` runs on a real store; here it is handed in.
"""

import random
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from model_hub.models.choices import AnnotationTypeChoices, ScoreSource
from tracer.services import score_where
from tracer.services.clickhouse.span_attribute_lookups import (
    TraceAttributesUnavailable,
    TraceProperty,
)
from tracer.tests.test_score_analytics import (
    _label,
    _result,
    _score,
    category_label,  # noqa: F401 -- pytest fixture
    project,  # noqa: F401 -- pytest fixture
    star_label,  # noqa: F401 -- pytest fixture
    thumbs_label,  # noqa: F401 -- pytest fixture
)

WHERE = "/tracer/score-analytics/where/"
DAY = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)
BEFORE = DAY - timedelta(days=7)
WEEK = {"start_date": "2026-11-01T00:00:00Z", "end_date": "2026-11-08T00:00:00Z"}


def _where(client, project, label, **params):
    return client.get(
        WHERE,
        {"project_id": str(project.id), "label_id": str(label.id), **WEEK, **params},
    )


class _World:
    """Traces with a topic, and what is read of them."""

    def __init__(self, project):
        self.project = project
        self.groups: dict[str, dict[str, set[str]]] = {}

    def scored(self, label, topic, *given, at=DAY, key="topic", **kwargs):
        """``given`` holds (value, how many traces)."""
        for value, times in given:
            for _ in range(times):
                trace_id = str(uuid.uuid4())
                _score(
                    label,
                    value,
                    project=self.project,
                    trace_id=trace_id,
                    created_at=at,
                    **kwargs,
                )
                self.groups.setdefault(key, {}).setdefault(topic, set()).add(trace_id)

    def properties(self, project_id, trace_ids, *, since, until, min_traces):
        assert project_id == str(self.project.id)
        assert since < until
        asked = set(trace_ids)
        return [
            TraceProperty(
                key,
                {
                    value: frozenset(traces & asked)
                    for value, traces in values.items()
                    if len(traces & asked) >= min_traces
                },
            )
            for key, values in self.groups.items()
        ]


UP, DOWN = {"value": "up"}, {"value": "down"}


@pytest.mark.django_db
class TestWhere:
    @pytest.fixture
    def world(self, project, monkeypatch):
        world = _World(project)
        monkeypatch.setattr(score_where, "properties_of_traces", world.properties)
        monkeypatch.setattr(
            score_where.details, "first_item_at", lambda *_: BEFORE - timedelta(days=9)
        )
        return world

    def test_one_topic_falls_while_the_average_stands_still(
        self, auth_client, project, thumbs_label, world
    ):
        world.scored(thumbs_label, "Delivery", (UP, 40), (DOWN, 60))
        world.scored(thumbs_label, "Refunds", (UP, 90), (DOWN, 10))
        world.scored(thumbs_label, "Delivery", (UP, 65), (DOWN, 35), at=BEFORE)
        world.scored(thumbs_label, "Refunds", (UP, 65), (DOWN, 35), at=BEFORE)
        found = _result(_where(auth_client, project, thumbs_label))
        assert found["status"] == "ok"
        assert found["top"]["key"] == "topic"
        [topic] = found["keys"]
        # The lowest first: that is what one looks for.
        delivery, refunds = topic["values"]
        assert (delivery["value"], refunds["value"]) == ("Delivery", "Refunds")
        assert delivery["now"] == {"n": 100, "value": 0.4}
        assert delivery["before"] == {"n": 100, "value": 0.65}
        assert delivery["rest"] == {"n": 100, "value": 0.9}
        assert delivery["rest_before"] == {"n": 100, "value": 0.65}
        assert (delivery["differs"], delivery["moved"]) == (True, True)
        assert delivery["items"] == {"traces": 100, "of_spans": 0}

    def test_what_chance_gives_is_no_finding(
        self, auth_client, project, thumbs_label, world
    ):
        # Six topics of 30 answers, one of them eight thumbs lower.
        for index in range(6):
            up = 12 if index == 0 else 20
            world.scored(thumbs_label, f"t{index}", (UP, up), (DOWN, 30 - up))
        found = _result(_where(auth_client, project, thumbs_label))
        assert found["tried"] == 6
        assert found["top"] is None
        assert not any(
            value["differs"] or value["moved"] for value in found["keys"][0]["values"]
        )

    def test_few_answers_are_not_asked(self, auth_client, project, thumbs_label, world):
        world.scored(thumbs_label, "Rare", (DOWN, 19))
        world.scored(thumbs_label, "Usual", (UP, 60))
        found = _result(_where(auth_client, project, thumbs_label))
        assert (found["tried"], found["keys"]) == (0, [])

    def test_two_attributes_that_sort_the_same_traces_are_one(
        self, auth_client, project, thumbs_label, world
    ):
        world.scored(thumbs_label, "a", (UP, 40))
        world.scored(thumbs_label, "b", (DOWN, 40))
        world.groups["model"] = {
            {"a": "small", "b": "large"}[value]: traces
            for value, traces in world.groups["topic"].items()
        }
        found = _result(_where(auth_client, project, thumbs_label))
        assert [entry["key"] for entry in found["keys"]] == ["topic"]
        assert found["tried"] == 2

    def test_stars_and_categories(
        self, auth_client, project, star_label, category_label, world
    ):
        for label, poor, good in (
            (star_label, {"rating": 2}, {"rating": 4}),
            (category_label, {"selected": ["fail"]}, {"selected": ["pass"]}),
        ):
            world.scored(label, "Delivery", (poor, 30), (good, 10))
            world.scored(label, "Refunds", (poor, 5), (good, 55))
        found = _result(_where(auth_client, project, star_label))
        assert found["keys"][0]["values"][0]["now"] == {"n": 40, "value": 2.5}
        assert found["top"] is not None
        # About the category given most, or the one that is asked for.
        found = _result(_where(auth_client, project, category_label))
        assert found["keys"][0]["values"][0]["now"] == {"n": 40, "value": 0.25}
        asked = _result(_where(auth_client, project, category_label, category="fail"))
        assert asked["keys"][0]["values"][-1]["now"] == {"n": 40, "value": 0.75}

    def test_a_scored_span_counts_for_its_trace_and_a_session_for_none(
        self, auth_client, project, thumbs_label, world
    ):
        for topic, given in (("a", UP), ("b", DOWN)):
            world.scored(
                thumbs_label, topic, (given, 25), source_type="observation_span"
            )
        found = _result(_where(auth_client, project, thumbs_label))
        assert found["keys"][0]["values"][0]["items"] == {"traces": 0, "of_spans": 25}

    def test_only_the_picked_giver(self, auth_client, project, thumbs_label, world):
        source = {"score_source": ScoreSource.END_USER.value}
        for topic, given in (("a", UP), ("b", DOWN)):
            world.scored(thumbs_label, topic, (given, 20), **source)
            world.scored(thumbs_label, topic, (DOWN, 50))
        found = _result(_where(auth_client, project, thumbs_label, **source))
        assert [value["now"]["n"] for value in found["keys"][0]["values"]] == [20, 20]

    def test_it_says_why_nothing_is_sorted(
        self, auth_client, project, thumbs_label, world, monkeypatch, workspace
    ):
        def status(label=thumbs_label):
            found = _result(_where(auth_client, project, label))
            assert (found["keys"], found["top"]) == ([], None)
            return found["status"]

        text = _label(
            project.organization,
            workspace,
            project,
            "why",
            AnnotationTypeChoices.TEXT.value,
        )
        assert status(text) == "no_result"
        world.scored(thumbs_label, "a", (UP, 39))
        assert status() == "too_few"
        world.scored(thumbs_label, "b", (UP, 1))

        def fails(*_, **__):
            raise TraceAttributesUnavailable("trace_attributes_read_failed")

        monkeypatch.setattr(score_where, "properties_of_traces", fails)
        assert status() == "unavailable"
        # All of them were scored in one go: none is newer than another.
        monkeypatch.setattr(score_where, "MAX_TRACES", 39)
        assert status() == "too_many"

    def test_of_too_many_the_newest_are_sorted(
        self, auth_client, project, thumbs_label, world, monkeypatch
    ):
        hour = timedelta(hours=1)
        for topic, given in (("a", UP), ("b", DOWN)):
            world.scored(thumbs_label, topic, (given, 30), at=DAY + hour)
            world.scored(thumbs_label, topic, (given, 20), at=DAY)
            world.scored(thumbs_label, topic, (given, 25), at=BEFORE)

        monkeypatch.setattr(score_where, "MAX_TRACES", 150)
        found = _result(_where(auth_client, project, thumbs_label))
        assert (found["traces"], found["scored_traces"]) == (100, 100)
        assert found["before_left_out"] is False
        assert found["keys"][0]["values"][0]["before"] == {"n": 25, "value": 0.0}

        # The range alone fits: it is sorted without the period before.
        monkeypatch.setattr(score_where, "MAX_TRACES", 149)
        found = _result(_where(auth_client, project, thumbs_label))
        assert (found["status"], found["traces"]) == ("ok", 100)
        assert found["before_left_out"] is True
        assert "counted_from" not in found
        assert found["keys"][0]["values"][0]["before"] is None

        # Not even that: the newest, and since when.
        monkeypatch.setattr(score_where, "MAX_TRACES", 60)
        found = _result(_where(auth_client, project, thumbs_label))
        assert (found["status"], found["traces"]) == ("ok", 60)
        assert found["scored_traces"] == 100
        assert DAY < datetime.fromisoformat(found["counted_from"]) <= DAY + hour
        [low, high] = found["keys"][0]["values"]
        assert (low["now"]["n"], high["now"]["n"]) == (30, 30)
        assert low["items"] == {"traces": 30, "of_spans": 0}

    def test_it_says_that_a_period_before_with_too_many_scores_is_left_out(
        self, auth_client, project, thumbs_label, world, monkeypatch
    ):
        for topic, given in (("a", UP), ("b", DOWN)):
            world.scored(thumbs_label, topic, (given, 20), at=DAY + timedelta(hours=1))
            world.scored(thumbs_label, topic, (given, 1), at=DAY)
            world.scored(thumbs_label, topic, (given, 25), at=BEFORE)
        # The 42 of the range can be read, the 50 before it can't.
        monkeypatch.setattr(score_where.base, "SCORE_ANALYTICS_MAX_ROWS", 45)
        # All of the range is sorted, then its newest only.
        for most, traces in ((score_where.MAX_TRACES, 42), (40, 40)):
            monkeypatch.setattr(score_where, "MAX_TRACES", most)
            found = _result(_where(auth_client, project, thumbs_label))
            assert (found["status"], found["traces"]) == ("ok", traces)
            assert found["before_left_out"] is True
            assert found["keys"][0]["values"][0]["before"] is None

    def test_who_may_ask(self, auth_client, api_client, project, thumbs_label):
        assert _where(api_client, project, thumbs_label).status_code in (401, 403)
        response = auth_client.get(
            WHERE,
            {"project_id": str(uuid.uuid4()), "label_id": str(thumbs_label.id), **WEEK},
        )
        assert response.status_code == 404
        response = auth_client.get(
            WHERE,
            {"project_id": str(project.id), "label_id": str(uuid.uuid4()), **WEEK},
        )
        assert response.status_code == 404


def _sorted_by_topic(shares, before=None):
    """Every topic's traces, one answer each: {topic: (traces, thumbs up)}."""
    periods, values = [], {}
    for period in (shares, before or {}):
        numbers = {}
        for topic, (traces, up) in period.items():
            for index in range(traces):
                trace_id = f"{len(periods)}-{topic}-{index}"
                numbers[trace_id] = [float(index < up)]
                values.setdefault(topic, set()).add(trace_id)
        periods.append(numbers)
    prop = TraceProperty("topic", {k: frozenset(v) for k, v in values.items()})
    found = score_where.sort_by([prop], *periods)["values"]
    return {one["value"]: (one["differs"], one["moved"]) for one in found}


@pytest.mark.unit
def test_one_low_topic_does_not_put_the_others_above_the_rest():
    usual = {f"t{index}": (200, 150) for index in range(4)}
    low = {"Delivery": (300, 60)}
    assert _sorted_by_topic(low | usual) == {
        "Delivery": (True, False),
        **dict.fromkeys(usual, (False, False)),
    }
    # One that is high also without the low one is named beside it.
    found = _sorted_by_topic(low | usual | {"Sizing": (200, 194)})
    assert {topic for topic, (differs, _) in found.items() if differs} == {
        "Delivery",
        "Sizing",
    }


@pytest.mark.unit
def test_one_topic_that_fell_does_not_make_the_others_rise():
    before = {f"t{index}": (300, 210) for index in range(4)}
    found = _sorted_by_topic(
        {"Delivery": (300, 60), **before}, {"Delivery": (300, 210), **before}
    )
    assert {topic for topic, (_, moved) in found.items() if moved} == {"Delivery"}


@pytest.mark.unit
def test_a_page_on_which_nothing_happened_seldom_names_anything():
    """One in a hundred is what the bar allows, whatever the number of topics:
    counted on pages made with dice, three answers on every other trace."""
    dice = random.Random(3)
    named = 0
    for _ in range(400):
        now, before, topics = {}, {}, {}
        for period in (now, before):
            for _ in range(280):
                trace_id = str(len(topics))
                topics[trace_id] = dice.randrange(7)
                good = dice.random() < 0.65
                period[trace_id] = [
                    float(dice.random() < (0.9 if good else 0.2))
                    for _ in range(dice.choice((1, 1, 3)))
                ]
        values: dict[str, set[str]] = {}
        for trace_id, topic in topics.items():
            values.setdefault(f"t{topic}", set()).add(trace_id)
        prop = TraceProperty("topic", {k: frozenset(v) for k, v in values.items()})
        found = score_where.sort_by([prop], now, before)
        assert found["tried"] == 14
        named += any(one["differs"] or one["moved"] for one in found["values"])
    assert named <= 400 * 0.025
