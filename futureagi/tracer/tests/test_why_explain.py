"""Deciding the cause and confidence of a metric change: one cause, a cause
next to a part cause, two changes landed together, normal ups and downs, the
Likely cap, changes that came after the onset, open leads, the waterfall, each
part's share of the metric and the chance of noise. Pure logic, no database."""

import math
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.why import change_points, explain, lanes

ONSET = datetime(2026, 11, 25, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
NO_BAND = {"lo": None, "hi": None, "method": "none"}


def change(delta=-30.0, before=92.0, band=None):
    return {
        "onset": {
            "t": ONSET,
            "direction": "down" if delta < 0 else "up",
            "delta": delta,
            "p": 1e-6,
        },
        "segments": [
            {"start": ONSET - 72 * HOUR, "end": ONSET - HOUR, "mean": before},
            {"start": ONSET, "end": ONSET + 47 * HOUR, "mean": before + delta},
        ],
        "normal_band": band or NO_BAND,
        "is_noise": False,
    }


NOISE = {
    "onset": None,
    "segments": [{"start": ONSET - 72 * HOUR, "end": ONSET, "mean": 1200.0}],
    "normal_band": {"lo": 1100.0, "hi": 1300.0, "method": "same_weekday_4w"},
    "is_noise": True,
}


def sources(*missing, unavailable=()):
    """Every lane connected except ``missing`` and ``unavailable``."""
    skip = {*missing, *unavailable}
    claimed = {lane: "from fixtures" for lane in lanes.LANES if lane not in skip}
    return lanes.source_states(claimed, unavailable=unavailable)


def event(kind, at, label):
    return lanes.event(kind, label, at, label, "from fixtures")


def compared(effect, p=1e-6, balanced=True, n_with=840, n_without=160, **share):
    """A same-days comparison; with no ``share`` given it has none, and its
    part falls back to the with group's share of both groups' sessions."""
    return {
        "with": {"value": 91.0 + effect, "n": n_with},
        "without": {"value": 91.0, "n": n_without},
        "effect": effect,
        "p": p,
        "balance": {"balanced": balanced},
        **share,
    }


def states(result):
    return {row["source"]: row["state"] for row in result["sources"]}


def strip(**found):
    """The 8-lane strip: the given states, every other lane no change."""
    return {lane: found.get(lane, explain.NO_CHANGE) for lane in lanes.LANES}


def causes(result):
    return [row["state"] for row in result["sources"]].count(explain.CAUSE)


def check(result, check_id):
    return next(item for item in result["checks"] if item["id"] == check_id)


def one_in(result):
    """N of a "1 in N" chance of noise."""
    bucket = result["odds"]["bucket"]
    assert bucket.startswith("1 in ")
    return int(bucket.removeprefix("1 in ").replace(",", ""))


def adds_up(result):
    """Before plus every step and the rest lands on After."""
    steps = result["waterfall"]
    total = steps[0]["value"] + sum(step["d"] for step in steps[1:-1])
    return total == pytest.approx(steps[-1]["value"])


PROMPT = event("prompt", ONSET - 2 * HOUR + timedelta(minutes=10), "Prompt v2.4")
MODEL = event("model", ONSET - 3 * HOUR, "openai/gpt-5.1-mini")
EVAL = event("eval", ONSET + 48 * HOUR, "Tone v4")
RELEASE = event("agent", ONSET - 4 * HOUR, "Agent 1.9")
SEARCH = event("tool", ONSET - 5 * HOUR, "Search v2")


def one_cause(source_rows=None, prompt=None):
    comparisons = {
        PROMPT["id"]: prompt or compared(-35.0),
        MODEL["id"]: compared(-1.0, p=0.6),
    }
    return explain.explain(
        change(),
        sources() if source_rows is None else source_rows,
        [MODEL, PROMPT, EVAL],
        comparisons,
        metric="resolution",
    )


def overlap():
    """Two changes minutes apart that every run had, next to a release and a
    traffic change that fit only by timing, and a tool change after."""
    prompt = event("prompt", ONSET, "coder-v16")
    gateway = event("gateway", ONSET + 5 * MINUTE, "Long runs")
    events = [
        event("agent", ONSET - 48 * HOUR, "Agent 1.9"),
        event("traffic", ONSET - 38 * HOUR, "Fix CI"),
        prompt,
        gateway,
        event("tool", ONSET + 5 * HOUR, "GitHub limits"),
    ]
    # Every run had the new prompt, so there is nothing to compare against.
    everyone = {
        "with": {"value": 0.61, "n": 900},
        "without": {"value": None, "n": 0},
        "p": None,
    }
    result = explain.explain(
        change(delta=0.11, before=0.5), sources(), events, {prompt["id"]: everyone}
    )
    return prompt, gateway, result


def three_parts():
    """Three part causes whose gaps add up to more than the change."""
    each = compared(-24.0, n_with=500, n_without=500)
    comparisons = {SEARCH["id"]: each, RELEASE["id"]: each, PROMPT["id"]: each}
    events = [SEARCH, RELEASE, PROMPT]
    return explain.explain(change(), sources(), events, comparisons)


def labelled(*pairs):
    """A drop of 30 explained by changes with the given lanes and labels: one
    cause of 29.4 points, two parts of 10 and 8, or three equal parts held to
    10 each. With three, the first lands earliest."""
    times, gaps = {
        1: ((PROMPT,), (-35.0,)),
        2: ((PROMPT, MODEL), (-20.0, -16.0)),
        3: ((SEARCH, RELEASE, PROMPT), (-24.0, -24.0, -24.0)),
    }[len(pairs)]
    events = [
        event(kind, at["at"], label)
        for (kind, label), at in zip(pairs, times, strict=True)
    ]
    sizes = {"n_with": 500, "n_without": 500} if len(pairs) > 1 else {}
    comparisons = {
        e["id"]: compared(gap, **sizes) for e, gap in zip(events, gaps, strict=True)
    }
    return explain.explain(change(), sources(), events, comparisons)


def speech_and_traffic():
    """A traffic cause, a speech model part cause, and two changes after."""
    mix = event("traffic", ONSET - HOUR, "Spanish calls")
    speech = event("model", ONSET - 3 * HOUR, "nova-3-medical")
    events = [
        speech,
        mix,
        event("tool", ONSET + DAY, "SMS provider"),
        event("gateway", ONSET + 2 * DAY, "Cache rule"),
    ]
    comparisons = {
        mix["id"]: compared(-30.0, n_with=500, n_without=500),
        speech["id"]: compared(-6.0, n_with=500, n_without=500),
    }
    return explain.explain(change(), sources(), events, comparisons)


def test_one_change_that_separates_the_groups_is_the_one_cause():
    result = one_cause()
    assert states(result) == strip(
        prompt=explain.CAUSE, model=explain.NOT_IT, eval=explain.AFTER
    )
    assert causes(result) == 1
    assert result["cause_event_id"] == PROMPT["id"]
    assert result["family"] == explain.AGENT
    verdict = result["verdict"]
    assert verdict["kind"] == explain.CAUSE
    assert verdict["headline"] == "Prompt v2.4 · 29.4 of 30 points"
    assert verdict["sentence"].startswith(
        "Prompt v2.4 caused almost all of the drop: it landed Nov 24, 22:10 UTC, "
        "just before resolution started to drop"
    )
    assert result["replay_confirmed"] is False
    checks = {item["id"]: item["state"] for item in result["checks"]}
    assert checks == {
        "timing": explain.PASS,
        "same_days": explain.PASS,
        "replay": explain.NOT_AVAILABLE,
    }
    assert check(result, "same_days")["text"] == (
        "With it 56 vs without 91, same days, 840 vs 160 sessions."
    )


def test_a_cause_next_to_a_part_cause_names_only_the_cause():
    comparisons = {
        PROMPT["id"]: compared(-40.0, n_with=500, n_without=500),
        MODEL["id"]: compared(-10.0, n_with=500, n_without=500),
    }
    result = explain.explain(change(), sources(), [MODEL, PROMPT], comparisons)
    assert states(result) == strip(prompt=explain.CAUSE, model=explain.PARTLY)
    assert result["verdict"]["headline"] == "Prompt v2.4 · 20 of 30 points"
    assert "gpt" not in result["verdict"]["sentence"]
    assert [step["d"] for step in result["waterfall"][1:3]] == [-20.0, -5.0]


def test_the_waterfall_adds_up_from_before_to_after():
    result = one_cause()
    steps = result["waterfall"]
    assert steps[0] == {"kind": "anchor", "label": "Before", "value": 92.0}
    assert steps[1]["event_id"] == PROMPT["id"]
    assert steps[1]["d"] == pytest.approx(-35.0 * 0.84)
    assert steps[2]["kind"] == "rest" and steps[2]["leads"] is None
    assert steps[-1]["value"] == pytest.approx(62.0)
    assert adds_up(result)


def test_a_part_is_the_gap_times_the_share_of_the_whole_metric():
    # 840 vs 160 sessions reads as 84%, but the without group holds only the
    # template's other versions: the version had half of all the metric's
    # items on those days, so it explains 17.5 of the 30 points, not 29.4.
    result = one_cause(prompt=compared(-35.0, share=0.5))
    assert states(result)["prompt"] == explain.CAUSE
    assert result["verdict"]["headline"] == "Prompt v2.4 · 17.5 of 30 points"
    assert result["verdict"]["sentence"].startswith(
        "Prompt v2.4 caused about half of the drop"
    )
    steps = result["waterfall"]
    assert steps[1]["d"] == pytest.approx(-17.5)
    assert steps[2]["kind"] == "rest" and steps[2]["d"] == pytest.approx(-12.5)
    assert adds_up(result)
    # A share of the whole metric is used as it is.
    result = one_cause(prompt=compared(-35.0, share=1.0))
    assert result["waterfall"][1]["d"] == pytest.approx(-30.0)


def test_a_change_that_holds_none_of_the_metric_is_not_it():
    # Its groups differ the way the metric moved, but a share of 0 makes a
    # part of 0 points: it explains none of the drop, so it is no lead.
    result = one_cause(prompt=compared(-35.0, share=0.0))
    assert states(result) == strip(
        prompt=explain.NOT_IT, model=explain.NOT_IT, eval=explain.AFTER
    )
    verdict = result["verdict"]
    assert verdict["kind"] == explain.UNKNOWN
    assert verdict["headline"] == "Not sure yet"
    assert verdict["sentence"] == (
        "openai/gpt-5.1-mini and Prompt v2.4 landed just before it moved, but on "
        "the same days sessions that had them do not explain the drop."
    )
    assert result["confidence"] is None
    assert result["cause_event_id"] is None
    assert result["family"] is None
    assert result["odds"] is None
    assert [step for step in result["waterfall"] if step["kind"] == "step"] == []
    assert check(result, "same_days")["text"] == (
        "On the same days, sessions that had openai/gpt-5.1-mini and Prompt v2.4 "
        "do not explain the drop."
    )
    assert adds_up(result)
    # Next to a cause it is not a part cause either.
    comparisons = {
        MODEL["id"]: compared(-35.0),
        PROMPT["id"]: compared(-20.0, share=0.0),
    }
    result = explain.explain(change(), sources(), [MODEL, PROMPT], comparisons)
    assert states(result) == strip(model=explain.CAUSE, prompt=explain.NOT_IT)
    assert result["verdict"]["headline"] == "openai/gpt-5.1-mini · 29.4 of 30 points"
    steps = [step for step in result["waterfall"] if step["kind"] == "step"]
    assert [step["event_id"] for step in steps] == [MODEL["id"]]
    # Nor does it hide a change on another lane that was not compared.
    idle = {PROMPT["id"]: comparisons[PROMPT["id"]]}
    result = explain.explain(change(), sources(), [RELEASE, PROMPT], idle)
    assert states(result) == strip(prompt=explain.NOT_IT, agent=explain.NOT_TESTED)
    assert result["verdict"]["kind"] == explain.TIMING
    assert result["confidence"] == explain.TIMING_ONLY


def test_without_a_share_the_part_falls_back_to_the_sessions_that_had_it():
    absent = compared(-35.0)
    assert "share" not in absent
    for cmp in (absent, compared(-35.0, share=None)):
        result = one_cause(prompt=cmp)
        assert states(result)["prompt"] == explain.CAUSE
        assert result["waterfall"][1]["d"] == pytest.approx(-35.0 * 0.84)
        assert result["verdict"]["headline"] == "Prompt v2.4 · 29.4 of 30 points"


def test_a_share_out_of_range_or_not_a_number_reads_as_missing():
    for share in (1.5, -0.1, math.nan, math.inf, True, "0.5"):
        result = one_cause(prompt=compared(-35.0, share=share))
        assert states(result)["prompt"] == explain.CAUSE
        assert result["waterfall"][1]["d"] == pytest.approx(-35.0 * 0.84)


def test_parts_that_add_up_to_more_than_the_change_are_scaled_to_it():
    result = three_parts()
    assert states(result) == strip(
        prompt=explain.PARTLY, agent=explain.PARTLY, tool=explain.PARTLY
    )
    verdict = result["verdict"]
    assert verdict["kind"] == explain.PARTIAL
    assert verdict["headline"] == "Search v2 and 2 more · 30 of 30 points"
    assert "only part" not in verdict["sentence"]
    assert verdict["sentence"].endswith(
        "together they explain the drop, but none explains half of it."
    )
    steps = result["waterfall"][1:4]
    assert [step["d"] for step in steps] == [pytest.approx(-10.0)] * 3
    rest = result["waterfall"][-2]
    assert rest["d"] == 0.0 and rest["leads"] is None
    assert adds_up(result)
    # One gap a little over the change is held to it too.
    inside = event("prompt", ONSET + timedelta(minutes=30), "Prompt v2.5")
    comparisons = {inside["id"]: compared(-36.0)}
    result = explain.explain(change(), sources(), [inside], comparisons)
    assert result["verdict"]["headline"] == "Prompt v2.5 · 30 of 30 points"
    assert result["waterfall"][1]["d"] == pytest.approx(-30.0)
    assert result["waterfall"][-2]["d"] == 0.0


def test_every_headline_is_ten_words_or_fewer():
    halves = {
        PROMPT["id"]: compared(-20.0, n_with=500, n_without=500),
        RELEASE["id"]: compared(-16.0, n_with=500, n_without=500),
    }
    one = {PROMPT["id"]: halves[PROMPT["id"]]}
    a_cause = one_cause()
    about_half = speech_and_traffic()
    results = [
        a_cause,
        about_half,
        explain.explain(change(), sources(), [PROMPT], one),
        explain.explain(change(), sources(), [RELEASE, PROMPT], halves),
        three_parts(),
        overlap()[2],
        explain.explain(change(), sources(), [PROMPT, RELEASE]),
        explain.explain(change(), sources(), [PROMPT], {PROMPT["id"]: compared(9.0)}),
        explain.explain(NOISE, sources(), [], latest=1260.0),
        explain.explain(NOISE, sources(), [], latest=1400.0),
    ]
    for result in results:
        assert len(result["verdict"]["headline"].split()) <= 10, result["verdict"]
    # The share word reads in the sentence, never in the headline.
    assert "almost all of" in a_cause["verdict"]["sentence"]
    assert "about half of" in about_half["verdict"]["sentence"]
    for result in (a_cause, about_half):
        assert " of the " not in result["verdict"]["headline"]


def test_long_labels_are_cut_so_the_headline_stays_at_ten_words():
    # Labels shaped like the collectors' output: "{template name} {version}",
    # "{label} → {version}", "{label} removed from {version}", provider/model.
    template, six = "Support agent v2", "Customer refund triage agent prompt v7"
    moved, removed = "production → v3", "production removed from v3"
    model = "openai/gpt-5.1-mini"
    others = [("agent", "Agent 1.9"), ("model", model)]
    cases = [
        ([("prompt", template)], "Support agent v2 · 29.4 of 30 points"),
        ([("prompt", removed)], "production removed from v3 · 29.4 of 30 points"),
        ([("prompt", six)], "Customer refund triage agent prompt · 29.4 of 30 points"),
        (
            [("prompt", template), ("prompt", moved)],
            "Support agent + production · 18 of 30 points",
        ),
        (
            [("prompt", removed), ("model", model)],
            "production removed + openai/gpt-5.1-mini · 18 of 30 points",
        ),
        (
            [("prompt", six), ("model", model)],
            "Customer refund triage + openai/gpt-5.1-mini · 18 of 30 points",
        ),
        (
            [("prompt", template), *others],
            "Support agent and 2 more · 30 of 30 points",
        ),
        (
            [("prompt", removed), *others],
            "production removed and 2 more · 30 of 30 points",
        ),
        ([("prompt", six), *others], "Customer refund and 2 more · 30 of 30 points"),
    ]
    for pairs, headline in cases:
        result = labelled(*pairs)
        assert result["verdict"]["headline"] == headline
        assert len(headline.split()) <= 10
        # The full labels stay in the sentence and on the waterfall.
        assert pairs[0][1] in result["verdict"]["sentence"]
        steps = [step for step in result["waterfall"] if step["kind"] == "step"]
        assert [step["label"] for step in steps] == [label for _, label in pairs]


def test_the_chance_of_noise_reads_as_a_bucket():
    assert one_cause()["odds"] == {"p": 1e-6, "bucket": "< 1 in 10,000"}
    assert explain.odds(0.0005) == "1 in 1,000"
    assert explain.odds(0.005) == "1 in 100"
    assert explain.odds(0.03) == "1 in 20"
    # Above 0.05 it is "1 in N", with N from 2 to 20.
    assert explain.odds(0.051) == "1 in 20"
    assert explain.odds(0.3) == "1 in 3"
    assert explain.odds(0.9) == "1 in 2"


def test_the_likely_range_comes_from_both_groups_half_widths():
    cmp = compared(-35.0)
    cmp["with"]["ci"], cmp["without"]["ci"] = 1.5, 2.0
    result = one_cause(prompt=cmp)
    assert result["odds"]["bucket"] == "< 1 in 10,000"
    assert result["odds"]["range"] == pytest.approx(2.5)
    assert result["odds"]["half_widths"] == {"with": 1.5, "without": 2.0}


def test_very_likely_is_off_by_default():
    assert explain.VERY_LIKELY_ENABLED is False
    assert one_cause()["confidence"] == explain.LIKELY
    assert one_cause()["confidence_capped_by"] == []


def test_very_likely_needs_the_setting_and_every_lane_connected(monkeypatch):
    monkeypatch.setattr(explain, "VERY_LIKELY_ENABLED", True)
    assert one_cause()["confidence"] == explain.VERY_LIKELY


def test_a_cause_under_sixty_percent_stays_at_likely(monkeypatch):
    monkeypatch.setattr(explain, "VERY_LIKELY_ENABLED", True)
    most = {PROMPT["id"]: compared(-33.0, n_with=500, n_without=500)}
    result = explain.explain(change(), sources(), [PROMPT], most)
    assert result["cause_event_id"] == PROMPT["id"]
    assert result["confidence"] == explain.LIKELY


def test_a_lane_not_checked_caps_the_verdict_at_likely(monkeypatch):
    monkeypatch.setattr(explain, "VERY_LIKELY_ENABLED", True)
    not_connected = one_cause(sources("kb"))
    assert states(not_connected)["kb"] == explain.NOT_CONNECTED
    assert not_connected["confidence"] == explain.LIKELY
    # The verdict says why it is capped.
    assert not_connected["confidence_capped_by"] == ["kb"]
    # A lane whose read ran out of budget was not checked either.
    unread = one_cause(sources(unavailable=("tool",)))
    assert states(unread)["tool"] == explain.NOT_TESTED
    assert unread["confidence"] == explain.LIKELY
    assert unread["confidence_capped_by"] == ["tool"]


def test_a_lane_read_in_part_shows_the_change_it_has():
    found = [MODEL, PROMPT, EVAL, RELEASE]
    comparisons = {PROMPT["id"]: compared(-35.0), MODEL["id"]: compared(-1.0, p=0.6)}
    part = explain.explain(
        change(), sources(unavailable=("agent",)), found, comparisons
    )
    row = next(row for row in part["sources"] if row["source"] == "agent")
    assert row["event_id"] == RELEASE["id"]
    assert row["word"].startswith("Agent 1.9")
    assert "agent" in part["confidence_capped_by"]
    # With no change to show it never reads "No change".
    none = explain.explain(
        change(), sources(unavailable=("agent",)), found[:-1], comparisons
    )
    words = {row["source"]: row["word"] for row in none["sources"]}
    assert words["agent"] == "Could not be read for this window"


def test_groups_that_are_not_alike_stay_at_likely(monkeypatch):
    monkeypatch.setattr(explain, "VERY_LIKELY_ENABLED", True)
    unlike = compared(-35.0, balanced=False)
    unlike["reweighted_effect"] = -25.0
    result = one_cause(prompt=unlike)
    assert result["cause_event_id"] == PROMPT["id"]
    assert result["confidence"] == explain.LIKELY
    # The part uses the gap after reweighting the groups to look alike.
    assert result["waterfall"][1]["d"] == pytest.approx(-25.0 * 0.84)
    assert check(result, "same_days")["text"].endswith(
        "The two groups are not alike, so this stays at Likely."
    )
    # Groups not checked for balance stay at Likely too.
    unknown = compared(-35.0)
    del unknown["balance"]
    for cmp in (unknown, compared(-35.0, balanced=None)):
        result = one_cause(prompt=cmp)
        assert result["cause_event_id"] == PROMPT["id"]
        assert result["confidence"] == explain.LIKELY
        assert check(result, "same_days")["text"].endswith(
            "The two groups were not checked for balance yet."
        )


def test_two_changes_in_the_same_hour_cannot_be_separated():
    prompt, gateway, result = overlap()
    assert states(result) == strip(
        prompt=explain.PARTLY,
        gateway=explain.PARTLY,
        agent=explain.NOT_TESTED,
        traffic=explain.NOT_TESTED,
        tool=explain.AFTER,
    )
    assert causes(result) == 0
    assert result["cause_event_id"] is None
    assert result["confidence"] == explain.CANT_SEPARATE
    verdict = result["verdict"]
    assert verdict["kind"] == explain.OVERLAP
    assert verdict["headline"] == "Can't separate yet: 2 changes landed together"
    assert verdict["sentence"] == (
        "coder-v16 and Long runs landed within an hour of each other, so no "
        "sessions ran with one and not the other. Together they account for "
        "the rise; only a replay could separate them."
    )
    assert result["family"] == explain.AGENT
    assert check(result, "same_days")["state"] == explain.FAIL
    # The step from the onset is large against the daily wobble.
    assert result["odds"] == {"p": 1e-6, "bucket": "< 1 in 10,000"}
    # Both changes share one step; nothing is left to an unrelated lane.
    joint = result["waterfall"][1]
    assert joint["kind"] == "joint"
    assert joint["label"] == "coder-v16 + Long runs"
    assert joint["event_ids"] == [prompt["id"], gateway["id"]]
    assert joint["sources"] == ["prompt", "gateway"]
    assert joint["d"] == pytest.approx(0.11)
    rest = result["waterfall"][-2]
    assert rest["d"] == 0.0 and rest["leads"] is None
    assert adds_up(result)


def test_changes_minutes_apart_across_an_hour_boundary_landed_together():
    prompt = event("prompt", ONSET - 2 * MINUTE, "coder-v16")
    gateway = event("gateway", ONSET + 3 * MINUTE, "Long runs")
    result = explain.explain(change(), sources(), [prompt, gateway])
    assert result["confidence"] == explain.CANT_SEPARATE
    # Each session ran one prompt version, so two prompts can still be split.
    other = event("prompt", ONSET + 3 * MINUTE, "coder-v17")
    result = explain.explain(change(), sources(), [prompt, other])
    assert result["confidence"] == explain.TIMING_ONLY
    # A change that was compared, even with no settled answer, did not land
    # together with an uncompared change minutes later.
    checked = event("prompt", ONSET - 30 * MINUTE, "coder-v18")
    later = event("gateway", ONSET - 25 * MINUTE, "Long runs v2")
    unsettled = {checked["id"]: compared(-35.0, p=0.03)}
    result = explain.explain(change(), sources(), [checked, later], unsettled)
    assert result["confidence"] == explain.TIMING_ONLY
    found = states(result)
    assert found["prompt"] == found["gateway"] == explain.NOT_TESTED


def test_a_new_kind_of_request_next_to_an_uncompared_change_stays_timing_only():
    """A new kind of request is never compared, and sessions do not run with
    or without one, so one Topics found minutes from an uncompared prompt
    change does not make the two land together."""
    prompt = event("prompt", ONSET - 30 * MINUTE, "coder-v16")
    cancel = event("traffic", ONSET - 25 * MINUTE, "Cancel subscription")
    result = explain.explain(change(), sources(), [prompt, cancel])
    assert result["verdict"]["kind"] == explain.TIMING
    assert result["confidence"] == explain.TIMING_ONLY
    found = states(result)
    assert found["prompt"] == found["traffic"] == explain.NOT_TESTED


def test_a_release_next_to_an_uncompared_change_stays_timing_only():
    """Nothing compares releases yet, so one minutes from an uncompared
    prompt change does not make the two land together."""
    prompt = event("prompt", ONSET - 30 * MINUTE, "coder-v16")
    release = event("agent", ONSET - 25 * MINUTE, "Agent 1.9")
    result = explain.explain(change(), sources(), [prompt, release])
    assert result["verdict"]["kind"] == explain.TIMING
    assert result["confidence"] == explain.TIMING_ONLY
    found = states(result)
    assert found["prompt"] == found["agent"] == explain.NOT_TESTED


def test_a_tool_change_next_to_an_uncompared_change_stays_timing_only():
    """Tool changes are never compared, so one minutes from an uncompared
    prompt change does not make the two land together."""
    prompt = event("prompt", ONSET - 30 * MINUTE, "coder-v16")
    slower = event("tool", ONSET - 25 * MINUTE, "Search v2")
    result = explain.explain(change(), sources(), [prompt, slower])
    assert result["verdict"]["kind"] == explain.TIMING
    assert result["confidence"] == explain.TIMING_ONLY
    found = states(result)
    assert found["prompt"] == found["tool"] == explain.NOT_TESTED


def test_every_run_of_changes_that_landed_together_is_marked():
    # Two runs, more than an hour apart, both at the break: the hour before
    # the onset and the onset's own hour.
    model = event("model", ONSET - HOUR, "openai/gpt-5.1-mini")
    docs = event("kb", ONSET - HOUR + 2 * MINUTE, "Docs index")
    prompt = event("prompt", ONSET + 10 * MINUTE, "coder-v16")
    gateway = event("gateway", ONSET + 15 * MINUTE, "Long runs")
    result = explain.explain(change(), sources(), [prompt, gateway, model, docs])
    assert states(result) == strip(
        model=explain.PARTLY,
        kb=explain.PARTLY,
        prompt=explain.PARTLY,
        gateway=explain.PARTLY,
    )
    assert result["confidence"] == explain.CANT_SEPARATE
    verdict = result["verdict"]
    assert verdict["headline"] == "Can't separate yet: 4 changes landed together"
    assert verdict["sentence"] == (
        "openai/gpt-5.1-mini and Docs index landed within an hour of each other, "
        "as did coder-v16 and Long runs, so no sessions ran with one and not the "
        "other. Together they account for the drop; only a replay could "
        "separate them."
    )
    # Both runs share the one step, in time order; nothing is left over.
    joint = result["waterfall"][1]
    assert joint["kind"] == "joint"
    assert joint["event_ids"] == [e["id"] for e in (model, docs, prompt, gateway)]
    assert joint["d"] == pytest.approx(-30.0)
    rest = result["waterfall"][-2]
    assert rest["d"] == 0.0 and rest["leads"] is None
    assert adds_up(result)


def test_changes_that_landed_together_take_the_family_of_the_first():
    prompt = event("prompt", ONSET - 25 * MINUTE, "coder-v16")
    tone = event("eval", ONSET - 30 * MINUTE, "Tone v4")
    # At the same minute, the lane's place in the strip breaks the tie. (A
    # new kind of request never lands together with anything, so a
    # knowledge base change stands in for the later lane.)
    docs = event("kb", ONSET - 25 * MINUTE, "Docs index")
    for ordered, family in (
        ([tone, prompt], explain.MEASUREMENT),
        ([prompt, docs], explain.AGENT),
    ):
        for events in (ordered, ordered[::-1]):
            result = explain.explain(change(), sources(), events)
            assert result["confidence"] == explain.CANT_SEPARATE
            assert result["family"] == family
            joint = result["waterfall"][1]
            assert joint["event_ids"] == [e["id"] for e in ordered]


def test_changes_that_landed_together_before_the_break_fit_only_by_timing():
    """Two uncompared changes minutes apart that landed hours before the
    number moved, with it level in between, are not what moved it: they fit
    by timing, as the design's 'Not sure yet' lists them, and nothing reads
    them as landing together. The same pair in the day before a day-bucket
    onset did reach the break."""
    model = event("model", ONSET - 16 * HOUR, "gpt-5.1 for product answers")
    prompt = event("prompt", ONSET - 16 * HOUR + 20 * MINUTE, "Product answers v3")
    result = explain.explain(
        change(delta=1495.0, before=3.0), sources(), [model, prompt]
    )
    assert result["verdict"]["kind"] == explain.TIMING
    assert result["confidence"] == explain.TIMING_ONLY
    assert result["family"] is None and result["cause_event_id"] is None
    found = states(result)
    assert found["model"] == found["prompt"] == explain.NOT_TESTED
    # The bucket before the onset's still counts: an hour before an hourly
    # onset, or the day before a daily one.
    near = [
        event("model", ONSET - 50 * MINUTE, "gpt-5.1 for product answers"),
        event("prompt", ONSET - 30 * MINUTE, "Product answers v3"),
    ]
    together = explain.explain(change(), sources(), near)
    assert together["verdict"]["kind"] == explain.OVERLAP
    daily = explain.explain(change(), sources(), [model, prompt], bucket="day")
    assert daily["verdict"]["kind"] == explain.OVERLAP
    assert daily["confidence"] == explain.CANT_SEPARATE


def test_a_version_folded_with_its_release_fits_from_when_the_release_landed():
    """Around a release marked at 23:59 whose prompt version the spans first
    show at 00:00, the version is the change at the split, not one that came
    after the number started to move."""
    marked = ONSET - MINUTE
    version = {
        **event("prompt", ONSET, "Prompt v2.4"),
        explain.FOLDED: {
            "kind": "agent",
            "id": "agent:v2.4",
            "label": "Prompt v2.4",
            "at": marked,
        },
    }
    around = change()
    around["onset"] = {**around["onset"], "t": marked}
    result = explain.explain(
        around, sources(), [version], {version["id"]: compared(-30.0)}
    )
    assert result["cause_event_id"] == version["id"]
    assert states(result)["prompt"] == explain.CAUSE
    assert explain.shipped_at(version) == marked
    # Not folded with a release, the same version came after the onset's hour.
    alone = event("prompt", ONSET, "Prompt v2.4")
    result = explain.explain(around, sources(), [alone])
    assert states(result)["prompt"] == explain.AFTER
    assert explain.shipped_at(alone) == ONSET


def test_changes_an_hour_apart_fit_only_by_timing():
    prompt = event("prompt", ONSET - HOUR, "coder-v16")
    gateway = event("gateway", ONSET, "Long runs")
    result = explain.explain(change(), sources(), [prompt, gateway])
    found = states(result)
    assert found["prompt"] == found["gateway"] == explain.NOT_TESTED
    assert result["confidence"] == explain.TIMING_ONLY
    assert result["verdict"]["kind"] == explain.TIMING
    assert result["cause_event_id"] is None
    assert result["family"] is None
    assert result["odds"] is None
    assert result["waterfall"][-2]["leads"] == {
        "state": explain.NOT_TESTED,
        "sources": ["prompt", "gateway"],
    }


def test_an_unchecked_change_is_not_hidden_behind_a_ruled_out_one():
    ruled_out = event("model", ONSET - 3 * HOUR, "openai/gpt-5.1")
    unchecked = event("model", ONSET - 2 * HOUR, "anthropic/claude-haiku-5-5")
    result = explain.explain(
        change(),
        sources(),
        [ruled_out, unchecked],
        {ruled_out["id"]: compared(-1.0, p=0.6)},
    )
    row = next(row for row in result["sources"] if row["source"] == "model")
    assert row["state"] == explain.NOT_TESTED
    assert row["event_id"] == unchecked["id"]
    # Only the change not compared yet is named as not compared.
    assert result["verdict"]["sentence"] == (
        "anthropic/claude-haiku-5-5 landed just before the number started to "
        "drop; we have no clear same-days comparison for it yet."
    )
    same_days = check(result, "same_days")
    assert same_days["state"] == explain.NOT_APPLICABLE
    assert same_days["text"] == (
        "No clear comparison yet for anthropic/claude-haiku-5-5. On the same "
        "days, sessions that had openai/gpt-5.1 do not show the drop."
    )


def test_a_gap_that_is_not_settled_keeps_the_change_open():
    unsettled = {PROMPT["id"]: compared(-35.0, p=explain.SAME_DAYS_ALPHA)}
    result = explain.explain(change(), sources(), [PROMPT], unsettled)
    assert states(result)["prompt"] == explain.NOT_TESTED
    assert result["cause_event_id"] is None
    assert result["confidence"] == explain.TIMING_ONLY
    assert result["family"] is None
    ruled_out = {PROMPT["id"]: compared(-35.0, p=explain.RULE_OUT_ALPHA)}
    result = explain.explain(change(), sources(), [PROMPT], ruled_out)
    assert states(result)["prompt"] == explain.NOT_IT
    assert result["confidence"] is None
    assert result["family"] is None


def test_a_few_sessions_side_by_side_do_not_rule_a_change_out():
    """One model took over from another within a day, so only that day has
    sessions of both: a gap the same way that a handful can't tell from chance
    leaves the switch an open lead. The same gap over many is ruled out."""

    def read(half_with, half_without, effect=-12.0):
        cmp = compared(effect, p=0.11, n_with=48, n_without=172, share=0.2)
        cmp["with"]["ci"], cmp["without"]["ci"] = half_with, half_without
        found = explain.explain(change(-27.0), sources(), [PROMPT], {PROMPT["id"]: cmp})
        return states(found)["prompt"], found

    state, found = read(12.6, 7.3)
    assert state == explain.NOT_TESTED
    assert found["confidence"] == explain.TIMING_ONLY
    text = check(found, "same_days")["text"]
    assert text.startswith("No clear comparison yet for")
    # Enough sessions to see half of the change, and they do not show it.
    assert read(1.0, 0.8)[0] == explain.NOT_IT
    # A gap so far the other way that its range holds no half of the drop.
    assert read(12.6, 7.3, effect=12.0)[0] == explain.NOT_IT


@pytest.mark.parametrize("effect", [0.0, 2.0])
def test_a_handful_with_no_gap_or_a_small_one_the_other_way_rule_nothing_out(effect):
    """Ten sessions of each model on the one day both ran read no gap, or a
    small one the other way, by chance alone, when the true one is the whole
    drop: a range that still holds half of it leaves the change open. Enough
    sessions with the same gap rule it out, and so do a few when nothing
    moved."""

    def read(half, delta=-27.0):
        cmp = compared(effect, p=0.9, n_with=10, n_without=10, share=0.5)
        cmp["with"]["ci"] = cmp["without"]["ci"] = half
        moved = change(delta) if delta else NOISE
        found = explain.explain(moved, sources(), [PROMPT], {PROMPT["id"]: cmp})
        return states(found)["prompt"]

    assert read(28.0) == explain.NOT_TESTED
    assert read(2.0) == explain.NOT_IT
    assert read(28.0, delta=0) == explain.NOT_IT


def test_a_change_that_never_held_enough_of_the_metric_is_ruled_out():
    """The widest gap the comparison leaves room for counts only for the part
    of the metric the change can hold: three sessions in ten that ran a
    version can't have moved half of it, however wide the range. One that
    went on to reach every session, whatever share of the first day it had,
    still can."""

    def read(later_share):
        cmp = compared(-5.0, p=0.4, share=0.3, later_share=later_share)
        cmp["with"]["ci"] = cmp["without"]["ci"] = 10.0
        found = explain.explain(change(-27.0), sources(), [PROMPT], {PROMPT["id"]: cmp})
        return states(found)["prompt"]

    assert read(0.3) == explain.NOT_IT
    assert read(1.0) == explain.NOT_TESTED
    # Not read how much it went on to hold.
    assert read(None) == explain.NOT_TESTED


def test_a_comparison_with_a_non_finite_p_or_gap_is_not_checked():
    # Nor is one with no sessions on a side.
    empty_sides = (
        compared(-35.0, n_without=0),
        compared(-35.0, n_with=0),
        compared(-35.0, n_with=0, n_without=0),
    )
    for cmp in (compared(-35.0, p=math.nan), compared(math.inf), *empty_sides):
        result = explain.explain(change(), sources(), [PROMPT], {PROMPT["id"]: cmp})
        assert states(result)["prompt"] == explain.NOT_TESTED
        assert result["confidence"] == explain.TIMING_ONLY


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, None])
@pytest.mark.parametrize("side", ["with", "without"])
def test_a_session_count_that_is_not_finite_leaves_the_change_unchecked(side, bad):
    cmp = compared(-35.0)
    cmp[side]["n"] = bad
    result = one_cause(prompt=cmp)
    assert states(result)["prompt"] == explain.NOT_TESTED
    assert result["cause_event_id"] is None
    assert result["confidence"] == explain.TIMING_ONLY
    assert result["odds"] is None


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, None])
@pytest.mark.parametrize("side", ["with", "without"])
def test_a_group_value_that_is_not_finite_is_left_out_of_the_text(side, bad):
    cmp = compared(-35.0)
    cmp[side]["value"] = bad
    # The comparison's own gap still holds.
    result = one_cause(prompt=cmp)
    assert states(result)["prompt"] == explain.CAUSE
    assert check(result, "same_days")["text"] == (
        "Sessions that had it differ by -35, same days, 840 vs 160 sessions."
    )
    # With no gap of its own, there is nothing to compare.
    del cmp["effect"]
    result = one_cause(prompt=cmp)
    assert states(result)["prompt"] == explain.NOT_TESTED
    assert result["confidence"] == explain.TIMING_ONLY


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, None, -1.5])
@pytest.mark.parametrize("side", ["with", "without"])
def test_a_half_width_that_is_not_valid_keeps_the_p_value(side, bad):
    cmp = compared(-35.0)
    cmp["with"]["ci"] = cmp["without"]["ci"] = 2.0
    cmp[side]["ci"] = bad
    result = one_cause(prompt=cmp)
    assert states(result)["prompt"] == explain.CAUSE
    assert result["odds"] == {"p": 1e-6, "bucket": "< 1 in 10,000"}
    # A half-width of zero is still a half-width.
    cmp[side]["ci"] = 0.0
    assert one_cause(prompt=cmp)["odds"]["range"] == pytest.approx(2.0)


