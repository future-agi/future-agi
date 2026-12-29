"""Explore "Who is hit hardest" (E19 ``hurt``, F159-F161, F163).

The catalog, candidate, ranking and wording helpers are pure; ``compute``
runs with split, stats, the catalog and the topic list faked, so no database
is needed. Only the falls-short group totals (``value_counts`` and
``value_totals``) read real facts from the database.
"""

from __future__ import annotations

import sys
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.topics.explore import hurt

WEEK = (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 8, tzinfo=UTC))
PROMPT = {
    "key": "prompt_version",
    "type": "system",
    "value_type": "string",
    "label": "Prompt version",
}


def project():
    return SimpleNamespace(id=uuid.uuid4(), source="")


@pytest.fixture(autouse=True)
def no_cache(monkeypatch):
    stored = []
    monkeypatch.setattr(
        hurt,
        "cache",
        SimpleNamespace(
            get=lambda key: None,
            set=lambda key, value, timeout: stored.append((value, timeout)),
        ),
    )
    monkeypatch.setattr(hurt, "data_stamp", lambda project, lens: "stamp")
    return stored


@pytest.fixture
def fake_stats(monkeypatch):
    calls = SimpleNamespace(fisher=[], wilson=[])

    def fisher_p(k1, n1, k2, n2):
        calls.fisher.append((k1, n1, k2, n2))
        return 0.001

    def wilson(k, n, z=1.96):
        calls.wilson.append((k, n))
        return (0.5, 0.6)

    monkeypatch.setattr(
        hurt,
        "stats",
        SimpleNamespace(fisher_p=fisher_p, wilson=wilson, bh=lambda ps: list(ps)),
    )
    return calls


# --------------------------------------------------------------------------
# Catalog and default set
# --------------------------------------------------------------------------


def test_catalog_types_labels_and_order():
    sample = [
        {
            "metadata.plan_tier": "business",
            "latency_ms": 120,
            "streaming": True,
            "model": "gpt",
            "annotation.thumbs": "up",
        },
        {
            "metadata.plan_tier": "free",
            "latency_ms": 340,
            "streaming": False,
            "model": "gpt",
        },
        {"metadata.plan_tier": "free", "latency_ms": 90, "model": "claude"},
        "not a dict",
    ]
    evals = [{"id": "eval:abc", "label": "Eval · Task completion"}]
    catalog = hurt.catalog_from_sample(sample, evals)
    by = {c["key"]: c for c in catalog}
    assert catalog[0]["key"] == "model"
    assert by["model"] == {
        **by["model"],
        "category": "system",
        "label": "Model",
        "distinct": 2,
    }
    assert by["metadata.plan_tier"]["label"] == "Plan tier"
    assert by["metadata.plan_tier"]["category"] == "attribute"
    assert by["metadata.plan_tier"]["value_type"] == "string"
    assert by["latency_ms"]["value_type"] == "number"
    assert by["streaming"]["value_type"] == "bool"
    assert by["streaming"]["coverage"] == pytest.approx(2 / 3, abs=1e-4)
    assert by["annotation.thumbs"]["category"] == "annotation"
    assert catalog[-1] == {
        "key": "eval:abc",
        "label": "Task completion",
        "category": "eval",
        "value_type": "bool",
        "distinct": 2,
        "coverage": None,
    }


def entry(key, category="attribute", value_type="string", distinct=4, coverage=0.9):
    return {
        "key": key,
        "label": hurt.label_for(key),
        "category": category,
        "value_type": value_type,
        "distinct": distinct,
        "coverage": coverage,
    }


def test_default_keys_leave_out_what_does_not_group():
    catalog = [
        entry("model", "system"),
        entry("provider", "system"),
        entry("prompt_version", "system"),
        entry("user_id", "system", distinct=900),
        entry("metadata.plan_tier"),
        entry("metadata.org_id", distinct=400),
        entry("latency_ms", value_type="number", distinct=1000),
        entry("status"),
        entry("http.status"),
        entry("annotation.thumbs", "annotation"),
        entry("eval:abc", "eval", "bool", 2, None),
        entry("rare", coverage=0.01),
    ]
    keys = hurt.default_keys(catalog)
    # system fields first in their fixed order, then by coverage and name
    assert keys == ["prompt_version", "model", "latency_ms", "metadata.plan_tier"]


def test_provider_stays_when_model_is_absent():
    keys = hurt.default_keys([entry("provider", "system")])
    assert keys == ["provider"]


def test_default_keys_never_pick_a_skill_file_read_key():
    keys = hurt.default_keys(
        [
            entry("fi.skill", coverage=1.0),
            entry("fi.skill.files_read.dropped_count", value_type="number"),
            entry("metadata.plan_tier"),
        ]
    )
    assert keys == ["metadata.plan_tier"]


def test_prop_for_types():
    by = {"eval:abc": entry("eval:abc", "eval", "bool", 2, None)}
    assert hurt.prop_for("eval:abc", by)["key"] == "abc"
    assert hurt.prop_for("eval:abc", by)["type"] == "eval"
    assert hurt.prop_for("annotation.thumbs", {})["type"] == "annotation"
    assert hurt.prop_for("prompt_version", {})["type"] == "system"
    assert hurt.prop_for("metadata.plan_tier", {}) == {
        "key": "metadata.plan_tier",
        "type": "attribute",
        "value_type": "string",
        "label": "Plan tier",
    }


