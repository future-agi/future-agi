"""Explore "What moved this week" (E19 ``moved``, F152-F155).

The maths is tested as pure functions; ``compute`` runs with its reads
(config, topic, rows, measures, compare window) faked, so no database is
needed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.topics.explore import moved
from tracer.services.topics.first_seen import Seen

WEEK = (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 8, tzinfo=UTC))
PRIOR = (datetime(2026, 11, 24, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC))
DAY = (datetime(2026, 12, 7, tzinfo=UTC), datetime(2026, 12, 8, tzinfo=UTC))


def row(key, n, v, **extra):
    out = {
        "key": key,
        "topic_id": key,
        "name": f"Topic {key}",
        "n": n,
        "v": v,
        "measured": n if v is not None else 0,
        "hidden": False,
        "sorting": False,
        "expected_handoff": False,
        "np": False,
        "is_other": False,
    }
    out.update(extra)
    return out


def other(n, v):
    return row(None, n, v, topic_id=None, name="Other", is_other=True)


NOW = [
    row("a", 600, 0.60, name="Refund status"),
    row("b", 1000, 0.85, name="Track an order"),
    row("c", 400, 0.40, name="Cancel subscription"),
    other(100, 0.8),
]
PREV = [
    row("a", 600, 0.90, name="Refund status"),
    row("b", 1100, 0.86, name="Track an order"),
    other(150, 0.8),
]

CATALOG = {
    "default": "resolution_rate",
    "groups": [
        {
            "id": "builtin",
            "items": [
                {
                    "id": "resolution_rate",
                    "label": "Resolution rate",
                    "unit": "pct",
                    "higher_is_better": True,
                },
                {
                    "id": "ended_badly",
                    "label": "Ended badly",
                    "unit": "pct",
                    "higher_is_better": False,
                },
                {
                    "id": "latency_p95",
                    "label": "Latency p95",
                    "unit": "ms",
                    "higher_is_better": False,
                },
                {
                    "id": "cost_per_session",
                    "label": "Cost per session",
                    "unit": "usd",
                    "higher_is_better": False,
                },
            ],
        }
    ],
}


@pytest.fixture(autouse=True)
def no_cache(monkeypatch):
    monkeypatch.setattr(
        moved,
        "cache",
        SimpleNamespace(get=lambda key: None, set=lambda key, value, timeout: None),
    )
    monkeypatch.setattr(moved, "data_stamp", lambda project, lens: "stamp")


@pytest.fixture
def fakes(monkeypatch):
    state = SimpleNamespace(
        config=SimpleNamespace(status="live", unit="sessions", lenses=[]),
        topic=None,
        rows={WEEK: NOW, PRIOR: PREV},
        gathered=[],
        why_rows=[],
        why_error=None,
        matched=[],
        base=0.8,
        seen=Seen(at={"c": WEEK[0]}, history=PRIOR[0] - timedelta(days=30)),
        # Every session of the window before, and of the week.
        units=(2000, 2000),
    )

    def gather(project, config, row_lens, window, unit_ids, measure_id, topic_id=None):
        state.gathered.append(
            {
                "lens": row_lens,
                "window": window,
                "unit_ids": unit_ids,
                "measure": measure_id,
                "topic_id": topic_id,
            }
        )
        return [dict(r) for r in state.rows.get(tuple(window), [])]

    def topic_rows(project, lens, **kwargs):
        if state.why_error:
            raise state.why_error
        return state.why_rows

    def compare_window(project, window, compare):
        return {
            "mode": compare,
            "label": "Previous 7 days",
            "start": PRIOR[0],
            "end": PRIOR[1],
            "marker": None,
        }

    def matching(project_id, unit, filters, window):
        state.matched.append((project_id, unit, filters, window))
        return {"u1"}

    def unit_of(measure_id):
        for item in CATALOG["groups"][0]["items"]:
            if item["id"] == measure_id:
                return item["unit"]
        raise ValueError(measure_id)

    monkeypatch.setattr(moved, "load_config", lambda project: state.config)
    monkeypatch.setattr(moved, "load_topic", lambda project, topic_id: state.topic)
    monkeypatch.setattr(moved, "load_seen", lambda project, lens, ids: state.seen)
    monkeypatch.setattr(moved, "gather_rows", gather)
    monkeypatch.setattr(
        moved,
        "all_units",
        lambda project, unit, window, ids: state.units[window == WEEK],
    )
    monkeypatch.setattr(
        moved, "project_value", lambda project, config, window, unit_ids, m: state.base
    )
    monkeypatch.setattr(
        moved,
        "analytics",
        SimpleNamespace(compare_window=compare_window, topic_rows=topic_rows),
    )
    monkeypatch.setattr(
        moved,
        "measures",
        SimpleNamespace(
            catalog=lambda project, lens: CATALOG,
            unit_of=unit_of,
            higher_is_better=lambda m: m not in ("ended_badly", "latency_p95"),
        ),
    )
    monkeypatch.setattr(moved, "scope", SimpleNamespace(matching_unit_ids=matching))
    return state


def project():
    return SimpleNamespace(id=uuid.uuid4(), source="")


def run(**overrides):
    kwargs = {
        "lens": "want",
        "window": WEEK,
        "compare": "prev7",
        "measure_id": "resolution_rate",
        "unit_ids": None,
        "topic_id": None,
        "params": {"filters": []},
        "source": "live",
    }
    kwargs.update(overrides)
    return moved.compute(project(), **kwargs)


# --------------------------------------------------------------------------
# Pure maths
# --------------------------------------------------------------------------


def test_decompose_steps_sum_to_the_change():
    res = moved.decompose(NOW + [], PREV + [row("d", 90, 0.7)])
    total = sum(s["d"] for s in res["steps"])
    assert total == pytest.approx(res["end"] - res["start"], abs=1e-9)
    # every step is its rate part plus its volume part
    for step in res["steps"]:
        assert step["d"] == pytest.approx(step["rate"] + step["volume"], abs=1e-12)


def test_a_topic_weighs_as_many_sessions_as_have_a_reading():
    """Votes on few sessions: the ends are the votes of every topic together,
    as the list counts them, not a mean of the topics by their sessions."""
    now = [row("a", 1000, 0.5, measured=40), row("b", 100, 0.1, measured=60)]
    prev = [row("a", 100, 0.2, measured=10), row("b", 2000, 0.1, measured=30)]
    res = moved.decompose(now, prev)
    assert res["end"] == pytest.approx((20 + 6) / 100)
    assert res["start"] == pytest.approx((2 + 3) / 40)
    assert sum(s["d"] for s in res["steps"]) == pytest.approx(res["end"] - res["start"])
    assert [(s["w"], s["w2"]) for s in res["steps"]] == [(0.4, 0.25), (0.6, 0.75)]
    assert moved.pull(now)["end"] == pytest.approx(0.26)
    assert moved.topic_pull(now, 0.3)["end"] == pytest.approx(0.26)


def test_decompose_new_topic_has_no_volume_part():
    res = moved.decompose(NOW, PREV)
    new = next(s for s in res["steps"] if s["key"] == "c")
    assert new["is_new"] is True
    assert new["volume"] == 0
    assert new["d"] == pytest.approx(new["w"] * (0.40 - res["start"]))


def test_decompose_keeps_a_topic_that_left():
    res = moved.decompose(NOW, PREV + [row("d", 90, 0.7)])
    gone = next(s for s in res["steps"] if s["key"] == "d")
    assert gone["w"] == 0.0
    assert gone["rate"] == 0.0
    assert gone["d"] == pytest.approx(gone["volume"])


def test_decompose_without_last_week_is_none():
    assert moved.decompose(NOW, []) is None
    assert moved.decompose(NOW, [row("a", 10, None)]) is None


def test_pull_steps_sum_to_zero():
    res = moved.pull(NOW)
    assert res["start"] == res["end"]
    assert sum(s["d"] for s in res["steps"]) == pytest.approx(0.0, abs=1e-12)
    # rows without a measure carry no weight
    res2 = moved.pull(NOW + [row("z", 500, None)])
    assert res2["start"] == pytest.approx(res["start"])


def step(key, d, **extra):
    return {**row(key, 100, 0.5, **extra), "d": d, "rate": d, "volume": 0.0}


def test_fold_names_big_steps_and_caps_them():
    steps = [
        step("a", -0.03),
        step("b", -0.02),
        step("small", -0.003),
        step("c", -0.01),
        step("d", 0.006),
        step("e", 0.007),
        step("f", 0.008),
        step("g", 0.009),
        step("hidden", -0.05, hidden=True),
        {**step(None, 0.04, is_other=True, name="Other"), "topic_id": None},
        step("sorting", 0.02, sorting=True),
    ]
    named, listed, unlisted = moved.fold(steps, -0.05, pct=True)
    assert len(named) == moved.CAP
    assert [s["key"] for s in named] == ["a", "b", "c", "g", "f", "e"]
    assert "small" in [s["topic_id"] for s in listed]
    assert "d" in [s["topic_id"] for s in listed]
    unlisted_keys = {s["key"] for s in unlisted}
    assert {"hidden", None, "sorting"} <= unlisted_keys
    named_keys = {s["key"] for s in named}
    assert not named_keys & {"hidden", None, "sorting"}


@pytest.mark.parametrize(
    "row_lens, sub, name, nothing",
    [
        ("want", False, "Other", False),
        ("short", False, "No problem, or in no topic", True),
        ("feel", False, "Showed no feeling, or in no topic", True),
        # Inside a topic, the ones in none of its sub-topics.
        ("feel", True, "Other", False),
    ],
)
def test_the_rest_says_what_most_of_it_is(row_lens, sub, name, nothing):
    rest = moved._row(None, 780, 0.49, 780, None, row_lens=row_lens, sub=sub)
    assert (rest["name"], rest["np"], rest["is_other"]) == (name, nothing, not nothing)


def test_fold_threshold_for_other_units_is_three_percent_of_the_change():
    steps = [step("a", 10.0), step("b", 0.2), step("c", 1.0)]
    named, listed, _unlisted = moved.fold(steps, 20.0, pct=False)
    assert [s["key"] for s in named] == ["a", "c"]
    assert [s["key"] for s in listed] == ["b"]


def test_round_steps_add_up_to_printed_end_minus_start():
    printed = moved.round_steps([-2.46, -2.14, -0.2], 74.8, 70.6, 1)
    assert sum(printed) == pytest.approx(-4.2, abs=1e-9)
    for value in printed:
        assert value * 10 == pytest.approx(round(value * 10), abs=1e-9)


def test_round_steps_negative_residual():
    printed = moved.round_steps([0.26, 0.26], 70.0, 70.4, 1)
    assert printed == [pytest.approx(0.2), pytest.approx(0.2)]
    printed = moved.round_steps([1.26, 1.24], 70.0, 72.0, 1)
    assert sum(printed) == pytest.approx(2.0, abs=1e-9)


def test_round_steps_whole_units():
    assert moved.round_steps([40.4, 49.6], 350, 440, 0) == [40, 50]


# --------------------------------------------------------------------------
# Answer and labels
# --------------------------------------------------------------------------


def named(*pairs):
    return [{"name": name, "value": value, "np": False} for name, value in pairs]


def test_answer_names_the_two_biggest_steps():
    out = moved.answer_for(
        "compare",
        named(
            ("Cancel subscription", -2.5), ("Refund status", -2.1), ("Promo code", 0.3)
        ),
        0.748,
        0.704,
        label="Resolution rate",
        unit="pct",
        hib=True,
    )
    assert out["text"] == "Resolution ↓4.4 · Cancel subscription + Refund status"
    assert out["tone"] == "bad"
    assert out["value"] == pytest.approx(-0.044)


def test_answer_barely_moved_under_one_and_a_half_points():
    out = moved.answer_for(
        "compare",
        named(("Cancel subscription", -0.6)),
        0.748,
        0.740,
        label="Resolution rate",
        unit="pct",
        hib=True,
    )
    assert out["text"] == "Resolution ↓0.8 · barely moved · Cancel subscription"


def test_answer_names_only_topics_that_moved_the_number_its_way():
    """A topic that rose is not named as what the fall came from, however
    large its step."""

    def text(*steps, start=0.381, end=0.343):
        out = moved.answer_for(
            "compare",
            named(*steps),
            start,
            end,
            label="Resolution rate",
            unit="pct",
            hib=True,
        )
        return out["text"]

    steps = (("Essays", 5.2), ("Code", -5.0), ("Explanations", -4.6), ("Drafts", 3.9))
    assert text(*steps) == "Resolution ↓3.8 · Code + Explanations"
    assert text(*steps, start=0.343, end=0.381) == "Resolution ↑3.8 · Essays + Drafts"
    # Only the small steps folded away went its way: none to name.
    assert text(("Essays", 5.2)) == "Resolution ↓3.8"
    assert text(("Essays", 5.2), ("Code", -0.3), end=0.375) == (
        "Resolution ↓0.6 · barely moved · Code"
    )


def test_answer_drops_the_second_name_past_eight_words():
    out = moved.answer_for(
        "compare",
        named(
            ("Change the delivery address on an order", -3.0), ("Refund status", -1.4)
        ),
        0.748,
        0.704,
        label="Resolution rate",
        unit="pct",
        hib=True,
    )
    assert out["text"] == "Resolution ↓4.4 · Change the delivery address on an order"


def test_answer_for_a_cost_is_neither_good_nor_bad():
    """Nothing tests a change of a cost against chance."""
    out = moved.answer_for(
        "compare",
        named(("Refund status", -0.002)),
        0.05,
        0.046,
        label="Cost per session",
        unit="usd",
        hib=False,
    )
    assert out["text"] == "Cost per session ↓$0.004 · Refund status"
    assert out["tone"] == "neutral"


def test_pull_answer():
    out = moved.answer_for(
        "pull",
        named(("Refund status", -1.2), ("Promo code", -0.8), ("Track an order", 1.5)),
        0.7,
        0.7,
        label="Resolution rate",
        unit="pct",
        hib=True,
    )
    assert out == {
        "text": "Pulled down most by Refund status, Promo code",
        "value": None,
        "tone": "neutral",
    }
    out = moved.answer_for(
        "pull",
        named(("Track an order", 1.5)),
        0.7,
        0.7,
        label="Resolution rate",
        unit="pct",
        hib=True,
    )
    assert out["text"] == "No topic far from average"


def test_pull_answer_never_names_an_expected_hand_off():
    steps = named(("Cancel subscription", -2.4), ("Change delivery", -1.3))
    steps.insert(0, {"name": "Talk to a human", "value": -2.6, "np": False})
    steps[0]["expected_handoff"] = True
    out = moved.answer_for(
        "pull", steps, 0.7, 0.7, label="Resolution rate", unit="pct", hib=True
    )
    assert out["text"] == "Pulled down most by Cancel subscription, Change delivery"


def test_no_before_names_the_compare():
    assert moved.no_before_note("prev7", None) == "Nothing last week to compare with"
    assert (
        moved.no_before_note("prev30", None)
        == "Nothing in the previous 30 days to compare with"
    )
    release = {"marker": {"name": "Prompt v2.4"}}
    assert (
        moved.no_before_note("release:m1", release)
        == "Nothing before Prompt v2.4 to compare with"
    )


def test_labels():
    assert moved.labels_for("prev7", {}, WEEK) == (
        "Last week",
        "This week",
        "What moved this week",
    )
    # Previous 30 days is the 30 days before the window, whatever its length.
    assert moved.labels_for("prev30", {}, WEEK)[0] == "Last 30 days"
    month = (WEEK[1] - timedelta(days=30), WEEK[1])
    assert moved.labels_for("prev30", {}, month)[0] == "Last 30 days"
    marker = {
        "label": "Before Prompt v2.4",
        "marker": {"id": "m1", "name": "Prompt v2.4"},
    }
    assert moved.labels_for("release:m1", marker, WEEK)[0] == "Before Prompt v2.4"
    assert moved.labels_for("prev7", {}, DAY)[1:] == ("Today", "What moved today")
    # A day is set against one day, never a whole week: the start step says
    # which day, from the compare window's label when it has one.
    assert moved.labels_for("prev7", {}, DAY) == (
        "Same day last week",
        "Today",
        "What moved today",
    )
    assert moved.labels_for("prev30", {}, DAY)[0] == "Last 30 days"
    half = (DAY[1] - timedelta(hours=12), DAY[1])
    span = {"label": "Same 12 hours last week", "marker": None}
    assert moved.labels_for("prev7", span, half)[0] == "Same 12 hours last week"
    assert moved.labels_for("release:m1", marker, DAY)[0] == "Before Prompt v2.4"


# --------------------------------------------------------------------------
# compute
# --------------------------------------------------------------------------


def test_bridge_cannot_draw(fakes):
    out = run(source="insights_report")
    assert out["state"] == "cannot_draw"
    assert out["note"] == "A report has no last week to compare with"
    assert out["items"] == []
    assert fakes.gathered == []


def test_topics_off_cannot_draw(fakes):
    fakes.config = SimpleNamespace(status="off", unit="sessions", lenses=[])
    assert run()["state"] == "cannot_draw"


def test_compare_mode_units_are_pinned(fakes):
    fakes.why_rows = [
        {
            "id": "a",
            "why": {"explanation_id": "e1", "cause": "Prompt v2.4", "clickable": True},
        }
    ]
    out = run()
    extra = out["extra"]
    assert extra["mode"] == "compare"
    assert extra["step_unit"] == "points"
    items = out["items"]
    start, end = items[0], items[-1]
    assert (start["kind"], start["name"]) == ("start", "Last week")
    assert (end["kind"], end["name"]) == ("end", "This week")
    # anchors are fractions with 3 decimals; so is the answer's value
    assert 0 < start["value"] < 1 and 0 < end["value"] < 1
    assert start["value"] == round(start["value"], 3)
    assert out["answer"]["value"] == pytest.approx(
        end["value"] - start["value"], abs=1e-6
    )
    # steps are points and add up to the printed change
    others = next((i for i in items if i["kind"] == "others"), None)
    children = set(others["children"]) if others else set()
    shown = [i for i in items if i["kind"] == "topic" and i["topic_id"] not in children]
    if others:
        shown.append(others)
    assert sum(i["value"] for i in shown) == pytest.approx(
        round(end["value"] * 100 - start["value"] * 100, 1), abs=1e-9
    )
    refund = next(i for i in items if i.get("topic_id") == "a")
    assert abs(refund["value"]) > 1  # points, not a fraction
    assert refund["why"]["cause"] == "Prompt v2.4"
    new = next(i for i in items if i.get("topic_id") == "c")
    assert new["is_new"] is True
    assert out["title"] == "What moved this week"
    assert out["scope_tag"] == "What users want · Resolution rate"
    assert out["answer"]["tone"] == "bad"


@pytest.mark.parametrize(
    "seen",
    [
        # First seen 40 days ago, and quiet last week.
        Seen(at={"c": WEEK[1] - timedelta(days=40)}, history=PRIOR[0]),
        # First seen this week, in a project with three days before it.
        Seen(at={"c": WEEK[0]}, history=WEEK[0] - timedelta(days=3)),
    ],
)
def test_a_step_is_new_only_when_its_topic_is(fakes, seen):
    """Its whole share of last week is missing all the same: ``before`` says
    there was none."""
    fakes.seen = seen
    fakes.rows = {WEEK: [*NOW, other(50, 0.7)], PRIOR: PREV[:2]}
    items = {i["name"]: i for i in run()["items"] if i["kind"] == "topic"}
    step = items["Cancel subscription"]
    assert step["is_new"] is False
    assert step["before"] is None and step["prev_share"] == 0
    assert step["parts"]["volume"] == 0
    assert not any(item["is_new"] for item in items.values())


def test_previous_30_days_starts_from_its_own_baseline(fakes, monkeypatch):
    # A seed whose sessions start a week before the window gives the same
    # start on prev7 and prev30; with 30 days of their own the start anchor
    # is theirs.
    month = (WEEK[0] - timedelta(days=30), WEEK[0])
    fakes.rows[month] = [
        row("a", 3000, 0.95, name="Refund status"),
        row("b", 4400, 0.70, name="Track an order"),
        other(600, 0.8),
    ]

    def compare_window(project, window, compare):
        start, end = month if compare == "prev30" else PRIOR
        return {
            "mode": compare,
            "label": "Last 30 days" if compare == "prev30" else "Previous 7 days",
            "start": start,
            "end": end,
            "marker": None,
            "scale": 7 / 30 if compare == "prev30" else 1,
        }

    monkeypatch.setattr(
        moved,
        "analytics",
        SimpleNamespace(compare_window=compare_window, topic_rows=lambda *a, **k: []),
    )
    week = run(compare="prev7")["items"][0]
    thirty = run(compare="prev30")["items"][0]

    assert [g["window"] for g in fakes.gathered] == [WEEK, PRIOR, WEEK, month]
    assert (week["kind"], week["name"]) == ("start", "Last week")
    assert (thirty["kind"], thirty["name"]) == ("start", "Last 30 days")
    # (3000 * 0.95 + 4400 * 0.70 + 600 * 0.8) / 8000 against last week's
    # (600 * 0.90 + 1100 * 0.86 + 150 * 0.8) / 1850.
    assert thirty["value"] == pytest.approx(0.801, abs=1e-9)
    assert week["value"] == pytest.approx(0.868, abs=1e-9)


def test_why_lookup_failure_leaves_why_empty(fakes):
    fakes.why_error = ImportError("why is not installed")
    out = run()
    assert all(i.get("why") is None for i in out["items"])
    assert out["state"] == "ok"


def test_compare_none_is_pull_from_the_project_average(fakes):
    out = run(compare="none")
    assert out["extra"]["mode"] == "pull"
    assert out["title"] == "What pulls the number"
    assert out["items"][0]["name"] == "Project average"
    assert not any(i["kind"] == "end" for i in out["items"])
    assert [g["window"] for g in fakes.gathered] == [WEEK]


def test_filter_without_a_before_falls_back_to_pull(fakes):
    out = run(unit_ids={"u1", "u2"}, params={})
    assert out["extra"]["mode"] == "pull"
    assert out["note"] == "With this filter there is no before to compare"
    assert [g["window"] for g in fakes.gathered] == [WEEK]


def test_filters_scope_last_week_too(fakes):
    filters = [
        {
            "column_id": "model",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["x"],
            },
        }
    ]
    out = run(unit_ids={"u1"}, params={"filters": filters})
    assert out["extra"]["mode"] == "compare"
    assert fakes.matched and fakes.matched[0][2] == filters
    assert fakes.matched[0][3] == PRIOR
    assert fakes.gathered[1]["unit_ids"] == {"u1"}


def test_non_additive_measure_is_forced_to_resolution(fakes):
    out = run(measure_id="latency_p95")
    assert out["scope_tag"] == "What users want · Resolution rate (this grouping)"
    assert out["extra"]["measure"]["id"] == "resolution_rate"
    assert {g["measure"] for g in fakes.gathered} == {"resolution_rate"}


def test_topic_on_short_counts_sessions(fakes):
    fakes.topic = SimpleNamespace(id="t-short", lens="short", status="active")
    fakes.rows = {
        WEEK: [row("s1", 300, 0.2), row("s2", 100, 0.3), other(40, 0.1)],
        PRIOR: [row("s1", 200, 0.2), row("s2", 120, 0.3), other(30, 0.1)],
    }
    out = run(lens="short", topic_id="t-short", measure_id="ended_badly")
    assert out["extra"]["mode"] == "count"
    assert out["extra"]["step_unit"] == "count"
    start, end = out["items"][0], out["items"][-1]
    assert (start["value"], end["value"]) == (350, 440)
    steps = [i for i in out["items"] if i["kind"] in ("topic", "others")]
    others = next((i for i in steps if i["kind"] == "others"), None)
    children = set(others["children"]) if others else set()
    shown = [i for i in steps if i["kind"] == "others" or i["topic_id"] not in children]
    assert all(isinstance(i["value"], int) for i in shown)
    assert sum(i["value"] for i in shown) == 90
    assert out["answer"]["text"].startswith("350 → 440 sessions (+26%)")
    assert all(g["topic_id"] == "t-short" for g in fakes.gathered)
    # Three days of last week are held: more than in those is no growth, and
    # fewer than in them are fewer all the same.
    fakes.seen = Seen(history=PRIOR[1] - timedelta(days=3))
    out = run(lens="short", topic_id="t-short", measure_id="ended_badly")
    assert out["answer"]["text"] == "350 → 440 sessions"
    assert out["answer"]["tone"] == "neutral"
    fakes.rows = {WEEK: fakes.rows[PRIOR], PRIOR: fakes.rows[WEEK]}
    out = run(lens="short", topic_id="t-short", measure_id="ended_badly")
    assert out["answer"]["text"].startswith("440 → 350 sessions (−20%)")
    assert out["answer"]["tone"] == "neutral"


def test_a_count_is_coloured_where_the_topic_grew_against_all_sessions(fakes):
    fakes.topic = SimpleNamespace(id="t-short", lens="short", status="active")
    fakes.rows = {WEEK: [row("s1", 150, 0.2)], PRIOR: [row("s1", 100, 0.2)]}

    def answer():
        return run(lens="short", topic_id="t-short", measure_id="ended_badly")["answer"]

    assert answer()["tone"] == "bad"
    assert answer()["text"].startswith("100 → 150 sessions (+50%)")
    # Every session rose as much: no larger a part of them.
    fakes.units = (2000, 3000)
    assert answer()["tone"] == "neutral"
    assert "(+50%, all sessions +50%)" in answer()["text"]
    fakes.rows = {WEEK: fakes.rows[PRIOR], PRIOR: fakes.rows[WEEK]}
    fakes.units = (2000, 2000)
    assert answer()["tone"] == "good"


def test_a_count_is_set_against_the_days_the_30_hold(fakes, monkeypatch):
    """Nine days before the week, as busy as it: the page's strip says so too."""
    month = (WEEK[0] - timedelta(days=30), WEEK[0])
    fakes.topic = SimpleNamespace(id="t-short", lens="short", status="active")
    fakes.rows = {WEEK: [row("s1", 84, 0.2)], month: [row("s1", 108, 0.2)]}
    fakes.seen = Seen(history=WEEK[0] - timedelta(days=9))
    # 2,000 sessions every day of the nine, and of the week.
    fakes.units = (18_000, 14_000)
    monkeypatch.setattr(
        moved.analytics,
        "compare_window",
        lambda project, window, compare: {
            "mode": compare,
            "label": "Previous 30 days",
            "start": month[0],
            "end": month[1],
            "marker": None,
            "scale": 7 / 30,
        },
    )
    monkeypatch.setattr(
        moved.analytics,
        "_held_scale",
        lambda project, config, compared, window: {
            **compared,
            "scale": 7 / 9,
            "days_with_data": 9,
        },
        raising=False,
    )
    out = run(
        lens="short",
        topic_id="t-short",
        measure_id="ended_badly",
        compare="prev30",
    )
    assert out["answer"]["text"] == "84 → 84 sessions (+0%)"
    fakes.rows[WEEK] = [row("s1", 168, 0.2)]
    out = run(
        lens="short",
        topic_id="t-short",
        measure_id="ended_badly",
        compare="prev30",
    )
    assert out["answer"]["text"].startswith("84 → 168 sessions (+100%)")
    # More than the 84 a week of the nine days, and fewer than their 108: it
    # grew, as all sessions fell.
    fakes.rows[WEEK] = [row("s1", 96, 0.2)]
    fakes.units = (18_000, 10_000)
    out = run(
        lens="short",
        topic_id="t-short",
        measure_id="ended_badly",
        compare="prev30",
    )
    assert out["answer"]["text"].startswith(
        "84 → 96 sessions (+14%, all sessions −29%)"
    )
    assert out["answer"]["tone"] == "bad"


def test_new_topic_pulls_from_the_project_average(fakes):
    fakes.topic = SimpleNamespace(id="t-new", lens="want", status="active")
    fakes.rows = {WEEK: [row("s1", 60, 0.5), row("s2", 40, 0.7)], PRIOR: []}
    out = run(topic_id="t-new")
    assert out["extra"]["mode"] == "pull"
    assert out["items"][0]["name"] == "Project average"
    assert out["items"][0]["value"] == pytest.approx(0.8)
    assert out["items"][-1]["name"] == "This topic"
    assert out["items"][-1]["value"] == pytest.approx(0.58)
    assert out["title"] == "Why it sits below average"


def test_topic_without_sub_topics_is_weak(fakes):
    fakes.topic = SimpleNamespace(id="t1", lens="want", status="active")
    fakes.rows = {WEEK: [other(50, 0.5)], PRIOR: [other(40, 0.6)]}
    out = run(topic_id="t1")
    assert out["state"] == "weak"
    assert out["note"] == "This topic has no sub-topics yet"


def test_backfilling_is_sorting(fakes):
    fakes.config = SimpleNamespace(status="backfilling", unit="sessions", lenses=[])
    assert run()["state"] == "sorting"