def test_without_an_effect_the_gap_is_with_minus_without():
    # With 56 and without 91 on a drop: the gap points the way it moved.
    no_effect = compared(-35.0)
    del no_effect["effect"]
    result = one_cause(prompt=no_effect)
    assert states(result)["prompt"] == explain.CAUSE
    assert result["waterfall"][1]["d"] == pytest.approx(-35.0 * 0.84)


def test_a_gap_the_other_way_rules_the_change_out():
    other_way = {PROMPT["id"]: compared(10.0)}
    result = explain.explain(change(), sources(), [PROMPT], other_way)
    assert states(result)["prompt"] == explain.NOT_IT
    assert result["family"] is None
    assert result["verdict"]["sentence"] == (
        "Prompt v2.4 landed just before it moved, but on the same days sessions "
        "that had it do not show the drop."
    )
    same_days = check(result, "same_days")
    assert same_days["state"] == explain.FAIL
    assert "with and without" not in same_days["text"]


def test_normal_ups_and_downs_name_no_cause():
    model = event("model", ONSET - 5 * HOUR, "openai/gpt-5.1")
    old = event("tool", ONSET - 5 * DAY, "Search v2")
    later = event("kb", ONSET + 2 * HOUR, "Docs index")
    events = [old, model, PROMPT, later]
    comparisons = {PROMPT["id"]: compared(-35.0)}
    result = explain.explain(NOISE, sources(), events, comparisons, latest=1260.0)
    found = states(result)
    assert explain.CAUSE not in found.values()
    assert explain.PARTLY not in found.values()
    # Each change of the days read is named, however long before the last point
    # it landed: its lane never reads as unchanged. None was the cause, and
    # nothing came after a change that never started.
    assert found == strip(
        model=explain.NOT_TESTED, prompt=explain.NOT_IT, tool=explain.NOT_TESTED
    )
    tool = next(row for row in result["sources"] if row["source"] == "tool")
    assert tool["word"] == "Search v2, Nov 20, not checked"
    assert result["family"] == explain.NOISE
    assert result["confidence"] is None
    assert result["cause_event_id"] is None
    assert result["verdict"]["headline"] == "Not a real change"
    # The day and the range the run read, and the weekday and hour it was
    # read for.
    assert result["verdict"]["sentence"] == (
        "The number on Nov 25 is inside its normal range for a Wednesday at "
        "00:00 UTC, 1,100 to 1,300."
    )
    assert result["waterfall"] == []
    # 1260 sits 1.2 sd above the middle of 1100 to 1300.
    assert 2 <= one_in(result) <= 20
    assert result["odds"]["bucket"] == "1 in 4"
    assert (result["odds"]["lo"], result["odds"]["hi"]) == (1100.0, 1300.0)
    assert check(result, "timing")["text"] == (
        "It stays within its normal range, 1100 to 1300."
    )
    # Without a band there is no chance of noise to show.
    bandless = explain.explain({**NOISE, "normal_band": NO_BAND}, sources(), [])
    assert bandless["odds"] is None
    assert check(bandless, "timing")["text"] == (
        "It stays within its normal ups and downs."
    )
    # Nor a range to name: the sentence stays general.
    assert bandless["verdict"]["sentence"] == (
        "The number stays within its normal ups and downs."
    )