def test_only_a_span_attribute_property_can_be_reserved():
    assert hurt._reserved_prop({"key": "fi.skill", "type": "attribute"})
    assert hurt._reserved_prop({"key": "fi", "type": "system"})
    # Eval and annotation values are read from their own keys.
    assert not hurt._reserved_prop({"key": "fi.skill", "type": "annotation"})
    assert not hurt._reserved_prop({"key": "fi.skill", "type": "eval"})


def _fact(project, at, attrs):
    from tracer.models.topics import TopicSessionFact

    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=str(uuid.uuid4()),
        user_id="",
        started_at=at,
        last_seen_at=at,
        summary="",
        lens_readings={},
        outcome="resolved",
        sentiment=None,
        feeling="",
        failure_present=False,
        failure_mode="",
        signals={},
        no_tool=False,
        silent_failure=False,
        language="",
        quotes=[],
        broke_turn=None,
        metrics={},
        attrs=attrs,
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        reads=1,
        read_at=at,
    )


@pytest.mark.django_db
def test_the_topics_checked_are_the_lists_top_level_ones(observe_project):
    from tracer.models.topics import Topic

    def make(name, **fields):
        return Topic.objects.create(
            project=observe_project, lens="want", name=name, status="active", **fields
        )

    refunds = make("Refund status")
    late = make("Late refund", parent=refunds)
    nurse = make("Speak to a nurse", expected_handoff=True)
    make("Symptoms after a visit", parent=nurse)

    # A sub-topic counts under its topic, and a hand-off topic's sub-topics
    # never rank on their own.
    assert hurt.load_topics(observe_project, "want", None) == {
        str(refunds.id): "Refund status"
    }
    # A topic page's own read keeps the topic it asks for.
    assert hurt.load_topics(observe_project, "want", str(late.id)) == {
        str(late.id): "Late refund"
    }


@pytest.mark.django_db
def test_a_value_that_reads_empty_without_evidence_is_not_set(observe_project):
    at = datetime(2026, 12, 3, tzinfo=UTC)
    # Cut short, so nothing of it can be shown free of evidence.
    cut_short = '{"files_read": {"path": "/srv/skills/pdf-tools/SKILL.md"'
    rows = [{"plan": "business"}] * 3 + [{"plan": cut_short}] * 2
    for attrs in [*rows, {"plan": "free"}, {}]:
        _fact(observe_project, at, attrs)
    res = {
        "values": [
            {"v": "business"},
            {"v": "Other", "is_other": True},
            {"v": "Not set", "is_unset": True},
        ]
    }

    totals, total = hurt.value_totals(
        observe_project,
        SimpleNamespace(unit="sessions"),
        WEEK,
        None,
        {"key": "plan"},
        res,
    )

    assert total == 7
    # The two cut-short values join the unit without a plan, not Other.
    assert totals == {"business": 3, "Not set": 3, "Other": 1}


# --------------------------------------------------------------------------
# Candidates
# --------------------------------------------------------------------------

SPLIT = {
    "property": {**PROMPT, "kind": "enum"},
    "values": [
        {
            "v": "v2.4",
            "label": "v2.4",
            "sessions": 420,
            "is_other": False,
            "is_unset": False,
            "cut": None,
        },
        {
            "v": "v2.3",
            "label": "v2.3",
            "sessions": 420,
            "is_other": False,
            "is_unset": False,
            "cut": None,
        },
        {
            "v": "v2.2",
            "label": "v2.2",
            "sessions": 20,
            "is_other": False,
            "is_unset": False,
            "cut": None,
        },
        {
            "v": "__other__",
            "label": "Other",
            "sessions": 100,
            "is_other": True,
            "is_unset": False,
            "cut": None,
        },
        {
            "v": "__unset__",
            "label": "Not set",
            "sessions": 80,
            "is_other": False,
            "is_unset": True,
            "cut": None,
        },
    ],
    "rows": [
        {
            "topic_id": "t1",
            "sessions": 1000,
            "cells": [
                {"v": "v2.4", "sessions": 400, "measured": 400, "value": 0.55},
                {"v": "v2.3", "sessions": 400, "measured": 400, "value": 0.91},
                {"v": "v2.2", "sessions": 20, "measured": 20, "value": 0.10},
                {"v": "__other__", "sessions": 100, "measured": 100, "value": 0.20},
                {"v": "__unset__", "sessions": 80, "measured": 80, "value": 0.95},
            ],
        },
        {
            "topic_id": "t9",
            "sessions": 500,
            "cells": [{"v": "v2.4", "sessions": 200, "measured": 200, "value": 0.1}],
        },
    ],
    "blocked": None,
}


