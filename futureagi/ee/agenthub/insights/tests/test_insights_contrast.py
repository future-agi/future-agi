"""What differs between the two groups a report compares
(``ee.agenthub.insights.contrast``): the counts in code, the one model call
with fixed model outputs, and the checks that keep a statement only when its
numbers are the difference's and it cites units of both groups.

The groups: 20 Prompt v2.4 sessions and 20 on earlier versions. Refund status
holds 12 of v2.4's (10 unresolved) and 6 of the earlier ones' (1 unresolved);
Track order holds the rest, all resolved."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from ee.agenthub.insights import contrast, llm
from ee.agenthub.insights.llm import InsightModelError, Spend

CATEGORIES = [
    {"id": "refund", "name": "Refund status", "parent_id": None},
    {"id": "track", "name": "Track order", "parent_id": None},
]
SPLIT = {
    "a": {"label": "Prompt v2.4"},
    "b": {"label": "earlier versions"},
    "split": {"lane": "prompt", "value": "version-24"},
}


def unit(n, group, category, outcome="resolved", time="2026-12-10T10:00:00+00:00"):
    return {
        "key": str(n),
        "unit_id": f"s{n}",
        "time": time,
        "facets": {"outcome": outcome, "failure_present": False},
        "metrics": contrast.group_metrics(group),
        "category_id": category,
        "sub_category_id": "",
    }


def story():
    units = []
    for i in range(12):
        units.append(unit(i, "a", "refund", "unresolved" if i < 10 else "resolved"))
    for i in range(12, 20):
        units.append(unit(i, "a", "track"))
    for i in range(20, 26):
        units.append(unit(i, "b", "refund", "unresolved" if i == 20 else "resolved"))
    for i in range(26, 40):
        units.append(unit(i, "b", "track"))
    return units


def large_story():
    """The same sessions five times over, so that the shares hold too."""
    return [
        {**one, "key": f"{n}", "unit_id": f"s{n}"}
        for copy in range(5)
        for one in story()
        for n in (int(one["key"]) + 40 * copy,)
    ]


def run(question="What do Prompt v2.4 sessions do differently?"):
    return SimpleNamespace(id="run-1", unit="sessions", settings={"question": question})


def by_id(differences):
    return {d["id"]: d for d in differences}


def test_compare_of_reads_a_split_or_both_windows_and_nothing_else():
    assert contrast.compare_of({"compare": SPLIT}) == SPLIT
    windows = {
        "a": {
            "label": "After",
            "window": ["2026-12-09T00:00:00Z", "2026-12-16T00:00:00Z"],
        },
        "b": {
            "label": "Before",
            "window": ["2026-12-02T00:00:00Z", "2026-12-09T00:00:00Z"],
        },
    }
    assert contrast.compare_of({"compare": windows}) == windows
    # One group without its days, and no split: nothing to compare.
    assert (
        contrast.compare_of({"compare": {**windows, "b": {"label": "Before"}}}) is None
    )
    assert contrast.compare_of({"compare": {"a": {"label": "A"}}}) is None
    assert contrast.compare_of({}) is None


def test_a_units_group_is_kept_only_when_it_is_one_of_the_two():
    assert contrast.group_metrics("a") == {"group": "a"}
    assert contrast.group_metrics("c") == {}
    assert contrast.group_metrics(None) == {}
    assert contrast.unit_group({"group": "b", "errors": 1}) == "b"
    assert contrast.unit_group({"group": "x"}) is None
    assert contrast.unit_group(None) is None


def test_measure_counts_each_group_and_cites_both_for_the_largest_difference():
    measured = contrast.measure(story(), CATEGORIES, SPLIT)
    assert measured["groups"] == {
        "a": {"label": "Prompt v2.4", "n": 20},
        "b": {"label": "earlier versions", "n": 20},
    }
    rows = {row["id"]: row for row in measured["rows"]}
    assert rows["refund"]["a"] == {"k": 12, "n": 20, "value": 0.6}
    assert rows["refund"]["b"] == {"k": 6, "n": 20, "value": 0.3}
    assert rows["refund"]["delta"] == pytest.approx(0.3)
    assert rows["track"]["delta"] == pytest.approx(-0.3)

    first = measured["differences"][0]
    # Inside Refund status v2.4 ends unresolved far more often: 10 of 12
    # against 1 of 6, the one difference that survives the correction.
    assert first["id"] == "unresolved:refund"
    assert first["notable"] is True
    assert first["a"] == {"k": 10, "n": 12, "value": 0.8333}
    assert first["b"] == {"k": 1, "n": 6, "value": 0.1667}
    # v2.4's unresolved sessions, and earlier versions' resolved ones.
    assert first["evidence"] == {"a": ["s0", "s1"], "b": ["s21", "s22"]}
    # 12 of 20 against 6 of 20 can be chance: the shares are in the rows, and
    # no difference is said of them until more sessions show the same.
    assert len(measured["differences"]) == 1
    shares = by_id(contrast.measure(large_story(), CATEGORIES, SPLIT)["differences"])
    assert shares["share:refund"]["evidence"] == {
        "a": ["s0", "s1"],
        "b": ["s20", "s21"],
    }
    assert shares["share:track"]["evidence"] == {
        "b": ["s26", "s27"],
        "a": ["s12", "s13"],
    }


def test_a_large_gap_between_a_few_sessions_is_not_said():
    # 4 of 6 unresolved against 1 of 6: 50 points, and chance alone.
    units = [
        unit(i, group, "refund", "unresolved" if i % 6 < worse else "resolved")
        for first, group, worse in ((0, "a", 4), (6, "b", 1))
        for i in range(first, first + 6)
    ]
    result = contrast.contrast(
        run(), {"categories": CATEGORIES}, units, {}, Spend(), SPLIT
    )
    assert (result["differences"], result["statements"]) == ([], [])
    assert result["status"] == contrast.EMPTY
    assert [row["id"] for row in result["rows"]] == ["refund"]


def test_a_category_and_its_subcategory_tell_one_fact_once():
    """All of Cancel subscription's unresolved sessions are in Cancel Plus
    membership: the subcategory is said, with the category it is in."""
    units = []
    for i in range(80):
        group, plus = "ab"[i % 2], i % 4 < 2
        bad = group == "a" and i % 8 == 0
        one = unit(i, group, "cancel", "unresolved" if bad else "resolved")
        units.append({**one, "sub_category_id": "plus" if plus else ""})
    categories = [
        {"id": "cancel", "name": "Cancel subscription", "parent_id": None},
        {"id": "plus", "name": "Cancel Plus membership", "parent_id": "cancel"},
    ]

    measured = contrast.measure(units, categories, SPLIT)

    [only] = measured["differences"]
    assert (only["id"], only["parent"]) == ("unresolved:plus", "Cancel subscription")
    [said] = contrast.draft([only], measured["groups"], "sessions")
    assert said["detail"].startswith(
        "In Cancel subscription › Cancel Plus membership, "
    )
    assert contrast.verified_statements([said], [only], measured["groups"]) == [said]


def test_a_split_reads_only_tagged_units_and_days_read_the_start():
    untagged = unit(99, None, "refund")
    measured = contrast.measure([*story(), untagged], CATEGORIES, SPLIT)
    assert measured["groups"]["a"]["n"] == 20
    assert measured["groups"]["b"]["n"] == 20

    by_days = {
        "a": {
            "label": "After",
            "window": ["2026-12-09T00:00:00Z", "2026-12-16T00:00:00Z"],
        },
        "b": {
            "label": "Before",
            "window": ["2026-12-02T00:00:00Z", "2026-12-09T00:00:00Z"],
        },
    }
    units = [
        unit(1, None, "refund", time="2026-12-10T10:00:00+00:00"),
        unit(2, None, "refund", time="2026-12-03T10:00:00+00:00"),
        unit(3, None, "track", time="2026-12-08T23:59:00+00:00"),
        unit(4, None, "track", time="2026-11-30T10:00:00+00:00"),
    ]
    measured = contrast.measure(units, CATEGORIES, by_days)
    assert measured["groups"] == {
        "a": {"label": "After", "n": 1},
        "b": {"label": "Before", "n": 2},
    }


def test_a_group_with_no_units_has_nothing_to_compare():
    only_a = [u for u in story() if u["metrics"]["group"] == "a"]
    measured = contrast.measure(only_a, CATEGORIES, SPLIT)
    assert measured["rows"] == []
    assert measured["differences"] == []
    result = contrast.contrast(
        run(), {"categories": CATEGORIES}, only_a, {}, Spend(), SPLIT
    )
    assert result["status"] == contrast.EMPTY
    assert result["statements"] == []


def test_the_drafts_say_each_difference_with_its_own_numbers_and_pass_the_checks():
    measured = contrast.measure(story(), CATEGORIES, SPLIT)
    drafts = contrast.draft(measured["differences"], measured["groups"], "sessions")
    first = drafts[0]
    assert first == {
        "difference_id": "unresolved:refund",
        # Number first and at most ten words, as a report's finding reads;
        # the report's scope names the groups, the detail says them.
        "headline": "10 of 12 (83%) · Refund status unresolved vs 17%",
        "detail": "In Refund status, 10 of 12 Prompt v2.4 sessions end unresolved, "
        "against 1 of 6 in earlier versions.",
        "refs_a": ["s0", "s1"],
        "refs_b": ["s21", "s22"],
    }
    assert (
        contrast.verified_statements(
            drafts, measured["differences"], measured["groups"]
        )
        == drafts
    )
    # Every draft headline leads with the first group's number, in a
    # finding's few words.
    for item in drafts:
        assert re.match(r"^\d+ of \d+ \(\d+%\) · \S", item["headline"]), item
        assert len(item["headline"].split()) <= contrast.HEADLINE_WORDS, item


def test_a_long_category_is_cut_to_keep_the_headline_short():
    name = "Billing dispute handed over to a human agent"
    differences = [
        {
            "id": "share:billing",
            "kind": "share",
            "category_id": "billing",
            "category": name,
            "a": {"k": 12, "n": 20, "value": 0.6},
            "b": {"k": 6, "n": 20, "value": 0.3},
            "delta": 0.3,
            "evidence": {"a": ["s0"], "b": ["s21"]},
        },
        {
            "id": "failure:billing",
            "kind": "rate",
            "rate": "failure",
            "words": "have an agent failure",
            "category_id": "billing",
            "category": name,
            "a": {"k": 9, "n": 12, "value": 0.75},
            "b": {"k": 1, "n": 6, "value": 1 / 6},
            "delta": 0.5833,
            "evidence": {"a": ["s0"], "b": ["s21"]},
        },
    ]
    groups = {
        "a": {"label": "Prompt v2.4", "n": 20},
        "b": {"label": "earlier versions", "n": 20},
    }
    share, rate = contrast.draft(differences, groups, "sessions")
    assert share["headline"] == "12 of 20 (60%) · in Billing dispute… vs 30%"
    assert rate["headline"] == "9 of 12 (75%) · Billing dispute… failures vs 17%"
    # The detail keeps the full name and both groups.
    assert share["detail"].startswith(f"12 of 20 Prompt v2.4 sessions are in {name}")
    for item in (share, rate):
        assert len(item["headline"].split()) <= contrast.HEADLINE_WORDS


def test_a_model_headline_longer_than_a_findings_keeps_the_draft():
    measured = contrast.measure(story(), CATEGORIES, SPLIT)
    drafts = contrast.draft(measured["differences"], measured["groups"], "sessions")
    first = drafts[0]
    longer = {
        **first,
        "headline": "10 of 12 (83%) · Prompt v2.4 leaves Refund status "
        "unresolved far more often than earlier versions at 17%",
    }
    short = {**first, "headline": "10 of 12 (83%) · refunds left open vs 17%"}
    groups = measured["groups"]
    differences = measured["differences"]
    assert contrast.verified_statements([longer], differences, groups) == []
    assert contrast.verified_statements([short], differences, groups) == [short]


def test_a_share_draft_is_number_first_and_short():
    share = {
        "id": "share:refund",
        "kind": "share",
        "category_id": "refund",
        "category": "Refund status",
        "a": {"k": 12, "n": 20, "value": 0.6},
        "b": {"k": 6, "n": 20, "value": 0.3},
        "delta": 0.3,
        "evidence": {"a": ["s0"], "b": ["s21"]},
    }
    groups = {
        "a": {"label": "Prompt v2.4", "n": 20},
        "b": {"label": "earlier versions", "n": 20},
    }
    [statement] = contrast.draft([share], groups, "sessions")
    assert statement["headline"] == "12 of 20 (60%) · in Refund status vs 30%"
    assert len(statement["headline"].split()) <= contrast.HEADLINE_WORDS


def test_the_models_statements_are_kept_only_with_the_differences_numbers_and_both_groups(
    monkeypatch,
):
    measured = contrast.measure(large_story(), CATEGORIES, SPLIT)
    asked = []

    def fixed(system, user, **kwargs):
        asked.append((user, kwargs))
        return {
            "statements": [
                {
                    "difference_id": "unresolved:refund",
                    "headline": "v2.4 leaves refunds unresolved: 83% against 17%",
                    "detail": "50 of 60 v2.4 refund chats stay open; 5 of 30 before.",
                    "refs_a": ["s0"],
                    "refs_b": ["s21"],
                },
                # A number the difference doesn't hold.
                {
                    "difference_id": "share:refund",
                    "headline": "Refund status doubled to 64% of v2.4 sessions",
                    "detail": "",
                    "refs_a": ["s0"],
                    "refs_b": ["s20"],
                },
                # Only one group cited, though both have evidence.
                {
                    "difference_id": "share:track",
                    "headline": "Fewer v2.4 sessions track an order: 40% against 70%",
                    "detail": "",
                    "refs_a": ["s12"],
                    "refs_b": [],
                },
                # A difference nobody measured.
                {
                    "difference_id": "share:billing",
                    "headline": "Billing grew",
                    "detail": "",
                    "refs_a": ["s0"],
                    "refs_b": ["s20"],
                },
            ]
        }

    monkeypatch.setattr(contrast, "chat_json", fixed)
    result = contrast.contrast(
        run(),
        {"categories": CATEGORIES},
        large_story(),
        {"0": "I still have no refund"},
        Spend(),
        SPLIT,
    )
    assert result["status"] == contrast.WRITTEN
    statements = by_id([{**s, "id": s["difference_id"]} for s in result["statements"]])
    assert statements["unresolved:refund"]["headline"] == (
        "v2.4 leaves refunds unresolved: 83% against 17%"
    )
    assert statements["unresolved:refund"]["refs_a"] == ["s0"]
    assert statements["unresolved:refund"]["refs_b"] == ["s21"]
    # The refused ones keep their drafts.
    drafts = by_id(
        [
            {**s, "id": s["difference_id"]}
            for s in contrast.draft(
                measured["differences"], measured["groups"], "sessions"
            )
        ]
    )
    assert statements["share:refund"] == drafts["share:refund"]
    assert statements["share:track"] == drafts["share:track"]
    assert len(result["statements"]) == len(measured["differences"])
    # One call, on the thinking tier, carrying the cited units' text.
    assert len(asked) == 1
    assert asked[0][1]["tier"] == llm.THINKING
    assert '"s0": "I still have no refund"' in asked[0][0]


def test_without_a_usable_model_the_numbers_say_it(monkeypatch):
    def unavailable(*args, **kwargs):
        raise InsightModelError("The analysis model is unavailable right now.")

    monkeypatch.setattr(contrast, "chat_json", unavailable)
    measured = contrast.measure(story(), CATEGORIES, SPLIT)
    result = contrast.contrast(
        run(), {"categories": CATEGORIES}, story(), {}, Spend(), SPLIT
    )
    assert result["status"] == contrast.MEASURED
    assert result["statements"] == contrast.draft(
        measured["differences"], measured["groups"], "sessions"
    )
    assert result["split"] == SPLIT["split"]

    # The agent engine never asks the tier models.
    monkeypatch.setattr(contrast, "chat_json", lambda *a, **k: pytest.fail("asked"))
    kept = contrast.contrast(
        run(), {"categories": CATEGORIES}, story(), {}, Spend(), SPLIT, use_model=False
    )
    assert kept["status"] == contrast.MEASURED


def test_a_model_that_only_repeats_its_request_gives_the_drafts_back(monkeypatch):
    """The E2E stack's mock model answers with "echo: " and the request's last
    user message. The request is one JSON object holding the drafts, so the
    echo parses to them and they pass the checks."""
    echoed = []

    def echo(messages, model, max_tokens, temperature):
        echoed.append(messages[-1]["content"])
        return "echo: " + messages[-1]["content"], 0.0, 7, 7

    monkeypatch.setattr(llm, "_complete", echo)
    monkeypatch.setattr(llm, "model_for", lambda tier: "gpt-4o")
    measured = contrast.measure(story(), CATEGORIES, SPLIT)
    spend = Spend()
    result = contrast.contrast(
        run(), {"categories": CATEGORIES}, story(), {}, spend, SPLIT
    )
    assert len(echoed) == 1
    assert result["status"] == contrast.WRITTEN
    assert result["statements"] == contrast.draft(
        measured["differences"], measured["groups"], "sessions"
    )
    assert spend.calls == 1