def test_normal_ups_and_downs_name_the_day_the_range_was_read_for():
    """A daily number read against the same weekday names the weekday, so
    a slow day reads as one; a range read from every point before names
    none. The limits are written in the series' unit."""
    weekday = {"lo": 3.1, "hi": 4.25, "method": "same_weekday_4w"}
    daily = explain.explain(
        {**NOISE, "normal_band": weekday},
        sources(),
        [],
        bucket="day",
        metric="error rate",
        latest=3.6,
        unit="%",
    )
    assert daily["verdict"]["sentence"] == (
        "Error rate on Nov 25 is inside its normal range for a Wednesday, 3.1% to 4.3%."
    )
    before = {"lo": 3.1, "hi": 4.25, "method": "before_change"}
    plain = explain.explain(
        {**NOISE, "normal_band": before},
        sources(),
        [],
        bucket="day",
        metric="error rate",
        latest=3.6,
        unit="%",
    )
    assert plain["verdict"]["sentence"] == (
        "Error rate on Nov 25 is inside its normal range, 3.1% to 4.3%."
    )


def test_a_normal_range_never_reads_below_what_its_unit_can_hold():
    """Mean ± 2 sd of a small, noisy cost reaches below zero; the range the
    answer prints is held at zero, and a rate's at 100, while the chance of
    noise and whether the last point is inside are read from the band."""
    raw = {"lo": -20.34, "hi": 22.69, "method": "before_change"}
    cost = explain.explain(
        {**NOISE, "normal_band": raw},
        sources(),
        [],
        bucket="day",
        metric="cost",
        latest=1.2,
        unit="USD",
    )
    assert cost["verdict"]["sentence"] == (
        "Cost on Nov 25 is inside its normal range, $0 to $22.69."
    )
    assert (cost["odds"]["lo"], cost["odds"]["hi"]) == (0.0, 22.69)
    assert cost["odds"]["p"] == explain._band_odds(raw, 1.2)["p"]
    assert cost["odds"]["inside"] is True
    rate = {"lo": 91.0, "hi": 103.5, "method": "before_change"}
    held = explain.explain(
        {**NOISE, "normal_band": rate}, sources(), [], latest=97.0, unit="%"
    )
    assert held["odds"]["hi"] == 100.0
    # A unit that is not known keeps the band as read.
    kept = explain.explain({**NOISE, "normal_band": raw}, sources(), [], latest=1.2)
    assert kept["odds"]["lo"] == -20.34