def test_want_candidates(fake_stats):
    out = hurt.want_candidates(SPLIT, PROMPT, {"t1": "Refund status"}, hib=True)
    assert len(out) == 1  # v2.3 is better, v2.2 too small, Other and unset never ranked
    c = out[0]
    rest = (400 * 0.91 + 20 * 0.10 + 100 * 0.20 + 80 * 0.95) / 600
    assert c["v"] == "v2.4"
    assert c["v_label"] == "Prompt v2.4"
    assert c["rest"] == pytest.approx(rest)
    assert c["gap"] == pytest.approx(-(rest - 0.55))
    assert c["gap"] < 0
    assert c["ci95"] == [0.5, 0.6]
    assert fake_stats.wilson == [(220, 400)]
    assert c["about_more"] == round(400 * (rest - 0.55))
    assert c["hurt"] == 180
    assert c["property"] == PROMPT
    assert c["filter"]["filter_config"]["filter_value"] == ["v2.4"]
    assert c["topic_sessions"] == 1000


def test_want_candidates_count_the_sessions_with_a_reading(fake_stats):
    """Votes on few sessions: how many a group has, what it is tested on and
    what the rest of its topic does are all of its votes."""

    def res(measured):
        cells = [
            {"v": "a", "sessions": 500, "measured": measured, "value": 0.4},
            {"v": "b", "sessions": 400, "measured": 90, "value": 0.1},
            {"v": "c", "sessions": 9000, "measured": 10, "value": 0.5},
            {"v": "d", "sessions": 70, "measured": 0, "value": None},
        ]
        return {
            "values": [{"v": v} for v in "abcd"],
            "rows": [{"topic_id": "t1", "sessions": 9970, "cells": cells}],
        }

    out = hurt.want_candidates(res(40), PROMPT, {"t1": "T"}, hib=False)
    [c] = [c for c in out if c["v"] == "a"]
    assert (c["sessions"], c["measured"], c["topic_sessions"]) == (500, 40, 9970)
    assert c["rest"] == pytest.approx((0.1 * 90 + 0.5 * 10) / 100)
    assert fake_stats.fisher[0] == (16, 40, 14, 100)
    assert fake_stats.wilson[0] == (16, 40)
    assert c["hurt"] == 16
    assert c["about_more"] == round(40 * (0.4 - 0.14))
    # Never on fewer than 30 votes, however many sessions there are.
    few = hurt.want_candidates(res(29), PROMPT, {"t1": "T"}, hib=False)
    assert "a" not in [c["v"] for c in few]


def test_want_candidates_lower_is_better(fake_stats):
    res = {
        "values": [{"v": "a"}, {"v": "b"}],
        "rows": [
            {
                "topic_id": "t1",
                "sessions": 100,
                "cells": [
                    {"v": "a", "sessions": 50, "measured": 50, "value": 0.4},
                    {"v": "b", "sessions": 50, "measured": 50, "value": 0.1},
                ],
            }
        ],
    }
    out = hurt.want_candidates(res, PROMPT, {"t1": "T"}, hib=False)
    assert [c["v"] for c in out] == ["a"]
    assert out[0]["gap"] == pytest.approx(-0.3)


def test_short_candidates_ratio(fake_stats):
    res = {
        "values": [{"v": "es"}, {"v": "en"}, {"v": "fr"}],
        "rows": [
            {
                "topic_id": "t1",
                "sessions": 200,
                "cells": [
                    {"v": "es", "sessions": 60},
                    {"v": "en", "sessions": 105},
                    {"v": "fr", "sessions": 35},
                ],
            }
        ],
    }
    totals = {"es": 100, "en": 700, "fr": 200}
    out = hurt.short_candidates(
        res, {**PROMPT, "key": "language"}, {"t1": "Misheard"}, totals, 1000
    )
    assert [c["v"] for c in out] == ["es"]  # en is under 1x, fr only 1.0x
    c = out[0]
    assert c["value"] == pytest.approx(0.6)
    assert c["rest"] == pytest.approx(140 / 900)
    assert c["ratio"] == pytest.approx(round(0.6 / (140 / 900), 2))
    assert c["about_more"] == 40
    assert fake_stats.fisher[-1] == (60, 100, 140, 900)


def test_short_candidates_skip_evals(fake_stats):
    res = {
        "values": [{"v": True}],
        "rows": [
            {"topic_id": "t1", "sessions": 200, "cells": [{"v": True, "sessions": 60}]}
        ],
    }
    prop = {
        "key": "abc",
        "type": "eval",
        "value_type": "bool",
        "label": "Task completion",
    }
    assert hurt.short_candidates(res, prop, {"t1": "T"}, {"true": 100}, 1000) == []


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


def cand(tid, key, mag, p=0.001, ratio=None):
    return {
        "topic_id": tid,
        "name": f"Topic {tid}",
        "property": {
            "key": key,
            "label": key,
            "type": "attribute",
            "value_type": "string",
        },
        "v": "x",
        "v_label": "x",
        "sessions": 100,
        "measured": 100,
        "topic_sessions": 1000,
        "value": 0.5,
        "rest": 0.5 + mag,
        "gap": -mag,
        "ci95": [0.4, 0.6],
        "hurt": 50,
        "about_more": 10,
        "ratio": ratio,
        "p": p,
        "mag": mag,
    }


@pytest.fixture
def identity_bh(monkeypatch):
    monkeypatch.setattr(hurt, "stats", SimpleNamespace(bh=lambda ps: list(ps)))


def test_rank_rules(identity_bh):
    candidates = [
        cand("t1", "a", 0.30),
        cand("t1", "a", 0.20),
        cand("t2", "a", 0.25),
        cand("t3", "a", 0.22),
        cand("t1", "b", 0.05),
        cand("t4", "c", 0.50, p=0.5),
    ]
    out = hurt.rank(candidates)
    assert [(i["topic_id"], i["property"]["key"]) for i in out] == [
        ("t1", "a"),
        ("t2", "a"),
        ("t1", "b"),
    ]
    assert [i["clear"] for i in out] == [True, True, False]
    assert out[0]["gap"] == pytest.approx(-0.30)
    assert "p" not in out[0] and "mag" not in out[0]
    assert out[0]["q"] == pytest.approx(0.001)
    # Locked: no per-attribute cap, and t4's 50 points pass Split view's rule
    # although the test across groups does not.
    locked = hurt.rank(candidates, locked=True)
    assert len(locked) == 5


def test_rank_clear_at_the_split_view_rule(identity_bh):
    out = hurt.rank(
        [cand("t1", "a", hurt.WORSE_POINTS), cand("t2", "b", hurt.WORSE_POINTS - 0.01)]
    )
    assert [i["clear"] for i in out] == [True, False]


def test_rank_keeps_ten_and_one_per_result_field(identity_bh):
    many = [cand(f"t{i}", f"k{i}", 0.1 + i / 100) for i in range(14)]
    assert len(hurt.rank(many)) == hurt.TOP
    status = hurt.rank([cand("t1", "status", 0.3), cand("t2", "status", 0.2)])
    assert len(status) == 1


def test_rank_by_ratio_on_falls_short(identity_bh):
    out = hurt.rank(
        [
            cand("t1", "a", 0.1, ratio=1.6),
            cand("t2", "b", 0.05, ratio=4.1),
            # Under 1.5x as often is not "hit hardest", however significant.
            cand("t3", "c", 0.3, ratio=1.4),
        ],
        short=True,
    )
    assert [i["ratio"] for i in out] == [4.1, 1.6]
    assert [i["clear"] for i in out] == [True, True]


def test_a_locked_card_flags_what_split_view_flags(identity_bh):
    # Not significant across the test, but 26 points on 30+ sessions: Split
    # view marks it worse, so the card locked to that attribute lists it.
    out = hurt.rank([cand("t1", "ide", 0.26, p=0.4)], locked=True)
    assert [i["topic_id"] for i in out] == ["t1"]
    assert out[0]["clear"] is True
    assert hurt.rank([cand("t1", "ide", 0.26, p=0.4)]) == []


def test_rank_leaves_out_gaps_under_5_points(identity_bh):
    out = hurt.rank(
        [cand("t1", "a", 0.04), cand("t2", "b", 0.01), cand("t3", "c", 0.05)],
        locked=True,
    )
    assert [i["topic_id"] for i in out] == ["t3"]


def test_weak_rows_are_the_biggest_gaps_never_clear():
    rows = hurt.weak_rows(
        [
            cand("t1", "a", 0.02),
            cand("t1", "a", 0.03),
            cand("t2", "b", 0.04),
            cand("t3", "c", 0.01),
            cand("t4", "d", 0.005),
        ]
    )
    assert [(i["topic_id"], i["gap"]) for i in rows] == [
        ("t2", -0.04),
        ("t1", -0.03),
        ("t3", -0.01),
    ]
    assert all(i["weak"] and not i["clear"] for i in rows)
    assert all("p" not in i and "mag" not in i for i in rows)


def test_a_value_keeps_its_own_case():
    plan = {"key": "metadata.channel", "type": "attribute"}
    assert hurt.friendly(plan, "iOS", "Channel") == "iOS channel"
    assert hurt.friendly(plan, "ios", "Channel") == "iOS channel"
    assert hurt.friendly(plan, "web", "Channel") == "Web channel"


def test_a_split_from_suggested_takes_the_catalogs_name():
    prop = hurt.split_prop(
        {"key": "language", "label": "language"},
        {"language": {"key": "language", "label": "Language"}},
    )
    assert prop["label"] == "Language"


# --------------------------------------------------------------------------
# Words and filters
# --------------------------------------------------------------------------


def test_friendly_groups():
    f = hurt.friendly
    assert f(PROMPT, "v2.4", "Prompt version") == "Prompt v2.4"
    plan = {"key": "metadata.plan_tier", "type": "attribute"}
    assert f(plan, "business", "Plan tier") == "Business plan"
    assert f(plan, None, "Plan tier", unset=True) == "Plan tier: not set"
    assert (
        f({"key": "tool_name", "type": "system"}, "refund_lookup", "Tool")
        == "Tool: refund lookup"
    )
    assert (
        f({"key": "gen_ai.guardrail.result"}, "flagged", "Result")
        == "Guardrail flagged"
    )
    assert f({"key": "streaming"}, False, "Streaming") == "Streaming: no"
    assert f({"key": "streaming"}, True, "Streaming") == "Streaming"
    assert f({"key": "latency_ms"}, "< 1.2 s", "Latency ms") == "Latency ms < 1.2 s"
    assert f({"key": "region"}, "eu", "Region") == "Region: eu"