@pytest.mark.parametrize(
    ("unit", "lo", "hi", "latest", "limits"),
    [
        ("%", -42.0, 75.0, 0.0, "0 to 75"),
        ("%", 60.0, 118.0, 90.0, "60 to 100"),
        ("ms", -300.0, 1300.0, 500.0, "0 to 1300"),
        # explain.bounded clamps percentage bands to [0, 100] before formatting.
        ("%", 80.0, 140.0, 120.0, "80 to 100"),
        # The user sentiment runs from 1 to 5.
        ("score", 3.6, 5.4, 4.5, "3.6 to 5"),
        ("score", 0.6, 1.8, 1.2, "1 to 1.8"),
    ],
)
def test_the_normal_range_is_written_within_what_the_number_can_be(
    unit, lo, hi, latest, limits
):
    band = {"lo": lo, "hi": hi, "method": "before_change"}
    result = explain.explain(
        {**NOISE, "normal_band": band}, sources(), [], latest=latest, unit=unit
    )
    assert check(result, "timing")["text"] == (
        f"It stays within its normal range, {limits}."
    )
    # The printed bounds are clamped by explain.bounded; p and inside come from the raw band.
    assert result["odds"] == explain.bounded(explain._band_odds(band, latest), unit)


def test_a_lane_with_events_and_no_points_reads_its_last_change():
    empty = change_points.detect([])
    result = explain.explain(empty, sources(), [PROMPT])
    words = {row["source"]: row["word"] for row in result["sources"]}
    assert words["prompt"] == "Last change Nov 24"
    assert words["model"] == "No change"
    assert states(result) == strip()
    assert result["verdict"]["kind"] == explain.NOISE
    assert result["waterfall"] == []