def test_kv_text():
    assert hurt.kv_text("Prompt version", "v2.4") == "Prompt version = v2.4"
    assert hurt.kv_text("Latency", "≥ 3.3 s") == "Latency ≥ 3.3 s"


def test_wire_filter_shapes():
    text = hurt.wire_filter(
        {
            "key": "metadata.plan_tier",
            "type": "attribute",
            "value_type": "string",
            "label": "Plan tier",
        },
        "business",
    )
    assert text == {
        "column_id": "metadata.plan_tier",
        "display_name": "Plan tier",
        "filter_config": {
            "filter_type": "text",
            "col_type": "SPAN_ATTRIBUTE",
            "filter_op": "in",
            "filter_value": ["business"],
        },
    }
    flag = hurt.wire_filter(
        {
            "key": "streaming",
            "type": "attribute",
            "value_type": "bool",
            "label": "Streaming",
        },
        True,
    )
    assert flag["filter_config"] == {
        "filter_type": "boolean",
        "col_type": "SPAN_ATTRIBUTE",
        "filter_op": "equals",
        "filter_value": True,
    }
    number = {
        "key": "latency_ms",
        "type": "attribute",
        "value_type": "number",
        "label": "Latency",
    }
    assert (
        hurt.wire_filter(number, "q2", {"lo": 1.2, "hi": 3.3})["filter_config"][
            "filter_op"
        ]
        == "between"
    )
    assert hurt.wire_filter(number, "q2", {"lo": 1.2, "hi": 3.3})["filter_config"][
        "filter_value"
    ] == [1.2, 3.3]
    low = hurt.wire_filter(number, "q1", {"lo": None, "hi": 1.2})["filter_config"]
    assert (low["filter_op"], low["filter_value"]) == ("less_than", 1.2)
    high = hurt.wire_filter(number, "q4", {"lo": 3.3, "hi": None})["filter_config"]
    assert (high["filter_op"], high["filter_value"]) == ("greater_than_or_equal", 3.3)
    unset = hurt.wire_filter(PROMPT, "__unset__", unset=True)["filter_config"]
    assert unset["filter_op"] == "is_null" and "filter_value" not in unset
    assert (
        hurt.wire_filter(PROMPT, "v2.4")["filter_config"]["col_type"] == "SYSTEM_METRIC"
    )
    note = hurt.wire_filter(
        {
            "key": "annotation.thumbs",
            "type": "annotation",
            "value_type": "string",
            "label": "Thumbs",
        },
        "down",
    )
    assert (note["column_id"], note["filter_config"]["col_type"]) == (
        "thumbs",
        "ANNOTATION",
    )
    ev = hurt.wire_filter(
        {"key": "abc", "type": "eval", "value_type": "bool", "label": "Task"}, True
    )
    assert (ev["column_id"], ev["filter_config"]["col_type"]) == ("abc", "EVAL_METRIC")


def test_answer_words():
    row = {
        "clear": True,
        "v_label": "Prompt v2.4",
        "name": "Refund status",
        "value": 0.55,
        "rest": 0.91,
        "gap": -0.36,
        "ratio": None,
    }
    out = hurt.answer_for([row])
    assert out == {
        "text": "Prompt v2.4 in Refund status · 55% vs 91%",
        "value": -0.36,
        "tone": "bad",
    }
    long = {**row, "name": "Change the delivery address on an order"}
    assert hurt.answer_for([long])["text"] == "Prompt v2.4 · 55% vs 91%"
    short = {**row, "ratio": 4.1}
    # Falls short names the topic first, then how often the group hits it.
    assert (
        hurt.answer_for([short], short=True)["text"]
        == "Refund status · Prompt v2.4: 4.1x as often"
    )
    assert (
        hurt.answer_for([{**row, "clear": False}])["text"]
        == "No group clearly worse this week"
    )


# --------------------------------------------------------------------------
# compute
# --------------------------------------------------------------------------


CATALOG = [
    entry("prompt_version", "system"),
    entry("model", "system"),
    entry("metadata.plan_tier"),
]


@pytest.fixture
def fakes(monkeypatch, fake_stats):
    state = SimpleNamespace(
        config=SimpleNamespace(status="live", unit="sessions", lenses=[]),
        names={"t1": "Refund status"},
        splits={},
        calls=[],
    )

    def fake_split(
        project,
        *,
        lens,
        prop,
        measure_id,
        window,
        unit_ids,
        topic_ids,
        source,
        run_id,
        filters,
    ):
        state.calls.append(
            {
                "key": prop["key"],
                "measure": measure_id,
                "source": source,
                "topic_ids": topic_ids,
            }
        )
        return state.splits.get(
            prop["key"], {"values": [], "rows": [], "blocked": None}
        )

    monkeypatch.setattr(hurt, "load_config", lambda project: state.config)
    monkeypatch.setattr(
        hurt, "load_topics", lambda project, row_lens, topic_id: state.names
    )
    monkeypatch.setattr(
        hurt,
        "build_catalog",
        lambda project, config, row_lens, window, unit_ids: CATALOG,
    )
    monkeypatch.setattr(
        hurt, "count_units", lambda project, config, window, unit_ids: 1000
    )
    monkeypatch.setattr(
        hurt,
        "split",
        SimpleNamespace(eligible=lambda prop: (True, None), split=fake_split),
    )
    # The catalog's units: a numeric attribute is a score.
    monkeypatch.setattr(
        hurt,
        "measure_meta",
        lambda project, lens, m: {
            "id": m,
            "label": "Resolution rate" if m == "resolution_rate" else m,
            "unit": {"cost_per_session": "usd", "attr:tokens": "score"}.get(m, "pct"),
            "higher_is_better": m != "ended_badly",
        },
    )
    return state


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
    return hurt.compute(project(), **kwargs)


def test_bridge_is_unavailable():
    out = run(source="insights_report")
    assert out["state"] == "bridge_unavailable"
    assert out["items"] == []


def test_compute_ranks_the_default_attributes(fakes):
    fakes.splits = {"prompt_version": SPLIT}
    out = run()
    assert [c["key"] for c in fakes.calls] == [
        "prompt_version",
        "model",
        "metadata.plan_tier",
    ]
    assert {c["source"] for c in fakes.calls} == {"live"}
    assert fakes.calls[0]["topic_ids"] == ["t1"]
    assert out["title"] == "Who is hit hardest"
    assert out["scope_tag"] == "What users want · Resolution rate"
    assert len(out["items"]) == 1
    assert out["items"][0]["clear"] is True
    assert out["answer"]["text"].startswith("Prompt v2.4 in Refund status · 55% vs ")
    extra = out["extra"]
    assert extra["checked"] == ["prompt_version", "model", "metadata.plan_tier"]
    assert extra["default_attributes"] == [
        "prompt_version",
        "model",
        "metadata.plan_tier",
    ]
    assert extra["groups_checked"] == 3
    assert extra["locked_to"] is None
    assert extra["attribute_catalog"] == CATALOG
    assert extra["grid"] is None
    assert extra["sessions"] == 1000


def test_non_rate_measure_is_forced(fakes):
    out = run(measure_id="cost_per_session")
    assert out["scope_tag"] == "What users want · Resolution rate (this grouping)"
    assert {c["measure"] for c in fakes.calls} == {"resolution_rate"}


def test_a_numeric_attribute_measure_is_forced(fakes):
    # The project-free table reads every attribute as a rate; the catalog
    # knows tokens is a number, so the grouping's default rate is used.
    run(measure_id="attr:tokens")
    assert fakes.calls
    assert {c["measure"] for c in fakes.calls} == {"resolution_rate"}


def test_picked_attributes_are_checked(fakes):
    out = run(
        params={"filters": [], "attributes": ["metadata.plan_tier", "unknown.key"]}
    )
    assert [c["key"] for c in fakes.calls] == ["metadata.plan_tier"]
    assert out["extra"]["checked"] == ["metadata.plan_tier"]


def test_locked_split_blocked_on_one_value(fakes):
    message = "Filtered to one Prompt version, so there is nothing to compare"
    fakes.splits = {
        "prompt_version": {
            "blocked": {"reason": "single_value_filter", "message": message}
        }
    }
    out = run(params={"filters": [], "split": PROMPT})
    assert out["state"] == "weak"
    assert out["note"] == message
    assert out["items"] == []
    assert out["extra"]["locked_to"] == "prompt_version"
    assert out["title"] == "Who is hit · by Prompt version"
    assert [c["key"] for c in fakes.calls] == ["prompt_version"]


def test_nothing_clear_is_weak(fakes):
    out = run()
    assert out["state"] == "weak"
    # The answer says it; the note no longer says it again.
    assert out["note"] is None
    assert out["answer"]["text"] == "No group clearly worse this week"


def test_grid_without_the_grid_module(fakes, monkeypatch):
    fakes.splits = {"prompt_version": SPLIT}
    monkeypatch.setitem(sys.modules, "tracer.services.topics.explore.hurt_grid", None)
    out = run(params={"filters": [], "grid": True})
    assert out["extra"]["grid"] is None
    assert len(out["items"]) == 1


def test_grid_gets_the_attribute_keys(fakes, monkeypatch):
    fakes.splits = {"prompt_version": SPLIT}
    seen = {}

    def grid_for(
        project, *, lens, window, unit_ids, attributes, measure_id="resolution_rate"
    ):
        seen.update(lens=lens, attributes=attributes, measure_id=measure_id)
        return {"columns": [], "rows": [], "quiet_count": 0}

    monkeypatch.setitem(
        sys.modules,
        "tracer.services.topics.explore.hurt_grid",
        SimpleNamespace(grid_for=grid_for),
    )
    out = run(params={"filters": [], "grid": True})
    assert out["extra"]["grid"] == {"columns": [], "rows": [], "quiet_count": 0}
    assert seen == {
        "lens": "want",
        "attributes": ["prompt_version"],
        "measure_id": "resolution_rate",
    }


def test_time_budget_answers_with_what_it_has(fakes, monkeypatch):
    fakes.splits = {"prompt_version": SPLIT}
    ticks = iter([0.0, 0.0])
    monkeypatch.setattr(
        hurt, "time", SimpleNamespace(monotonic=lambda: next(ticks, 100.0))
    )
    out = run()
    assert out["extra"]["partial"] is True
    assert out["note"] == "Checked 1 of 3 attributes"
    assert [c["key"] for c in fakes.calls] == ["prompt_version"]
    assert len(out["items"]) == 1