def test_a_spike_outside_the_band_with_no_break_is_not_a_lasting_change():
    spike = explain.explain(NOISE, sources(), [], latest=1400.0)
    assert spike["verdict"]["kind"] == explain.NOISE
    assert spike["verdict"]["headline"] == "Not a lasting change"
    assert spike["verdict"]["sentence"] == (
        "The last point is outside its normal range, but no lasting change stands out."
    )
    # No chance of noise that would argue with the headline.
    assert spike["odds"] is None
    assert check(spike, "timing")["state"] == explain.PASS
    assert check(spike, "timing")["text"].startswith(
        "The last point is outside its normal range, 1100 to 1300"
    )


def test_a_flat_band_reads_any_other_value_as_not_noise():
    flat = {"lo": 100.0, "hi": 100.0, "method": "same_weekday_4w"}
    off = explain._band_odds(flat, 140.0)
    assert (off["p"], off["bucket"], off["inside"]) == (0.0, "< 1 in 10,000", False)
    on = explain._band_odds(flat, 100.0)
    assert (on["p"], on["bucket"], on["inside"]) == (1.0, "1 in 2", True)
    spike = explain.explain({**NOISE, "normal_band": flat}, sources(), [], latest=140.0)
    assert spike["verdict"]["headline"] == "Not a lasting change"
    assert spike["odds"] is None


def test_a_break_inside_the_normal_band_is_still_a_change():
    band = {"lo": 80.0, "hi": 100.0, "method": "same_weekday_4w"}
    small = change(delta=-5.0, band=band)
    # Two days before the onset still fits: the window is anchored on it.
    model = event("model", ONSET - 2 * DAY, "openai/gpt-5.1")
    comparisons = {PROMPT["id"]: compared(-35.0)}
    events = [model, PROMPT]
    # The change-point test found a break, so the band does not overrule it.
    result = explain.explain(small, sources(), events, comparisons, latest=90.0)
    assert result["verdict"]["kind"] == explain.CAUSE
    assert result["cause_event_id"] == PROMPT["id"]
    assert states(result) == strip(prompt=explain.CAUSE, model=explain.NOT_TESTED)
    assert result["odds"]["bucket"] == "< 1 in 10,000"
    # The part is held to the size of the change.
    assert result["verdict"]["headline"] == "Prompt v2.4 · 5 of 5 points"
    assert adds_up(result)


def test_a_change_after_the_onset_is_never_the_cause():
    late = event("prompt", ONSET + 2 * HOUR, "Prompt v2.5")
    comparisons = {late["id"]: compared(-36.0)}
    result = explain.explain(change(), sources(), [late], comparisons)
    assert states(result)["prompt"] == explain.AFTER
    assert result["cause_event_id"] is None
    assert result["confidence"] is None
    assert result["checks"][0]["state"] == explain.FAIL
    # The sentence names the change after, never "nothing changed".
    assert result["verdict"]["headline"] == "Not sure yet"
    assert result["verdict"]["sentence"] == (
        "No change we track landed in the 3 days before the drop, but Prompt v2.5 "
        "landed after it started."
    )
    # On a daily series the same change lands inside the onset's bucket.
    daily = explain.explain(change(), sources(), [late], comparisons, bucket="day")
    assert daily["cause_event_id"] == late["id"]


def test_with_no_change_in_time_the_sentence_says_what_was_not_seen():
    # "Nothing we track changed" only when every lane was read and quiet.
    quiet = explain.explain(change(), sources(), [])
    assert quiet["verdict"]["headline"] == "Not sure yet"
    assert quiet["verdict"]["sentence"] == "Nothing we track changed around Nov 25."
    head = "No change we could see landed in the 3 days before the drop, but "
    unread = explain.explain(change(), sources(unavailable=("prompt",)), [])
    assert states(unread)["prompt"] == explain.NOT_TESTED
    assert unread["verdict"]["headline"] == "Not sure yet"
    assert unread["verdict"]["sentence"] == f"{head}1 source could not be read."
    missing = explain.explain(change(), sources("kb"), [])
    assert states(missing)["kb"] == explain.NOT_CONNECTED
    assert missing["verdict"]["sentence"] == f"{head}1 source is not connected."
    # A lane read without one of its parts is no lane read whole: its own
    # word says what was not checked.
    in_part = [
        {**row, "unchecked": ["speech"]} if row["source"] == "model" else row
        for row in sources()
    ]
    partly = explain.explain(change(), in_part, [])
    assert partly["verdict"]["sentence"] == (
        f"{head}1 source could only be read in part."
    )
    [model_row] = [r for r in partly["sources"] if r["source"] == "model"]
    assert model_row["state"] == explain.NO_CHANGE
    assert model_row["word"] == "No change · speech models not checked"
    # A change after the onset counts even when its comparison rules it out,
    # and many changes and lanes read as the first and counts.
    ruled_out = event("model", ONSET + DAY, "Model A/B")
    late = [
        event("gateway", ONSET + 2 * DAY, "Cache rule"),
        ruled_out,
        event("prompt", ONSET + 2 * HOUR, "Prompt v2.5"),
    ]
    blind = sources("kb", "eval", "traffic", unavailable=("tool",))
    worst = explain.explain(
        change(), blind, late, {ruled_out["id"]: compared(-0.5, p=0.7)}
    )
    assert states(worst)["model"] == explain.NOT_IT
    assert worst["verdict"]["headline"] == "Not sure yet"
    assert worst["verdict"]["sentence"] == (
        f"{head}Prompt v2.5 and 2 more landed after it started, 1 source could "
        "not be read and 3 sources are not connected."
    )
    only_ruled_out = explain.explain(
        change(), sources(), [ruled_out], {ruled_out["id"]: compared(-0.5, p=0.7)}
    )
    assert only_ruled_out["verdict"]["sentence"] == (
        "No change we track landed in the 3 days before the drop, but Model A/B "
        "landed after it started."
    )


def test_a_change_after_the_onset_with_no_effect_is_not_it():
    ab = event("model", ONSET + DAY, "Model A/B")
    route = event("gateway", ONSET + 2 * HOUR, "Long-run route")
    sandbox = event("tool", ONSET - 5 * DAY, "Go sandbox")
    comparisons = {
        PROMPT["id"]: compared(-35.0),
        ab["id"]: compared(-0.5, p=0.7),
        route["id"]: compared(-6.0, p=0.03),
        sandbox["id"]: compared(0.2, p=0.8),
    }
    events = [sandbox, PROMPT, route, ab]
    result = explain.explain(change(), sources(), events, comparisons)
    assert states(result) == strip(
        prompt=explain.CAUSE,
        model=explain.NOT_IT,
        gateway=explain.AFTER,
        tool=explain.NOT_IT,
    )
    assert result["cause_event_id"] == PROMPT["id"]


def test_a_change_inside_the_onset_hour_still_fits():
    inside = event("prompt", ONSET + timedelta(minutes=30), "Prompt v2.5")
    comparisons = {inside["id"]: compared(-36.0)}
    result = explain.explain(change(), sources(), [inside], comparisons)
    assert states(result)["prompt"] == explain.CAUSE
    # Its part is held to the whole change, "30 of 30 points", so the
    # sentence says all of it, not almost all.
    assert result["verdict"]["headline"] == "Prompt v2.5 · 30 of 30 points"
    assert result["verdict"]["sentence"].startswith(
        "Prompt v2.5 caused all of the drop: it landed Nov 25, 00:30 UTC, "
        "as the number started to drop"
    )
    assert check(result, "timing")["text"] == (
        "Prompt v2.5 landed as it moved on Nov 25, 00:00 UTC."
    )