def test_a_partial_answer_is_cached_briefly(fakes, monkeypatch, no_cache):
    fakes.splits = {"prompt_version": SPLIT}
    ticks = iter([0.0, 0.0])
    monkeypatch.setattr(
        hurt, "time", SimpleNamespace(monotonic=lambda: next(ticks, 100.0))
    )
    run()
    assert [timeout for _value, timeout in no_cache] == [hurt.PARTIAL_CACHE_S]


def test_a_full_answer_is_cached_for_the_usual_time(fakes, no_cache):
    fakes.splits = {"prompt_version": SPLIT}
    run()
    assert [timeout for _value, timeout in no_cache] == [hurt.CACHE_S]


def test_the_units_are_read_once_for_every_attribute(fakes, monkeypatch):
    fakes.splits = {"prompt_version": SPLIT}
    reads = []
    split_calls = []

    def read_batch(project, *, lens, props, measure_id, window, unit_ids, topic_ids):
        reads.append(
            {
                "keys": [p["key"] for p in props],
                "lens": lens,
                "measure": measure_id,
                "topic_ids": topic_ids,
            }
        )
        return "batch"

    def split_batch(batch, *, prop, filters):
        assert batch == "batch"
        split_calls.append(prop["key"])
        return fakes.splits.get(
            prop["key"], {"values": [], "rows": [], "blocked": None}
        )

    def no_split(*args, **kwargs):
        raise AssertionError("each attribute must not read the units again")

    monkeypatch.setattr(
        hurt,
        "split",
        SimpleNamespace(
            eligible=lambda prop: (True, None),
            split=no_split,
            read_batch=read_batch,
            split_batch=split_batch,
        ),
    )
    out = run()
    assert reads == [
        {
            "keys": ["prompt_version", "model", "metadata.plan_tier"],
            "lens": "want",
            "measure": "resolution_rate",
            "topic_ids": ["t1"],
        }
    ]
    assert split_calls == ["prompt_version", "model", "metadata.plan_tier"]
    assert len(out["items"]) == 1
    assert out["answer"]["text"].startswith("Prompt v2.4 in Refund status · 55% vs ")


def test_a_failed_batch_read_falls_back_to_one_split_per_attribute(fakes, monkeypatch):
    def read_batch(project, **kwargs):
        raise LookupError("unreadable")

    def split_batch(batch, *, prop, filters):
        raise AssertionError("no batch was read")

    fake_split = hurt.split
    monkeypatch.setattr(
        hurt,
        "split",
        SimpleNamespace(
            eligible=fake_split.eligible,
            split=fake_split.split,
            read_batch=read_batch,
            split_batch=split_batch,
        ),
    )
    run()
    assert [c["key"] for c in fakes.calls] == [
        "prompt_version",
        "model",
        "metadata.plan_tier",
    ]