@pytest.mark.parametrize(
    ("offset", "bucket"),
    [(37 * MINUTE, "hour"), (timedelta(0), "hour"), (10 * HOUR, "day")],
)
def test_a_change_from_the_next_bucket_on_came_after_an_off_boundary_onset(
    offset, bucket
):
    """An onset 37 minutes into its hour (a release between hours), on the
    hour, or partway through its day: a change before the end of the onset's
    own bucket fits, and one exactly at that end came after it, however far
    into the bucket the onset fell."""
    onset = ONSET + offset
    end = explain.bucket_end(onset, bucket)
    assert end == ONSET + explain.STEP[bucket]
    moved = change()
    moved["onset"] = {**moved["onset"], "t": onset}
    inside = event("prompt", end - MINUTE, "Prompt v2.5")
    edge = event("model", end, "openai/gpt-5.1")
    comparisons = {inside["id"]: compared(-36.0), edge["id"]: compared(-36.0)}
    result = explain.explain(moved, sources(), [inside, edge], comparisons, bucket)
    assert states(result) == strip(prompt=explain.CAUSE, model=explain.AFTER)
    assert result["cause_event_id"] == inside["id"]


def test_the_edges_of_the_timing_window():
    at_late = event("prompt", ONSET + HOUR, "Prompt v2.5")
    at_early = event("model", ONSET - 3 * DAY, "openai/gpt-5.1")
    too_early = event("tool", ONSET - 3 * DAY - MINUTE, "Search v2")
    events = [too_early, at_early, at_late]
    result = explain.explain(change(), sources(), events)
    assert states(result) == strip(prompt=explain.AFTER, model=explain.NOT_TESTED)
    tool = next(row for row in result["sources"] if row["source"] == "tool")
    assert tool["word"] == "Nothing near Nov 25 · last change Nov 21"


def test_parts_that_each_explain_under_half_are_partly():
    halves = {
        PROMPT["id"]: compared(-20.0, n_with=500, n_without=500),
        MODEL["id"]: compared(-16.0, n_with=500, n_without=500),
    }
    result = explain.explain(change(), sources(), [MODEL, PROMPT], halves)
    found = states(result)
    assert found["prompt"] == found["model"] == explain.PARTLY
    assert result["cause_event_id"] is None
    verdict = result["verdict"]
    assert verdict["kind"] == explain.PARTIAL
    assert verdict["headline"] == (
        "Prompt v2.4 + openai/gpt-5.1-mini · 18 of 30 points"
    )
    assert verdict["sentence"].endswith("but they explain only part of the drop.")
    assert result["confidence"] == explain.LIKELY
    assert [step["d"] for step in result["waterfall"][1:3]] == [-10.0, -8.0]


@pytest.mark.parametrize(
    ("gap", "shown"),
    [(-29.94, "29.9"), (-29.96, "30"), (-29.98, "30"), (-29.999, "30")],
)
def test_a_partial_sentence_reads_the_points_its_headline_prints(gap, shown):
    # Two equal parts, each just under half of the drop of 30; from a gap of
    # -29.96 on, together they print as the whole change.
    each = compared(gap, n_with=500, n_without=500)
    comparisons = {PROMPT["id"]: each, MODEL["id"]: each}
    result = explain.explain(change(), sources(), [MODEL, PROMPT], comparisons)
    verdict = result["verdict"]
    assert verdict["kind"] == explain.PARTIAL
    assert verdict["headline"].endswith(f" · {shown} of 30 points")
    if shown == "30":
        assert "only part" not in verdict["sentence"]
        assert verdict["sentence"].endswith(
            "together they explain the drop, but none explains half of it."
        )
    else:
        assert verdict["sentence"].endswith("but they explain only part of the drop.")
    assert adds_up(result)


def test_parts_that_tie_go_to_the_first_change_whatever_the_input_order():
    tone = event("eval", ONSET - 3 * HOUR, "Tone v4")
    # Two halves of the change, and two gaps scaled down to two halves.
    for effect in (-30.0, -40.0):
        each = compared(effect, n_with=500, n_without=500)
        comparisons = {tone["id"]: each, PROMPT["id"]: each}
        for events in ([tone, PROMPT], [PROMPT, tone]):
            result = explain.explain(change(), sources(), events, comparisons)
            assert result["cause_event_id"] == tone["id"]
            assert result["family"] == explain.MEASUREMENT
            assert states(result) == strip(eval=explain.CAUSE, prompt=explain.PARTLY)
            steps = result["waterfall"][1:3]
            assert [step["event_id"] for step in steps] == [tone["id"], PROMPT["id"]]
            assert [step["d"] for step in steps] == [pytest.approx(-15.0)] * 2


def test_a_single_part_explains_part_of_the_change():
    one = {PROMPT["id"]: compared(-20.0, n_with=500, n_without=500)}
    verdict = explain.explain(change(), sources(), [PROMPT], one)["verdict"]
    assert verdict["headline"] == "Prompt v2.4 · 10 of 30 points"
    assert verdict["sentence"].endswith("but it explains only part of the drop.")


def test_a_changed_eval_is_the_cause_and_traffic_a_part_cause():
    tone = event("eval", ONSET - HOUR, "Tone v4")
    refund = event("traffic", ONSET - 2 * HOUR, "Refund status")
    prompt = event("prompt", ONSET - 20 * HOUR, "Prompt v2.4")
    events = [
        event("model", ONSET - DAY, "Model A/B"),
        prompt,
        event("tool", ONSET - 12 * HOUR, "Refund tool"),
        refund,
        tone,
        event("kb", ONSET + 4 * DAY, "Shipping FAQ"),
    ]
    comparisons = {
        tone["id"]: compared(-30.0),
        refund["id"]: compared(-8.0, n_with=500, n_without=500),
        prompt["id"]: compared(-0.5, p=0.7),
    }
    result = explain.explain(change(), sources(), events, comparisons)
    assert states(result) == strip(
        eval=explain.CAUSE,
        traffic=explain.PARTLY,
        prompt=explain.NOT_IT,
        kb=explain.AFTER,
        model=explain.NOT_TESTED,
        tool=explain.NOT_TESTED,
    )
    assert result["cause_event_id"] == tone["id"]
    assert result["family"] == explain.MEASUREMENT
    assert result["odds"]["bucket"] == "< 1 in 10,000"


def test_a_new_kind_of_request_is_the_cause_and_a_prompt_a_part_cause():
    cancel = event("traffic", ONSET - HOUR, "Cancel subscription")
    events = [
        event("tool", ONSET - 40 * HOUR, "Refund tool"),
        event("model", ONSET - 30 * HOUR, "Model A/B"),
        PROMPT,
        cancel,
        event("eval", ONSET + 2 * DAY, "Tone v4"),
        event("kb", ONSET + 3 * DAY, "Shipping FAQ"),
    ]
    comparisons = {
        cancel["id"]: compared(-30.0),
        PROMPT["id"]: compared(-10.0, n_with=500, n_without=500),
    }
    result = explain.explain(change(), sources(), events, comparisons)
    assert states(result) == strip(
        traffic=explain.CAUSE,
        prompt=explain.PARTLY,
        eval=explain.AFTER,
        kb=explain.AFTER,
        model=explain.NOT_TESTED,
        tool=explain.NOT_TESTED,
    )
    assert result["family"] == explain.USERS
    assert adds_up(result)


def test_a_release_is_the_cause_and_the_rest_points_at_the_lane_not_checked():
    release = event("agent", ONSET - 2 * HOUR, "Agent 1.9")
    sandbox = event("tool", ONSET - 5 * DAY, "Go sandbox")
    slowdown = event("model", ONSET - 6 * DAY, "Provider slowdown")
    events = [
        slowdown,
        sandbox,
        event("kb", ONSET - DAY, "Docs index"),
        release,
        event("prompt", ONSET + DAY, "coder-v16"),
        event("gateway", ONSET + 2 * DAY, "Long-run route"),
    ]
    cmp = compared(-30.0, n_with=700, n_without=300)
    cmp["with"]["ci"], cmp["without"]["ci"] = 1.5, 2.0
    comparisons = {
        release["id"]: cmp,
        sandbox["id"]: compared(-0.5, p=0.8),
        slowdown["id"]: compared(0.3, p=0.9),
    }
    result = explain.explain(change(), sources(), events, comparisons)
    assert states(result) == strip(
        agent=explain.CAUSE,
        tool=explain.NOT_IT,
        model=explain.NOT_IT,
        prompt=explain.AFTER,
        gateway=explain.AFTER,
        kb=explain.NOT_TESTED,
    )
    assert result["family"] == explain.AGENT
    rest = result["waterfall"][-2]
    assert rest["d"] == pytest.approx(-9.0)
    assert rest["leads"] == {"state": explain.NOT_TESTED, "sources": ["kb"]}
    assert result["odds"]["bucket"] == "< 1 in 10,000"
    assert result["odds"]["half_widths"] == {"with": 1.5, "without": 2.0}


def test_a_lane_quiet_all_window_reads_no_change_since_its_last_change():
    speech = event("model", ONSET - 3 * HOUR, "nova-3-medical")
    events = [
        speech,
        event("tool", ONSET + DAY, "SMS provider"),
        event("gateway", ONSET + 2 * DAY, "Cache rule"),
    ]
    result = explain.explain(
        change(),
        sources(),
        events,
        {speech["id"]: compared(-30.0)},
        last_change={"prompt": datetime(2026, 11, 12, 9, tzinfo=UTC)},
    )
    assert states(result) == strip(
        model=explain.CAUSE, tool=explain.AFTER, gateway=explain.AFTER
    )
    prompt = next(row for row in result["sources"] if row["source"] == "prompt")
    assert prompt["word"] == "No change since Nov 12"
    assert result["odds"]["bucket"] == "< 1 in 10,000"


def test_a_traffic_cause_with_a_speech_part_names_what_came_after():
    result = speech_and_traffic()
    assert states(result) == strip(
        traffic=explain.CAUSE,
        model=explain.PARTLY,
        tool=explain.AFTER,
        gateway=explain.AFTER,
    )
    assert causes(result) == 1
    assert result["family"] == explain.USERS
    # With no lane left unchecked, the rest points at the changes after.
    rest = result["waterfall"][-2]
    assert rest["d"] == pytest.approx(-12.0)
    assert rest["leads"] == {"state": explain.AFTER, "sources": ["tool", "gateway"]}


def test_a_gateway_cause_on_a_rise_is_the_one_cause():
    cache = event("gateway", ONSET - HOUR, "Cache rule")
    comparisons = {cache["id"]: compared(0.5, n_with=800, n_without=200)}
    result = explain.explain(
        change(delta=0.5, before=1.0),
        sources(),
        [cache],
        comparisons,
        metric="cache hits",
    )
    assert states(result) == strip(gateway=explain.CAUSE)
    assert causes(result) == 1
    assert result["family"] == explain.AGENT
    verdict = result["verdict"]
    assert verdict["headline"] == "Cache rule · 0.4 of 0.5 points"
    assert verdict["sentence"].startswith(
        "Cache rule caused most of the rise: it landed Nov 24, 23:00 UTC, just "
        "before cache hits started to rise"
    )
    assert adds_up(result)