def test_a_slow_read_leaves_the_budget_for_the_splits(fakes, monkeypatch, no_cache):
    # The one read of a large scope can take longer than the whole budget;
    # the splits after it still get their own, so the answer is not empty.
    fakes.splits = {"prompt_version": SPLIT}
    clock = {"now": 0.0}
    split_calls = []

    def read_batch(project, **kwargs):
        clock["now"] += hurt.BUDGET_S + 5
        return "batch"

    def split_batch(batch, *, prop, filters):
        split_calls.append(prop["key"])
        return fakes.splits.get(
            prop["key"], {"values": [], "rows": [], "blocked": None}
        )

    def no_split(*args, **kwargs):
        raise AssertionError("the units were read once already")

    monkeypatch.setattr(hurt, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setattr(
        hurt,
        "split",
        SimpleNamespace(
            eligible=lambda prop: (True, None),
            split=no_split,
            read_batch=read_batch,
            split_batch=split_batch,
        ),
    )
    out = run()
    assert out["extra"]["partial"] is False
    assert out["note"] is None
    assert split_calls == ["prompt_version", "model", "metadata.plan_tier"]
    assert len(out["items"]) == 1
    assert [timeout for _value, timeout in no_cache] == [hurt.CACHE_S]


# --------------------------------------------------------------------------
# Falls short: each group's units across every topic
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_group_totals_count_every_unit_in_the_window_in_one_read(
    observe_project, django_assert_num_queries
):
    from tracer.services.topics import store

    started = WEEK[0] + timedelta(hours=1)
    for attrs, n in (
        ({"plan": "free", "retries": 0}, 4),
        ({"plan": "team", "retries": 2.5}, 3),
        ({"plan": "", "retries": "7"}, 1),
        ({}, 2),
        ({"plan": True, "retries": 10}, 1),
    ):
        for _ in range(n):
            store.upsert_fact(
                observe_project,
                "sessions",
                str(uuid.uuid4()),
                started_at=started,
                attrs=attrs,
            )
    # Outside the window: never counted.
    store.upsert_fact(
        observe_project,
        "sessions",
        str(uuid.uuid4()),
        started_at=WEEK[1],
        attrs={"plan": "free"},
    )
    config = SimpleNamespace(unit="sessions")
    with django_assert_num_queries(1):
        counts = hurt.value_counts(
            observe_project, config, WEEK, None, ["plan", "fi.skill", "retries"]
        )
    assert counts[1] == 11
    # A key whose values are never read back is left out of the read.
    assert counts[0]["fi.skill"] == {
        "text": Counter(),
        "numbers": Counter(),
        "unset": 0,
    }

    def totals(key, res):
        return hurt.value_totals(
            observe_project, config, WEEK, None, {"key": key}, res, counts=counts
        )

    plans = {
        "property": {"kind": "enum"},
        "values": [
            {"v": "free"},
            {"v": "team"},
            {"v": True},
            {"v": "__other__", "is_other": True},
            {"v": "__unset__", "is_unset": True},
        ],
    }
    # Empty text reads as not set, as split reads it.
    assert totals("plan", plans) == (
        {"free": 4, "team": 3, "true": 1, "__other__": 0, "__unset__": 3},
        11,
    )
    retries = {
        "property": {"kind": "buckets"},
        "values": [
            {"v": "q1", "cut": {"lo": None, "hi": 2.5}},
            {"v": "q4", "cut": {"lo": 2.5, "hi": None}},
            {"v": "__unset__", "is_unset": True},
        ],
    }
    # Text that reads as a number is not a number.
    assert totals("retries", retries) == ({"q1": 4, "q4": 4, "__unset__": 2}, 11)
    # Read on its own, a key's totals are the same.
    assert hurt.value_totals(
        observe_project, config, WEEK, None, {"key": "plan"}, plans
    ) == totals("plan", plans)


def _number_totals(numbers: dict, values: list) -> dict:
    counts = (
        {"k": {"text": Counter(), "numbers": Counter(numbers), "unset": 0}},
        sum(numbers.values()),
    )
    res = {"property": {"kind": "buckets"}, "values": values}
    return hurt.value_totals(None, None, WEEK, None, {"key": "k"}, res, counts)[0]


POINT_GROUPS = [
    {"v": "q0", "cut": {"lo": 0, "hi": 0}},
    {"v": "q4", "cut": {"lo": 0, "hi": None}},
]


def test_a_point_group_counts_its_own_value_and_the_range_above_leaves_it_out():
    assert _number_totals({0.0: 60, 3.0: 40}, POINT_GROUPS) == {"q0": 60, "q4": 40}
    # A unit below every listed group is in none of them.
    assert _number_totals({-1.0: 5, 0.0: 60, 3.0: 40}, POINT_GROUPS) == {
        "q0": 60,
        "q4": 40,
    }


def test_a_listed_group_counts_only_its_own_cut():
    assert _number_totals({0.0: 6, 3.0: 4}, POINT_GROUPS[:1]) == {"q0": 6}
    q2 = [{"v": "q2", "cut": {"lo": 1, "hi": 3}}]
    numbers = {0.0: 6, 1.0: 2, 2.0: 3, 3.0: 4, 9.0: 1}
    assert _number_totals(numbers, q2) == {"q2": 5}


def test_a_rounded_point_cut_still_holds_its_value():
    values = [
        {"v": "q0", "cut": {"lo": 0.1235, "hi": 0.1235}},
        {"v": "q4", "cut": {"lo": 0.1235, "hi": None}},
    ]
    assert _number_totals({0.123456: 7, 0.5: 3}, values) == {"q0": 7, "q4": 3}


def test_number_group_totals_match_how_split_groups_its_units():
    from tracer.services.topics import split

    units = [{"raw": 0, "n": 60}] + [{"raw": r, "n": 10} for r in (1, 2, 3, 4)]
    groups = split._value_groups(units)
    values = [split._value_out({**v, "sessions": 0}) for v in groups["values"]]
    assert [v["v"] for v in values][0] == "q0"
    by_split = Counter()
    for u in units:
        by_split[u["g"]] += u["n"]
    # The window also holds units outside the topics, at -1 and 9.
    numbers = {float(u["raw"]): u["n"] for u in units} | {-1.0: 5, 9.0: 2}
    totals = _number_totals(numbers, values)
    top = values[-1]["v"]
    assert totals == {v: by_split[v] + (2 if v == top else 0) for v in by_split}


def test_the_point_group_can_rank_on_falls_short(fake_stats):
    res = {
        "values": [{**POINT_GROUPS[0], "label": "None"}, POINT_GROUPS[1]],
        "rows": [
            {
                "topic_id": "t1",
                "sessions": 40,
                "cells": [{"v": "q0", "sessions": 30}, {"v": "q4", "sessions": 10}],
            }
        ],
    }
    totals = _number_totals({0.0: 60, 3.0: 40}, res["values"])
    prop = {**PROMPT, "key": "retry_count"}
    out = hurt.short_candidates(res, prop, {"t1": "Missed"}, totals, 100)
    assert [c["v"] for c in out] == ["q0"]
    assert out[0]["value"] == pytest.approx(30 / 60)
    assert out[0]["rest"] == pytest.approx(10 / 40)
    assert fake_stats.fisher[-1] == (30, 60, 10, 40)