def test_the_same_days_check_writes_levels_as_the_page_does_and_counts_whole():
    # 55.5% against 92%, on 10,608 and 1,872 sessions.
    big = {
        "with": {"value": 55.5, "n": 10608},
        "without": {"value": 92.0, "n": 1872},
        "effect": -36.5,
        "p": 1e-6,
        "balance": {"balanced": True},
    }
    comparisons = {PROMPT["id"]: big}
    result = explain.explain(change(), sources(), [PROMPT], comparisons, unit="%")
    assert check(result, "same_days")["text"] == (
        "With it 56% vs without 92%, same days, 10,608 vs 1,872 sessions."
    )
    # With no unit known a level of 10 or more is still a whole number.
    result = explain.explain(change(), sources(), [PROMPT], comparisons)
    assert check(result, "same_days")["text"] == (
        "With it 56 vs without 92, same days, 10,608 vs 1,872 sessions."
    )
    # Small levels keep their decimals; each unit is written as the page does.
    small = {
        **big,
        "with": {"value": 0.0423, "n": 10},
        "without": {"value": 0.0311, "n": 12},
        "effect": 0.0112,
    }
    cost = {PROMPT["id"]: small}
    rise = change(delta=0.01, before=0.03)

    def text_in(unit):
        found = explain.explain(rise, sources(), [PROMPT], cost, unit=unit)
        return check(found, "same_days")["text"]

    assert text_in("").startswith("With it 0.0423 vs without 0.0311,")
    assert text_in("USD").startswith("With it $0.042 vs without $0.031,")
    assert explain._in_unit(1260.4, "ms") == "1,260 ms"
    assert explain._in_unit(5.56, "%") == "5.6%"
    # Half up, as the page rounds, not to the even number.
    assert explain._in_unit(54.5, "%") == "55%"


def test_a_cause_that_prints_as_the_whole_change_caused_all_of_it():
    whole = {PROMPT["id"]: compared(-31.0, share=1.0)}
    result = explain.explain(change(delta=-31.0), sources(), [PROMPT], whole)
    assert result["verdict"]["headline"] == "Prompt v2.4 · 31 of 31 points"
    assert result["verdict"]["sentence"].startswith("Prompt v2.4 caused all of")
    # Just under the whole, the printed numbers differ, so it is almost all.
    most = {PROMPT["id"]: compared(-29.4, share=1.0)}
    result = explain.explain(change(), sources(), [PROMPT], most)
    assert result["verdict"]["headline"] == "Prompt v2.4 · 29.4 of 30 points"
    assert result["verdict"]["sentence"].startswith("Prompt v2.4 caused almost all")


def test_changes_that_share_a_label_are_named_once():
    # A release named as the prompt version it shipped, landed together.
    release = event("agent", PROMPT["at"], "Prompt v2.4")
    comparisons = {PROMPT["id"]: compared(-35.0)}
    result = explain.explain(change(), sources(), [PROMPT, release], comparisons)
    timing = check(result, "timing")["text"]
    assert timing.startswith("Prompt v2.4 landed just before it moved")
    assert "Prompt v2.4 and Prompt v2.4" not in timing
    # Fitting by timing only, the open leads name it once too.
    result = explain.explain(change(), sources(), [PROMPT, release])
    assert result["verdict"]["sentence"] == (
        "Prompt v2.4 landed just before the number started to drop; we have no "
        "clear same-days comparison for it yet."
    )


def test_a_release_folded_into_its_prompt_version_reads_as_that_change():
    landed = PROMPT["at"] + MINUTE
    folded = {
        **PROMPT,
        explain.FOLDED: {
            "kind": "agent",
            "id": "agent:Prompt v2.4:abc",
            "label": "Prompt v2.4",
            # A saved explanation keeps times as ISO text.
            "at": landed.isoformat(),
        },
    }
    comparisons = {PROMPT["id"]: compared(-35.0)}
    result = explain.explain(change(), sources(), [folded], comparisons)
    assert states(result) == strip(prompt=explain.CAUSE)
    agent = next(row for row in result["sources"] if row["source"] == "agent")
    assert agent["event_id"] is None
    assert agent["word"] == "Prompt v2.4, Nov 24 · same change as the prompt version"
    # A lane not connected still says so.
    result = explain.explain(change(), sources("agent"), [folded], comparisons)
    agent = next(row for row in result["sources"] if row["source"] == "agent")
    assert agent["state"] == explain.NOT_CONNECTED


def test_a_prompt_version_shipped_by_a_release_lands_when_the_release_did():
    def shipped(at):
        return {
            **PROMPT,
            explain.FOLDED: {
                "kind": "agent",
                "id": "agent:Prompt v2.4:abc",
                "label": "Prompt v2.4",
                "at": at.isoformat(),
            },
        }

    comparisons = {PROMPT["id"]: compared(-35.0)}
    # Saved at 22:10, shipped at 23:40: the sentence names the time the
    # chart's marker shows.
    later = PROMPT["at"] + 90 * MINUTE
    result = explain.explain(change(), sources(), [shipped(later)], comparisons)
    sentence = result["verdict"]["sentence"]
    assert "landed Nov 24, 23:40 UTC, just before" in sentence
    # A release after the onset would read as landing after it started, so
    # the version's own time stays.
    after = ONSET + 30 * MINUTE
    result = explain.explain(change(), sources(), [shipped(after)], comparisons)
    assert "landed Nov 24, 22:10 UTC, just before" in result["verdict"]["sentence"]


# ─── Two stretches of days set against each other ────────────────────────────
STRETCH = (ONSET - 7 * DAY, ONSET + 7 * DAY)
# Shipped on the first day of the earlier week, so both weeks ran it.
EARLY = event("prompt", ONSET - 6 * DAY, "Prompt v2")
# A tool that broke in the later week, which nothing compares.
BROKE = event("tool", ONSET + 4 * DAY, "Search errors up")


def across(events, comparisons, delta=-16.0, **given):
    """A question that sets a week against the one before it."""
    return explain.explain(
        change(delta, before=66.0),
        sources(),
        events,
        comparisons,
        bucket="day",
        metric="resolution",
        unit="%",
        stretch=STRETCH,
        **given,
    )


def ran(before, after, effect=-30.0, **given):
    """A same-days comparison with the share of each week that ran it."""
    shares = {"before": before, "after": after}
    return compared(effect, share=0.8, shares=shares, **given)


def test_a_change_both_weeks_ran_alike_does_not_explain_what_sets_them_apart():
    """A version four in five sessions ran in both weeks reads 30 points
    worse on the same days, and so did it the week before: the drop between
    them came from something else, the tool that broke in the later one."""
    result = across([EARLY, BROKE], {EARLY["id"]: ran(0.8, 0.8)})
    assert states(result) == strip(prompt=explain.NOT_IT, tool=explain.NOT_TESTED)
    assert result["cause_event_id"] is None
    assert result["verdict"]["kind"] == explain.TIMING
    assert result["verdict"]["sentence"].startswith("Search errors up landed")
    assert [step["kind"] for step in result["waterfall"]] == [
        "anchor",
        "rest",
        "anchor",
    ]
    row = next(row for row in result["sources"] if row["source"] == "prompt")
    assert row["reason"] == "Ran in 80% of sessions in both periods"

    alone = across([EARLY], {EARLY["id"]: ran(0.8, 0.76)})
    assert alone["verdict"]["sentence"] == (
        "Prompt v2 landed within the days compared, but about the same share of "
        "sessions ran it in both periods, so it does not explain the drop."
    )
    assert check(alone, "same_days")["text"] == (
        "About the same share of sessions ran Prompt v2 in both periods."
    )
    row = next(row for row in alone["sources"] if row["source"] == "prompt")
    assert row["reason"] == "Ran in 80% of sessions before and 76% after"


def test_a_change_explains_what_the_later_week_ran_more_of_it():
    """30 points worse, on half of the later week's sessions more than of the
    earlier one's: 15 of the 16 points, not 24 cut down to all 16."""
    result = across([EARLY], {EARLY["id"]: ran(0.3, 0.8)})
    assert result["cause_event_id"] == EARLY["id"]
    assert result["waterfall"][1]["d"] == pytest.approx(-15.0)
    assert adds_up(result)
    # New in the later week: its whole share.
    fresh = across([EARLY], {EARLY["id"]: ran(0.0, 0.5)})
    assert fresh["waterfall"][1]["d"] == pytest.approx(-15.0)


def test_a_change_the_later_week_ran_less_of_does_not_explain_a_drop():
    result = across([EARLY], {EARLY["id"]: ran(0.8, 0.3)})
    assert states(result)["prompt"] == explain.NOT_IT
    assert result["cause_event_id"] is None


def test_a_better_version_the_later_week_ran_less_of_explains_a_drop():
    """Prompt v2 reads 30 points better and went from 80% of the sessions to
    30%, back to the version before it: 15 of the 16 points, and the page
    says it is its going that moved the number."""
    result = across([EARLY], {EARLY["id"]: ran(0.8, 0.3, effect=30.0)})
    assert result["cause_event_id"] == EARLY["id"]
    assert result["verdict"] == {
        "kind": explain.CAUSE,
        "headline": "Prompt v2 ran less · 15 of 16 points",
        "sentence": (
            "Prompt v2 ran less in the later period (80% of sessions before, 30% "
            "after), which caused almost all of the drop: sessions that had it "
            "differ from sessions on the same days that did not."
        ),
    }
    step = result["waterfall"][1]
    assert (step["label"], step["d"]) == ("Prompt v2 ran less", pytest.approx(-15.0))
    assert adds_up(result)
    row = next(row for row in result["sources"] if row["source"] == "prompt")
    assert row["reason"] == (
        "Ran less in the later period: 80% of sessions before, 30% after"
    )
    # A part of it says so too, and a gap by chance alone stays ruled out.
    part = across([EARLY], {EARLY["id"]: ran(0.8, 0.6, effect=30.0)})
    assert part["verdict"]["kind"] == explain.PARTIAL
    assert part["verdict"]["sentence"].endswith(
        " Prompt v2 ran less in the later period (80% of sessions before, 60% after)."
    )
    chance = across([EARLY], {EARLY["id"]: ran(0.8, 0.3, effect=1.0, p=0.6)})
    assert states(chance)["prompt"] == explain.NOT_IT


def test_a_version_and_the_one_it_replaced_are_one_switch():
    """v3 took the place of the better v2: the drop is v3's, once, not half
    v3's and half v2's going."""
    later = event("prompt", ONSET + DAY, "Prompt v3")
    better = {EARLY["id"]: ran(0.8, 0.3, effect=30.0)}
    result = across([EARLY, later], {**better, later["id"]: ran(0.0, 0.5)})
    assert result["cause_event_id"] == later["id"]
    assert [step["d"] for step in result["waterfall"][1:-1]] == pytest.approx([-15, -1])

    # The two gaps are read from different days, so they rarely agree exactly.
    result = across(
        [EARLY, later], {**better, later["id"]: ran(0.0, 0.5, effect=-24.0)}
    )
    assert result["cause_event_id"] == later["id"]
    assert result["waterfall"][1]["d"] == pytest.approx(-12.0)

    # Of the sessions v2 lost, v3 took a fifth: the rest went back to v1. All
    # of them lost what v2 did, and v3 is not said to have taken its place.
    small = {later["id"]: ran(0.0, 0.1, effect=-5.0)}
    result = across([EARLY, later], {**better, **small})
    assert result["cause_event_id"] == EARLY["id"]
    assert [step["d"] for step in result["waterfall"][1:-1]] == pytest.approx([-15, -1])
    assert "took its place" not in result["verdict"]["sentence"]

    # A version of another template takes no session from this one.
    own = {**EARLY, "prompt_label": "support v2"}
    other = {**later, "prompt_label": "billing v3"}
    result = across([own, other], {**better, later["id"]: ran(0.0, 0.5, effect=30.0)})
    assert result["cause_event_id"] == EARLY["id"]

    # When neither moved the number that way, the older one says who took it.
    result = across(
        [EARLY, later],
        {EARLY["id"]: ran(0.8, 0.3), later["id"]: ran(0.0, 0.5, effect=30.0)},
    )
    row = next(row for row in result["sources"] if row["source"] == "prompt")
    assert (row["state"], row["reason"]) == (
        explain.NOT_IT,
        "Made way for Prompt v3: 80% of sessions before, 30% after",
    )


def test_a_better_version_replaced_by_one_no_better_than_the_old_explains_a_drop():
    """v1 kept a fifth of the sessions in both weeks. v2 reads 30 points
    better than it, and v3, which took all of v2's sessions, no better: v3
    shows no gap, and v2's going is the whole drop."""
    later = event("prompt", ONSET + DAY, "Prompt v3")
    found = {
        EARLY["id"]: ran(0.8, 0.0, effect=30.0),
        later["id"]: ran(0.0, 0.8, effect=0.0, p=0.9),
    }
    result = across([EARLY, later], found, delta=-24.0)
    assert result["cause_event_id"] == EARLY["id"]
    assert [step["d"] for step in result["waterfall"][1:-1]] == pytest.approx([-24, 0])
    assert result["verdict"]["headline"] == "Prompt v2 ran less · 24 of 24 points"
    assert result["verdict"]["sentence"] == (
        "Prompt v2 ran less in the later period (80% of sessions before, 0% after, "
        "as Prompt v3 took its place), which caused all of the drop: sessions that "
        "had it differ from sessions on the same days that did not."
    )
    row = next(row for row in result["sources"] if row["source"] == "prompt")
    assert (row["state"], row["reason"]) == (
        explain.CAUSE,
        "Ran less in the later period: 80% of sessions before, 0% after, as "
        "Prompt v3 took its place",
    )
    # A small gap of v3's own does not hide it, nor does one not compared.
    small = {**found, later["id"]: ran(0.0, 0.8, effect=-6.0)}
    result = across([EARLY, later], small, delta=-24.0)
    assert result["cause_event_id"] == EARLY["id"]
    assert result["waterfall"][1]["d"] == pytest.approx(-24.0)
    left = {"left_out": True, "shares": {"before": 0.0, "after": 0.8}}
    result = across([EARLY, later], {**found, later["id"]: left}, delta=-24.0)
    assert result["cause_event_id"] == EARLY["id"]


def outlived(own, lasted, at_most=None, kept=(), effect=-30.0, **given):
    """A same-days comparison of a change that later ones of its line followed:
    the share of each week that ran it, that had what it did for sure
    (``lasted``) and that may have (``at_most``)."""

    def pair(found):
        return dict(zip(("before", "after"), found, strict=True))

    read = ran(*own, effect=effect, **given)
    read["shares"].update(
        lasted=pair(lasted), at_most=pair(at_most or lasted), kept=list(kept)
    )
    return read


def test_a_change_holds_the_sessions_of_the_later_versions_that_kept_it():
    """v2 ran in a tenth of the later week and v3, built on it, in half: v2
    broke the number, so 18 points of the drop are its own. v3 shows the same
    gap against what ran before both, and is not a second cause."""
    later = event("prompt", ONSET + DAY, "Prompt v3")
    last = event("prompt", ONSET + 2 * DAY, "Prompt v4")
    more = event("prompt", ONSET + 3 * DAY, "Prompt v5")

    def answer(*followers, delta=-18.0):
        ids = [follower["id"] for follower in followers]
        found = {EARLY["id"]: outlived((0.0, 0.1), (0.0, 0.6), kept=ids)}
        found |= {key: ran(0.0, 0.5 / len(ids)) for key in ids}
        return across([EARLY, *followers], found, delta)

    result = answer(later)
    assert result["cause_event_id"] == EARLY["id"]
    assert [step["label"] for step in result["waterfall"][1:-1]] == [
        "Prompt v2",
        "Not explained",
    ]
    assert result["waterfall"][1]["d"] == pytest.approx(-18.0)
    assert result["verdict"]["sentence"].endswith(
        "that did not. Prompt v3 came after it and kept what it changed."
    )
    assert answer(later, last)["verdict"]["sentence"].endswith(
        " Prompt v3 and Prompt v4 came after it and kept what it changed."
    )
    assert answer(later, last, more)["verdict"]["sentence"].endswith(
        " Prompt v3 and 2 more came after it and kept what it changed."
    )
    # Never more than the number moved.
    assert answer(later, delta=-12.0)["waterfall"][1]["d"] == pytest.approx(-12.0)


def test_a_change_counts_only_the_later_versions_known_to_have_kept_it():
    """Too few sessions tell whether v3 kept what v2 did: v2's part is what it
    ran itself. When that alone points the way the number moved and the rest
    does not, nothing is said of it."""
    alone = outlived((0.0, 0.1), (0.0, 0.1), (0.0, 0.6))
    result = across([EARLY], {EARLY["id"]: alone})
    assert result["waterfall"][1]["d"] == pytest.approx(-3.0)

    # A better version that v3 replaced: it ran less only if v3 lost it.
    better = outlived((0.8, 0.0), (0.8, 0.0), (0.8, 0.8), effect=30.0)
    result = across([EARLY], {EARLY["id"]: better})
    assert states(result)["prompt"] == explain.NOT_TESTED
    assert result["verdict"]["kind"] == explain.TIMING
    # And did not where v3 kept it.
    better = outlived((0.8, 0.0), (0.8, 0.8), effect=30.0)
    result = across([EARLY], {EARLY["id"]: better})
    assert states(result)["prompt"] == explain.NOT_IT
    assert explain.ran_less(better) is False


def test_a_change_that_ran_alike_in_both_weeks_can_go_on_in_the_later_one():
    """A release of the night the two weeks meet, replaced the next evening,
    ran in as many sessions of each. The ones after it kept what it broke."""
    result = across([EARLY], {EARLY["id"]: outlived((0.1, 0.1), (0.1, 0.6))})
    assert result["cause_event_id"] == EARLY["id"]
    assert result["waterfall"][1]["d"] == pytest.approx(-15.0)


def test_a_change_with_no_share_of_each_week_stays_not_tested():
    result = across([EARLY], {EARLY["id"]: compared(-30.0, share=0.8)})
    assert states(result)["prompt"] == explain.NOT_TESTED
    assert result["verdict"]["kind"] == explain.TIMING


def test_changes_left_out_of_the_comparisons_are_counted_not_named():
    """More changes than are compared: the answer names those it looked at
    and says how many it did not, and two of the others that landed together
    are not called one change."""
    model = event("model", EARLY["at"] + 5 * MINUTE, "openai/gpt-5.1-mini")
    late = event("agent", ONSET + 3 * DAY, "Agent 1.9")

    def left(share):
        return {"left_out": True, "shares": {"before": 0.0, "after": share}}

    others = {EARLY["id"]: left(0.1), model["id"]: left(0.1)}
    found = {**others, late["id"]: ran(0.0, 0.5, p=0.03)}
    result = across([EARLY, model, late], found)
    assert result["verdict"]["kind"] == explain.TIMING
    assert result["verdict"]["sentence"] == (
        "Agent 1.9 landed within the days compared; we have no clear same-days "
        "comparison for it yet. 2 more changes were not compared."
    )
    assert check(result, "same_days")["text"] == (
        "No clear comparison yet for Agent 1.9. 2 more changes were not compared."
    )
    # Ruled out, all that was compared: the others are still open.
    found[late["id"]] = ran(0.0, 0.5, effect=20.0)
    result = across([EARLY, model, late], found)
    assert result["verdict"]["sentence"] == (
        "The changes compared do not show the drop. 2 more changes were not compared."
    )
    # One that both weeks ran alike needs no comparison to be ruled out.
    found[model["id"]] = {**left(0.4), "shares": {"before": 0.4, "after": 0.4}}
    result = across([EARLY, model, late], found)
    assert states(result)["model"] == explain.NOT_IT
    assert check(result, "same_days")["text"].endswith(
        "1 more change was not compared."
    )


def test_an_eval_that_scored_both_weeks_is_not_what_sets_them_apart():
    """The number is the Tone eval's pass rate. Its new version is the answer
    only where it took over between the two weeks; one that scored much of
    both is an open lead at most, beside the tool that broke."""
    tone = {
        **event("eval", ONSET - 6 * DAY, "Tone v4"),
        "diff": {"config_id": "tone", "version": 4},
    }

    def asked(before, after, *others):
        read = {tone["id"]: {"shares": {"before": before, "after": after}}}
        return across([tone, *others], read, eval_config_id="tone")

    both = asked(0.94, 1.0, BROKE)
    assert states(both) == strip(eval=explain.NOT_IT, tool=explain.NOT_TESTED)
    assert both["cause_event_id"] is None and both["family"] is None
    assert both["verdict"]["sentence"].startswith("Search errors up landed")
    row = next(row for row in both["sources"] if row["source"] == "eval")
    assert row["reason"] == "Scored 94% of sessions before and 100% after"
    assert asked(1.0, 1.0)["verdict"]["sentence"] == (
        "Tone v4 landed within the days compared, but about the same share of "
        "sessions had it in both periods, so it does not explain the drop."
    )

    took_over = asked(0.0, 0.9, BROKE)
    assert took_over["verdict"]["kind"] == explain.EVAL_CHANGED
    assert took_over["cause_event_id"] == tone["id"]
    for before, after in ((0.6, 1.0), (0.0, 0.3)):
        partly = asked(before, after)
        assert partly["verdict"]["kind"] == explain.TIMING
        assert states(partly)["eval"] == explain.NOT_TESTED


def test_changes_that_landed_together_explain_only_what_the_later_week_ran_more():
    """A version and a model that came in at once have no sessions with one
    and not the other. They are the change only where the later week ran more
    of them, never when both weeks did alike or it was not read."""
    model = event("model", EARLY["at"] + 5 * MINUTE, "openai/gpt-5.1-mini")

    def together(shares):
        alone = {"with": {"value": 50.0, "n": 900}, "without": {"n": 0}, "p": None}
        read = {**alone, "shares": shares} if shares else alone
        found = {EARLY["id"]: read, model["id"]: read}
        return across([EARLY, model], found)["verdict"]["kind"]

    assert together({"before": 0.4, "after": 1.0}) == explain.OVERLAP
    assert together({"before": 1.0, "after": 1.0}) == explain.UNKNOWN
    assert together(None) == explain.TIMING
