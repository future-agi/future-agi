"""What a group on the conversation map means (map_explain, E34).

The map model is a hand-built E33 dict (``_load_model`` is replaced), so these
tests pin the explain rules: counts and change, chips and definitions,
keywords, what stands out, typical members and edge cases with reasons,
nearest groups, links, actions, failing parts, selections and windows.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from tracer.models.topics import TopicReviewItem
from tracer.services.topics import map_explain
from tracer.services.topics.map_explain import (
    MapUnavailable,
    TargetGone,
    _chip,
    _cluster_actions,
    _Context,
    definition_line,
    keywords,
    stands_out,
    terms_of,
    tokens,
)
from tracer.tests._topics import topic

pytestmark = pytest.mark.django_db

DAYS = [(date(2026, 11, 26) + timedelta(days=i)).isoformat() for i in range(14)]
OUTCOMES = {"resolved", "partial", "escalated", "unresolved", "unclear"}


def dot(
    pid,
    cluster_id,
    x,
    y,
    *,
    day=10,
    outcome="resolved",
    summary="",
    attrs=None,
    lobe_id=None,
    edge=False,
    links=None,
    sessions=10,
    topic_id=None,
    sub_topic_id=None,
):
    return {
        "id": pid,
        "x": float(x),
        "y": float(y),
        "z": 0.0,
        "cluster_id": cluster_id,
        "topic_id": topic_id,
        "outcome": outcome,
        "feeling": "",
        "day": day,
        "placed": False,
        "attrs": attrs or {},
        "summary": summary,
        "sessions": sessions,
        "lobe_id": lobe_id,
        "sub_topic_id": sub_topic_id,
        "edge": edge,
        "matches": True,
        "links": links or {},
    }


def mix(**counts):
    return {key: counts.get(key, 0) for key in OUTCOMES}


def cluster(
    cid,
    name,
    *,
    kind="topic",
    topic_id=None,
    centroid=(0.0, 0.0, 0.0),
    radius=2.0,
    size=0,
    prev=0,
    dots=0,
    outcome_mix=None,
    flags=None,
    lobes=None,
    neighbors=None,
    links=None,
    emerging=None,
    region=None,
):
    return {
        "id": cid,
        "kind": kind,
        "topic_id": topic_id,
        "name": name,
        "short_name": name,
        "centroid": list(centroid),
        "radius": radius,
        "size": size,
        "prev_size": prev,
        "share": 0.0,
        "dots": dots,
        "outcome_mix": outcome_mix or mix(),
        "flags": {
            "new": False,
            "no_tool": False,
            "grew": False,
            "handoff_expected": False,
            "hidden": False,
            "merged": False,
            "sorting": False,
            **(flags or {}),
        },
        "since": None,
        "emerging": emerging,
        "lobes": lobes or [],
        "neighbors": neighbors or [],
        "region": region,
        "links": links or [],
        "merged_into": None,
        "color_index": 2,
    }


def model_of(
    points, clusters, *, lens="want", total=1150, story_key="prompt_version", state="ok"
):
    return {
        "layout_version": "v9-2",
        "refreshed_at": None,
        "bounds": None,
        "meta": {
            "lens": lens,
            "lens_label": lens,
            "unit": "sessions",
            "unit_label": {"one": "session", "many": "sessions"},
            "sessions_per_point": 10,
            "min_dots": 10,
            "total": total,
            "total_all": total,
            "days": DAYS,
            "window": {"this": [7, 13], "last": [0, 6]},
            "releases": [],
            "highlights": [],
            "answer": None,
            "caption": None,
            "attr_keys": ["prompt_version", "model"],
            "story_key": story_key,
            "filter_note": None,
            "matched": None,
            "state": state,
            "sorting_pct": None,
            "layout_queued": False,
        },
        "points": points,
        "clusters": clusters,
    }


@pytest.fixture
def world(observe_project):
    """A want-lens map: Refund status (with a failing part, two edge cases and
    last week's dots), Billing, Shipping, Other and a suggested group."""
    project = observe_project
    refund = topic(
        project,
        "Refund status",
        description="Customers ask where their refund is. They want a date.",
    )
    billing = topic(project, "Billing")
    shipping = topic(project, "Shipping")
    did_a = topic(project, "Looked up the order", lens="did")
    did_b = topic(project, "Said done while pending", lens="did")
    item = TopicReviewItem.objects.create(
        project=project,
        lens="want",
        proposed_name="Promo codes",
        sessions=50,
        quotes=[
            {"quote": "Where is my promo code?", "session_id": "s-1"},
            {"quote": "Code says expired", "session_id": ""},
            {"quote": "A third quote", "session_id": "s-3"},
        ],
    )
    R, B, S = str(refund.id), str(billing.id), str(shipping.id)
    lobe_id = f"{R}:fail"
    sug = f"sug:{item.id}"
    v23 = {"prompt_version": "v2.3", "model": "gpt"}
    v24 = {"prompt_version": "v2.4", "model": "gpt"}
    pts = []
    for k in range(18):
        pts.append(
            dot(
                f"ra{k}",
                R,
                0.1 * k,
                0.0,
                summary=f"Asked about refund timing variant {k % 4}",
                attrs=v23,
                links={"did": str(did_a.id)},
                topic_id=R,
            )
        )
    for k in range(20):
        pts.append(
            dot(
                f"rl{k}",
                R,
                1.5 + 0.01 * k,
                0.5,
                outcome="unresolved",
                summary="Refund status said done while still pending",
                attrs=v24,
                lobe_id=lobe_id,
                links={"did": str(did_a.id if k < 10 else did_b.id)},
                topic_id=R,
            )
        )
    pts.append(
        dot(
            "rn",
            R,
            4.6,
            0.0,
            summary="Asked about an invoice charge",
            attrs=v23,
            edge=True,
            links={"did": str(did_a.id)},
            topic_id=R,
        )
    )
    pts.append(
        dot(
            "rf",
            R,
            -4.0,
            -4.0,
            summary="Something unusual happened here",
            attrs=v23,
            edge=True,
            links={"did": str(did_a.id)},
            topic_id=R,
        )
    )
    for k in range(10):
        pts.append(
            dot(
                f"rp{k}",
                R,
                0.2 * k,
                -0.3,
                day=3,
                sessions=30,
                outcome="resolved" if k % 2 else "unresolved",
                summary="Last week refund question",
                attrs=v23,
                topic_id=R,
            )
        )
    for k in range(30):
        pts.append(
            dot(
                f"b{k}",
                B,
                5.0 + 0.05 * k,
                0.0,
                summary="Invoice charged twice on card",
                attrs=v23,
                topic_id=B,
            )
        )
    for k in range(30):
        pts.append(
            dot(
                f"s{k}",
                S,
                0.0,
                6.0 + 0.05 * k,
                summary="Parcel delivery late from courier",
                attrs=v23,
                topic_id=S,
            )
        )
    for k in range(10):
        pts.append(
            dot(
                f"o{k}",
                "other",
                10.0,
                10.0,
                outcome="unclear",
                summary="Random chatter question",
                attrs=v23,
            )
        )
    for k in range(5):
        pts.append(
            dot(
                f"e{k}",
                sug,
                -8.0 + 0.1 * k,
                8.0,
                day=12,
                summary="Promo code not applied",
                outcome="unclear",
                attrs=v23,
            )
        )
    lobe = {
        "id": lobe_id,
        "name": "Prompt v2.4 part",
        "centroid": [1.6, 0.5, 0.0],
        "radius": 0.5,
        "size": 200,
        "dots": 20,
        "outcome_mix": mix(unresolved=200),
        "top_attrs": [{"key": "prompt_version", "v": "v2.4"}],
        "since_day": 7,
        "why": "Prompt v2.4 100% here vs 50% overall · 100% failed",
    }
    clusters = [
        cluster(
            R,
            "Refund status",
            topic_id=R,
            centroid=(0.8, 0.2, 0.0),
            size=400,
            prev=300,
            dots=40,
            outcome_mix=mix(resolved=200, unresolved=200),
            lobes=[lobe],
            neighbors=[B, S],
            links=[
                {
                    "lens": "short",
                    "cluster_id": "x",
                    "name": "Tool failed",
                    "share": 1.0,
                }
            ],
        ),
        cluster(
            B,
            "Billing",
            topic_id=B,
            centroid=(5.7, 0.0, 0.0),
            size=300,
            prev=300,
            dots=30,
            outcome_mix=mix(resolved=300),
            neighbors=[R, S],
        ),
        cluster(
            S,
            "Shipping",
            topic_id=S,
            centroid=(0.0, 6.7, 0.0),
            size=300,
            prev=300,
            dots=30,
            outcome_mix=mix(resolved=300),
            neighbors=[R, B],
        ),
        cluster(
            "other",
            "Other",
            kind="other",
            centroid=(10.0, 10.0, 0.0),
            size=100,
            prev=100,
            dots=10,
            outcome_mix=mix(unclear=100),
        ),
        cluster(
            sug,
            "Promo codes",
            kind="emerging",
            centroid=(-8.0, 8.0, 0.0),
            radius=1.0,
            size=50,
            dots=5,
            flags={"new": True},
            emerging={
                "review_id": str(item.id),
                "first_seen": DAYS[10],
                "sessions": 50,
                "daily": [0] * 10 + [5, 10, 15, 20],
                "merge_into": {"topic_id": B, "name": "Billing"},
            },
        ),
    ]
    return {
        "project": project,
        "model": model_of(pts, clusters),
        "R": R,
        "B": B,
        "S": S,
        "lobe": lobe_id,
        "sug": sug,
        "did_a": str(did_a.id),
        "did_b": str(did_b.id),
    }


@pytest.fixture
def explain(monkeypatch):
    """explain() over a given model."""

    def run(world_or_model, target, *, window="this", lens="want", project=None):
        model = world_or_model["model"] if "model" in world_or_model else world_or_model
        project = project or world_or_model.get("project")
        monkeypatch.setattr(map_explain, "_load_model", lambda _project, _lens: model)
        return map_explain.explain(project, lens, target, window=window)

    return run


# ─── Words ───────────────────────────────────────────────────────────────────
def test_tokens_drop_short_digit_and_stop_words():
    assert tokens("The user's order 123 is still pending!") == [
        None,
        None,
        "order",
        None,
        None,
        None,
        "pending",
        None,
    ]
    assert terms_of("Refund status pending") == frozenset(
        {"refund", "status", "pending", "refund status", "status pending"}
    )


def test_keywords_drop_stop_words_digits_and_name_words_and_are_stable():
    inside = [
        {"summary": "refund status pending order 123 the user asked"} for _ in range(10)
    ]
    outside = [{"summary": "invoice charged twice card"} for _ in range(10)]
    first = keywords(inside, outside, ["Refund"], 5)
    again = keywords(inside, outside, ["Refund"], 5)
    assert first == again
    terms = [k["term"] for k in first]
    assert terms == ["pending order", "status pending"]
    assert all("refund" not in t and "123" not in t and "user" not in t for t in terms)
    assert first[0] == {"term": "pending order", "here": 1.0, "rest": 0.0, "lift": 99.0}


def test_keywords_skip_terms_common_across_the_lens():
    inside = [{"summary": "pending order"} for _ in range(10)]
    outside = [{"summary": "nothing alike"} for _ in range(10)]
    lens = inside + [{"summary": "pending order"} for _ in range(30)] + outside
    from collections import Counter

    lens_df = Counter()
    for point in lens:
        lens_df.update(terms_of(point["summary"]))
    found = keywords(inside, outside, [], 5, lens_df=lens_df, lens_n=len(lens))
    assert found == []


def test_definition_is_the_first_sentence_within_80_characters():
    assert definition_line(
        "Customers ask where their refund is. They want a date."
    ) == ("Customers ask where their refund is")
    long = "word " * 40 + "end."
    cut = definition_line(long)
    assert len(cut) <= 80
    assert cut.endswith("…")
    assert definition_line("") == ""


# ─── Chips ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "kind, flags, chip",
    [
        ("emerging", {"new": True}, "New group"),
        ("added", {}, "Sorting"),
        ("topic", {"sorting": True, "new": True}, "Sorting"),
        ("behaviour", {"new": True}, "Map only"),
        ("topic", {"new": True, "no_tool": True}, "New"),
        ("topic", {"no_tool": True, "hidden": True}, "No tool"),
        ("topic", {"hidden": True}, "Hidden"),
        ("topic", {}, None),
    ],
)
def test_chip_priority(kind, flags, chip):
    assert _chip({"kind": kind, "flags": flags}) == chip


# ─── A group ─────────────────────────────────────────────────────────────────
def test_a_group_this_week_counts_from_the_map(world, explain):
    result = explain(world, {"cluster_id": world["R"]})
    assert result["kind"] == "cluster"
    assert result["cluster_id"] == world["R"]
    assert result["name"] == "Refund status"
    assert result["sessions"] == 400
    assert result["outcome_mix"] == mix(resolved=200, unresolved=200)
    assert set(result["outcome_mix"]) == OUTCOMES
    assert result["share"] == round(400 / 1150, 4)
    assert result["dots"] == 40
    assert result["change"] == {"label": "+33%", "dir": "up"}
    assert result["bad_share"] == 0.5
    assert result["bad_label"] == "Unresolved or Escalated"
    assert result["definition"] == "Customers ask where their refund is"
    assert result["chip"] is None
    assert result["text"] == "400 sessions · 50% failed"
    assert result["lobe"] == {
        "lobe_id": world["lobe"],
        "name": "Prompt v2.4 part",
        "sessions": 200,
        "why": "Prompt v2.4 100% here vs 50% overall · 100% failed",
    }
    assert result["clusters"] == [
        {
            "cluster_id": world["R"],
            "name": "Refund status",
            "sessions": 400,
            "share": 1.0,
        }
    ]


def test_change_is_new_or_none(world, explain):
    model = world["model"]
    refund = next(c for c in model["clusters"] if c["id"] == world["R"])
    refund["flags"]["new"] = True
    assert explain(world, {"cluster_id": world["R"]})["change"] == {
        "label": "New",
        "dir": "new",
    }
    refund["flags"]["new"] = False
    refund["prev_size"] = 400
    assert explain(world, {"cluster_id": world["R"]})["change"] is None


def test_group_keywords_skip_its_name(world, explain):
    result = explain(world, {"cluster_id": world["R"]})
    terms = [k["term"] for k in result["keywords"]]
    assert terms == ["timing variant", "pending"]
    assert result == explain(world, {"cluster_id": world["R"]})


def test_stands_out_more_and_fails_rows():
    inside = []
    for k in range(20):
        inside.append(
            dot(
                f"a{k}",
                "c",
                0,
                0,
                outcome="unresolved",
                attrs={
                    "prompt_version": "v2.4",
                    "model": "gpt",
                    "tool_name": "refund_lookup" if k < 15 else "search",
                },
            )
        )
    for k in range(20):
        inside.append(
            dot(
                f"b{k}",
                "c",
                0,
                0,
                outcome="resolved",
                attrs={
                    "prompt_version": "v2.3",
                    "model": "gpt",
                    "tool_name": "refund_lookup" if k < 15 else "search",
                },
            )
        )
    compare = [
        dot(
            f"x{k}",
            "d",
            0,
            0,
            attrs={
                "prompt_version": "v2.3",
                "model": "gpt",
                "tool_name": "refund_lookup" if k < 3 else "billing",
            },
        )
        for k in range(60)
    ]
    rows = stands_out(inside, compare, ["prompt_version", "model", "tool_name"])
    assert [(r["key"], r["v"], r["kind"]) for r in rows] == [
        ("prompt_version", "v2.4", "fails"),
        ("tool_name", "refund_lookup", "more"),
    ]
    fails = rows[0]
    assert fails["bad_here"] == 1.0
    assert fails["bad_rest"] == 0.0
    assert fails["label"] == "Prompt version"
    assert rows[1]["bad_here"] is None
    assert rows[1]["label"] == "Tool"
    # One row per key, so "search" never shows next to refund_lookup.
    assert len({r["key"] for r in rows}) == len(rows)


def test_stands_out_needs_enough_dots_to_fail():
    inside = [
        dot(f"a{k}", "c", 0, 0, outcome="unresolved", attrs={"region": "eu"})
        for k in range(9)
    ]
    inside += [
        dot(f"b{k}", "c", 0, 0, outcome="resolved", attrs={"region": "us"})
        for k in range(40)
    ]
    compare = [dot(f"x{k}", "d", 0, 0, attrs={"region": "eu"}) for k in range(40)]
    rows = stands_out(inside, compare, ["region"])
    # 9 eu dots fail every time but are fewer than 10, and eu is rarer here
    # than in the comparison set.
    assert all(r["v"] != "eu" for r in rows)
    assert [(r["v"], r["kind"]) for r in rows] == [("us", "more")]


def test_a_selection_stands_out_only_by_what_is_more_common_in_it():
    # Every selected dot is on v2.4, against 85% of the rest of the map: 15
    # points more, though not 1.3× as common. UK dots fail far more inside
    # the selection but are rarer in it than elsewhere; afternoons are 3
    # points more common.
    inside = []
    for k in range(120):
        inside.append(
            dot(
                f"s{k}",
                "c",
                0,
                0,
                outcome="unresolved" if k < 12 else "resolved",
                attrs={
                    "prompt_version": "v2.4",
                    "country": "UK" if k < 12 else "US",
                    "time": "Afternoon" if k < 52 else "Morning",
                },
            )
        )
    compare = []
    for k in range(400):
        compare.append(
            dot(
                f"x{k}",
                "d",
                0,
                0,
                attrs={
                    "prompt_version": "v2.4" if k < 340 else "v2.3",
                    "country": "UK" if k < 52 else "US",
                    "time": "Afternoon" if k < 160 else "Morning",
                },
            )
        )
    keys = ["prompt_version", "country", "time"]

    rows = stands_out(inside, compare, keys, selection=True)

    assert [(r["key"], r["v"], r["kind"]) for r in rows] == [
        ("prompt_version", "v2.4", "more")
    ]
    assert rows[0]["share"] == 1.0 and rows[0]["rest"] == 0.85
    # A group's own panel keeps the stricter rule.
    assert all(r["key"] != "prompt_version" for r in stands_out(inside, compare, keys))


def test_typical_rows_are_the_nearest_distinct_members(world, explain):
    result = explain(world, {"cluster_id": world["R"]})
    typical = [row["unit_id"] for row in result["typical"]]
    assert len(typical) == 3
    assert typical[0] == "ra8"
    assert set(typical) == {"ra7", "ra8", "ra9"}
    assert len({row["summary"] for row in result["typical"]}) == 3
    assert result["typical"][0]["day_label"] == "Dec 6"


def test_edge_cases_carry_their_reason(world, explain):
    result = explain(world, {"cluster_id": world["R"]})
    edges = result["edge_cases"]
    assert [e["unit_id"] for e in edges] == ["rn", "rf"]
    assert edges[0]["reason"] == "Sits nearer Billing"
    assert edges[0]["closer_to"] == {"cluster_id": world["B"], "name": "Billing"}
    assert edges[1]["reason"] == "Far from the centre"
    assert edges[1]["closer_to"] is None


def test_wanted_reasons_on_another_grouping(observe_project, explain):
    project = observe_project
    refund = topic(project, "Refund status")
    cancel = topic(project, "Cancel subscription")
    failed = topic(project, "Tool failed", lens="short")
    F, W1, W2 = str(failed.id), str(refund.id), str(cancel.id)
    pts = [
        dot(
            f"f{k}",
            F,
            0.1 * k,
            0.0,
            outcome="unresolved",
            summary=f"Tool call broke step {k}",
            links={"want": W1},
            topic_id=F,
        )
        for k in range(10)
    ]
    pts.append(
        dot(
            "odd1",
            F,
            0.3,
            0.1,
            outcome="unresolved",
            summary="Cancel flow tool broke",
            links={"want": W2},
            topic_id=F,
        )
    )
    pts.append(
        dot(
            "odd2",
            F,
            -3.0,
            -3.0,
            outcome="unresolved",
            summary="Another cancel attempt",
            links={"want": W2},
            edge=True,
            topic_id=F,
        )
    )
    clusters = [
        cluster(
            F,
            "Tool failed",
            topic_id=F,
            centroid=(0.4, 0.0, 0.0),
            size=120,
            prev=100,
            dots=12,
            outcome_mix=mix(unresolved=120),
            links=[
                {
                    "lens": "want",
                    "cluster_id": W1,
                    "name": "Refund status",
                    "share": 0.83,
                }
            ],
        ),
    ]
    model = model_of(pts, clusters, lens="short", total=120, story_key=None)
    result = explain(
        {"model": model, "project": project}, {"cluster_id": F}, lens="short"
    )
    assert [e["reason"] for e in result["edge_cases"]] == [
        "Wanted: Cancel subscription",
        "Wanted: Cancel subscription",
    ]
    assert result["edge_cases"][0]["unit_id"] == "odd2"
    # The big want's nearest member leads the typical rows.
    assert result["typical"][0]["unit_id"] != "odd1"
    # The map's own links pair short with want: kept as they are.
    assert result["links"] == [
        {"lens": "want", "cluster_id": W1, "name": "Refund status", "share": 0.83}
    ]
    assert result["actions"]["why_query"]["metric"] == "ended_badly"


def test_neighbours_differ_by_numbers_and_a_word(world, explain):
    result = explain(world, {"cluster_id": world["R"]})
    neighbours = result["neighbors"]
    assert [n["cluster_id"] for n in neighbours] == [world["B"], world["S"]]
    billing = neighbours[0]
    assert billing["name"] == "Billing"
    assert billing["sessions"] == 300
    assert billing["diff"][0] == {"label": "Unresolved", "here": "50%", "there": "0%"}
    assert billing["diff"][1] == {"label": "v2.4", "here": "50%", "there": "0%"}
    assert len(billing["keywords"]) <= 2
    assert "charged twice" in billing["keywords"]


def test_a_neighbour_row_keeps_a_term_when_none_clears_the_bar():
    """Every neighbour row names a keyword: with no term clearly more common
    there than here, the one most held there against here, never a word of
    the group's own name."""

    def terms(point):
        return frozenset(point["t"])

    there = [{"t": ["refund", "bank"]}] * 2 + [{"t": ["refund"]}]
    here = [{"t": ["refund", "bank"]}] * 2 + [{"t": ["refund"]}] * 2

    assert map_explain.keywords(there, here, [], terms=terms) == []
    assert map_explain.top_term(there, here, [], terms=terms) == "bank"
    named = map_explain.top_term(there, here, ["Bank transfers"], terms=terms)
    assert named == "refund"
    # A term held by fewer than two is none.
    assert map_explain.top_term([{"t": ["x"]}], here, [], terms=terms) is None


def test_links_tally_the_dots_when_the_map_pairs_elsewhere(world, explain):
    result = explain(world, {"cluster_id": world["R"]})
    # The map's want links point at short; the panel wants What the AI did.
    assert result["links"] == [
        {
            "lens": "did",
            "cluster_id": world["did_a"],
            "name": "Looked up the order",
            "share": 0.75,
        },
        {
            "lens": "did",
            "cluster_id": world["did_b"],
            "name": "Said done while pending",
            "share": 0.25,
        },
    ]


def test_actions_of_a_topic_group(world, explain):
    actions = explain(world, {"cluster_id": world["R"]})["actions"]
    assert actions["topic_route"] == {"lens": "want", "topic_id": world["R"]}
    assert actions["why_query"] == {
        "metric": "resolution_rate",
        "topic_id": world["R"],
        "lens": "want",
    }
    assert actions["can_rename"] is True
    assert actions["can_merge"] is True
    assert actions["can_split"] is True
    assert [part["name"] for part in actions["split"]] == [
        "Prompt v2.4 part",
        "Rest of Refund status",
    ]
    assert len(actions["split"][0]["unit_ids"]) == 20
    assert actions["split"][0]["sessions"] == 200
    assert actions["merge_targets"] == [
        {
            "cluster_id": world["B"],
            "topic_id": world["B"],
            "name": "Billing",
            "sessions": 300,
            "suggested": True,
        },
        {
            "cluster_id": world["S"],
            "topic_id": world["S"],
            "name": "Shipping",
            "sessions": 300,
            "suggested": False,
        },
    ]


def test_other_has_no_page_and_cannot_be_renamed(world, explain):
    result = explain(world, {"cluster_id": "other"})
    assert result["definition"] == "Fits no group yet"
    actions = result["actions"]
    assert actions["topic_route"] is None
    assert actions["why_query"] is None
    assert actions["can_rename"] is False
    assert actions["can_merge"] is False
    assert actions["can_split"] is False


def test_a_suggested_group(world, explain):
    result = explain(world, {"cluster_id": world["sug"]})
    assert result["chip"] == "New group"
    actions = result["actions"]
    assert actions["topic_route"] is None
    assert actions["can_rename"] is False
    assert actions["can_merge"] is False
    assert actions["merge_targets"][0] == {
        "cluster_id": world["B"],
        "topic_id": world["B"],
        "name": "Billing",
        "sessions": 300,
        "suggested": True,
    }
    typical = result["typical"]
    assert len(typical) == 3
    assert typical[0] == {
        "unit_id": "s-1",
        "summary": "“Where is my promo code?”",
        "outcome": "unclear",
        "day": 13,
        "day_label": "Dec 9",
    }
    assert typical[1]["summary"] == "“Code says expired”"
    assert typical[1]["unit_id"] == ""
    assert typical[2]["unit_id"].startswith("e")


def test_a_group_of_the_ai_s_own_steps(observe_project, explain):
    project = observe_project
    looped = topic(project, "Looped on the refund tool", lens="did")
    D = str(looped.id)
    pts = [
        dot(
            f"d{k}",
            D,
            0.1 * k,
            0.0,
            summary="Called refund tool again and again",
            topic_id=D,
        )
        for k in range(12)
    ]
    clusters = [
        cluster(
            D,
            "Looped on the refund tool",
            kind="behaviour",
            topic_id=D,
            size=120,
            dots=12,
            outcome_mix=mix(unresolved=120),
            region="failed_quietly",
        )
    ]
    model = model_of(pts, clusters, lens="did", total=120, story_key=None)
    result = explain(
        {"model": model, "project": project}, {"cluster_id": D}, lens="did"
    )
    assert result["chip"] == "Map only"
    assert result["definition"] == "Failed quietly · the agent’s own steps"
    assert result["actions"]["topic_route"] is None
    assert result["actions"]["can_rename"] is True


def test_a_merged_group_cannot_be_renamed(world):
    ctx = _Context(world["project"], "want", world["model"], "this")
    merged = cluster("m1", "Old refunds", topic_id=world["R"], flags={"merged": True})
    actions = _cluster_actions(ctx, merged, [], [], [])
    assert actions["can_rename"] is False
    added = cluster("a1", "New topic", kind="added", topic_id=world["R"])
    assert _cluster_actions(ctx, added, [], [], [])["can_merge"] is False


# ─── A failing part ──────────────────────────────────────────────────────────
def test_a_failing_part_against_the_rest_of_its_group(world, explain):
    result = explain(world, {"lobe_id": world["lobe"]})
    assert result["kind"] == "lobe"
    assert result["cluster_id"] == world["R"]
    assert result["lobe_id"] == world["lobe"]
    assert result["name"] == "Prompt v2.4 part"
    assert result["definition"] == "Failing part of Refund status"
    assert result["sessions"] == 200
    assert result["dots"] == 20
    assert result["neighbors"] == []
    assert result["links"] == []
    assert [k["term"] for k in result["keywords"]] == ["pending"]
    assert result["stands_out"][0]["key"] == "prompt_version"
    assert result["stands_out"][0]["v"] == "v2.4"
    actions = result["actions"]
    assert actions["topic_route"] == {"lens": "want", "topic_id": world["R"]}
    assert [p["name"] for p in actions["split"]] == [
        "Prompt v2.4 part",
        "Rest of Refund status",
    ]
    assert actions["can_split"] is True
    assert actions["can_rename"] is False
    assert result["lobe"]["lobe_id"] == world["lobe"]


def test_a_failing_part_keeps_the_value_on_all_of_it(observe_project, explain):
    """Prompt v2.4 is on all of the part and on most of the rest of its
    group: the dots' lift rule drops it, the part's own map row keeps it.
    The paired grouping's group that names the part is not an attribute."""
    project = observe_project
    refund = topic(project, "Refund status")
    said = topic(project, "Said done while pending", lens="did")
    R, D = str(refund.id), str(said.id)
    lobe_id = f"{R}:fail"
    pts = [
        dot(
            f"p{k}",
            R,
            1.5 + 0.01 * k,
            0.5,
            outcome="unresolved",
            summary="Said the refund was done while it was pending",
            attrs={"prompt_version": "v2.4"},
            lobe_id=lobe_id,
            links={"did": D},
            topic_id=R,
        )
        for k in range(20)
    ]
    pts += [
        dot(
            f"r{k}",
            R,
            0.1 * k,
            0.0,
            summary=f"Asked when the refund lands {k % 4}",
            attrs={"prompt_version": "v2.4" if k % 5 else "v2.3"},
            topic_id=R,
        )
        for k in range(40)
    ]
    lobe = {
        "id": lobe_id,
        "name": "Said done while pending",
        "centroid": [1.6, 0.5, 0.0],
        "radius": 0.5,
        "size": 200,
        "dots": 20,
        "outcome_mix": mix(unresolved=200),
        "top_attrs": [
            {
                "key": "did",
                "label": "What the AI did",
                "v": D,
                "v_label": "Said done while pending",
                "share": 1.0,
                "rest": 0.0,
                "lift": 50.0,
            },
            {
                "key": "prompt_version",
                "label": "Prompt version",
                "v": "v2.4",
                "v_label": "Prompt v2.4",
                "share": 1.0,
                "rest": 0.8,
                "lift": 1.25,
            },
        ],
        "since_day": 7,
        "why": "Prompt v2.4 100% here vs 87% overall · 100% failed",
    }
    clusters = [
        cluster(
            R,
            "Refund status",
            topic_id=R,
            centroid=(0.8, 0.2, 0.0),
            size=600,
            prev=500,
            dots=60,
            outcome_mix=mix(resolved=400, unresolved=200),
            lobes=[lobe],
        )
    ]
    model = model_of(pts, clusters, total=600)
    # The dots alone find nothing: 100% here against 80% in the rest.
    in_pts = [p for p in pts if p["lobe_id"] == lobe_id]
    rest = [p for p in pts if p["lobe_id"] != lobe_id]
    assert stands_out(in_pts, rest, ["prompt_version", "model"]) == []

    result = explain({"model": model, "project": project}, {"lobe_id": lobe_id})
    rows = result["stands_out"]
    assert [(r["key"], r["v"]) for r in rows] == [("prompt_version", "v2.4")]
    assert rows[0]["share"] == 1.0
    assert rows[0]["rest"] == 0.8
    assert rows[0]["v_label"] == "Prompt v2.4"
    assert rows[0]["kind"] == "more"


def test_repeated_summaries_still_fill_typical_and_edge_rows(observe_project, explain):
    """Summaries from one template read the same: the next dots that read
    differently (another outcome's dot, another reason) fill three typical
    rows and two edge cases, and no two rows read alike."""
    project = observe_project
    refund = topic(project, "Refund status")
    billing = topic(project, "Billing")
    R, B = str(refund.id), str(billing.id)
    said = "Asked when the refund lands"
    endings = ["resolved", "unresolved", "escalated"]
    pts = [
        dot(
            f"t{k}",
            R,
            0.1 * k,
            0.0,
            day=7 + k % 7,
            outcome=endings[k % 3],
            summary=said,
            topic_id=R,
        )
        for k in range(30)
    ]
    pts += [
        dot(f"e{k}", R, 3.0 + k, 3.0, day=7 + k, summary=said, edge=True, topic_id=R)
        for k in range(3)
    ]
    pts += [
        dot(f"b{k}", B, 8.0, 0.0, summary="Invoice charged twice", topic_id=B)
        for k in range(10)
    ]
    clusters = [
        cluster(
            R,
            "Refund status",
            topic_id=R,
            centroid=(1.5, 0.0, 0.0),
            size=330,
            prev=330,
            dots=33,
            outcome_mix=mix(resolved=110, unresolved=110, escalated=110),
            neighbors=[B],
        ),
        cluster(
            B,
            "Billing",
            topic_id=B,
            centroid=(8.0, 0.0, 0.0),
            size=100,
            prev=100,
            dots=10,
            outcome_mix=mix(resolved=100),
            neighbors=[R],
        ),
    ]
    model = model_of(pts, clusters, total=430, story_key=None)
    result = explain({"model": model, "project": project}, {"cluster_id": R})
    typical, edges = result["typical"], result["edge_cases"]
    assert [row["unit_id"] for row in typical] == ["t15", "t14", "t16"]
    assert {row["outcome"] for row in typical} == {
        "resolved",
        "escalated",
        "unresolved",
    }
    assert len(edges) == 2
    assert all(e["unit_id"].startswith("e") for e in edges)
    assert {e["reason"] for e in edges} == {
        "Sits nearer Billing",
        "Far from the centre",
    }


# ─── A selection ─────────────────────────────────────────────────────────────
def test_a_selection_mostly_in_one_failing_part(world, explain):
    ids = [f"rl{k}" for k in range(6)] + ["b0", "b1", "b2"]
    result = explain(world, {"unit_ids": ids})
    assert result["kind"] == "selection"
    assert result["cluster_id"] is None
    assert result["sessions"] == 90
    assert result["dots"] == 9
    assert result["clusters"] == [
        {
            "cluster_id": world["R"],
            "name": "Refund status",
            "sessions": 60,
            "share": round(60 / 90, 4),
        },
        {
            "cluster_id": world["B"],
            "name": "Billing",
            "sessions": 30,
            "share": round(30 / 90, 4),
        },
    ]
    assert result["suggested_name"] == "Refund status: prompt v2.4 part"
    assert result["name"] == result["suggested_name"]
    assert result["definition"] == "Mostly Refund status · 67% failed"
    assert result["text"] == "90 sessions · mostly Refund status · 67% failed"
    assert result["actions"] == {
        "topic_route": None,
        "why_query": None,
        "can_rename": False,
        "can_split": False,
        "can_merge": False,
        "split": [],
        "merge_targets": [],
    }
    assert result["neighbors"] == []
    assert result["links"] == []


def _booking(selected_summary, selected_outcome):
    pts = [
        dot(
            f"s{k}",
            "A",
            0.1 * k,
            0.0,
            summary=selected_summary,
            outcome=selected_outcome,
        )
        for k in range(6)
    ]
    pts += [
        dot(f"r{k}", "A", 2.0 + 0.1 * k, 0.0, summary="Book an appointment: booked.")
        for k in range(10)
    ]
    model = model_of(pts, [cluster("A", "Book an appointment", size=160, dots=16)])
    ctx = _Context(None, "want", model, "this")
    chosen = {f"s{k}" for k in range(6)}
    top_pts = [p for p in ctx.points if p["id"] in chosen]
    mixed, _ = map_explain._mix_of(top_pts)
    top = {"cluster_id": "A", "name": "Book an appointment"}
    return map_explain._part_of(
        ctx, top, top_pts, chosen, ["Book an appointment"], mixed
    )


def test_a_selection_inside_one_group_is_named_by_what_sets_it_apart():
    """With no failing part, standout value or keyword, the name prefill
    says the phrase the selection holds more than the rest of its group,
    else how it ends more often, and '(part)' only when neither does."""
    phrase = _booking("Book an appointment: moved to next week.", "resolved")
    assert phrase.startswith("Book an appointment: ")
    assert phrase != "Book an appointment (part)"
    assert "book" not in phrase.split(": ", 1)[1]
    ending = _booking("Book an appointment: booked.", "escalated")
    assert ending == "Book an appointment: escalated"
    same = _booking("Book an appointment: booked.", "resolved")
    assert same == "Book an appointment (part)"


def test_a_selection_with_nothing_apart_is_named_by_its_main_subtopic():
    """QA: 4 of 5 lasso prefills still read '<group> (part)'. With nothing
    else to name it by, a selection mostly in one subtopic takes its name,
    as the design names a part by what it holds."""
    pts = [
        dot(f"s{k}", "A", 0.1 * k, 0.0, summary="Return it.", sub_topic_id="ws")
        for k in range(5)
    ]
    pts.append(dot("s5", "A", 0.6, 0.0, summary="Return it.", sub_topic_id="dm"))
    pts += [
        dot(f"r{k}", "A", 2.0 + 0.1 * k, 0.0, summary="Return it.") for k in range(10)
    ]
    model = model_of(pts, [cluster("A", "Return an item", size=160, dots=16)])
    ctx = _Context(None, "want", model, "this")
    ctx.names = lambda ids: {"ws": "Wrong size", "dm": "Damaged"}
    chosen = {f"s{k}" for k in range(6)}
    top_pts = [p for p in ctx.points if p["id"] in chosen]
    mixed, _ = map_explain._mix_of(top_pts)
    top = {"cluster_id": "A", "name": "Return an item"}
    name = map_explain._part_of(ctx, top, top_pts, chosen, ["Return an item"], mixed)
    assert name == "Return an item: wrong size"
    # Spread over subtopics, none holding half: the fallback stays.
    for point, sub in zip(top_pts[:3], ("a", "b", "c"), strict=True):
        point["sub_topic_id"] = sub
    name = map_explain._part_of(ctx, top, top_pts, chosen, ["Return an item"], mixed)
    assert name == "Return an item (part)"


def test_an_edge_case_never_repeats_a_typical_sentence_as_just_far_out(
    observe_project, explain
):
    """Summaries from a few templates: an edge case may reuse a typical
    row's sentence only with a reason that tells it apart, never as just
    'Far from the centre'."""
    project = observe_project
    gifts = topic(project, "Gift cards")
    G = str(gifts.id)
    said = [
        "Gift cards: the agent sorted it out and the user confirmed.",
        "Gift cards: the user left without what they came for.",
        "Gift cards: the agent explained the next step but could not finish.",
    ]
    pts = [
        dot(f"g{k}", G, 0.1 * k, 0.0, day=7 + k % 7, summary=said[k % 3], topic_id=G)
        for k in range(30)
    ]
    pts += [
        dot(
            f"f{k}",
            G,
            6.0 + k,
            0.0,
            day=7 + k,
            summary=said[k % 3],
            edge=True,
            topic_id=G,
        )
        for k in range(3)
    ]
    clusters = [
        cluster(
            G,
            "Gift cards",
            topic_id=G,
            centroid=(1.5, 0.0, 0.0),
            size=330,
            prev=330,
            dots=33,
            outcome_mix=mix(resolved=330),
        )
    ]
    model = model_of(pts, clusters, total=330, story_key=None)
    result = explain({"model": model, "project": project}, {"cluster_id": G})
    typical = {row["summary"] for row in result["typical"]}
    assert len(typical) == 3
    for row in result["edge_cases"]:
        assert not (
            row["summary"] in typical and row["reason"] == "Far from the centre"
        )


def test_a_selection_across_groups(world, explain):
    result = explain(world, {"unit_ids": ["ra0", "b0", "s0"]})
    # Nothing in common to name it by: it says where it lies, never
    # "Selection" (the chip already says that).
    assert result["suggested_name"] == "Across 3 groups"
    assert result["definition"] == "Across 3 groups · 0% failed"
    assert result["text"] == "30 sessions · across 3 groups · 0% failed"


def test_a_selection_across_groups_says_none_of_their_names(world, explain):
    """In common never lists the names of the groups the dots are in, and
    one word alone does not name a selection across groups."""
    result = explain(world, {"unit_ids": ["ra0", "ra1", "b0", "b1", "s0", "s1"]})
    terms = " ".join(k["term"] for k in result["keywords"])
    for name in ("refund", "status", "billing", "shipping"):
        assert name not in terms
    name = result["suggested_name"]
    assert " " in name or name.startswith("Across")


# ─── Windows ─────────────────────────────────────────────────────────────────
def test_last_week_reads_the_dots_scaled_to_last_week(world, explain):
    result = explain(world, {"cluster_id": world["R"]}, window="last")
    assert result["sessions"] == 300
    assert result["outcome_mix"] == mix(resolved=150, unresolved=150)
    assert result["dots"] == 10
    assert result["change"] is None
    assert result["share"] == 1.0


def test_both_weeks_sum_the_dots(world, explain):
    result = explain(world, {"cluster_id": world["R"]}, window="both")
    assert result["sessions"] == 700
    assert result["dots"] == 50
    assert result["outcome_mix"] == mix(resolved=350, unresolved=350)


def test_a_failing_part_last_week_is_empty_not_gone(world, explain):
    result = explain(world, {"lobe_id": world["lobe"]}, window="last")
    assert result["dots"] == 0
    assert result["sessions"] == 0


# ─── Errors ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "target",
    [{"cluster_id": "nope"}, {"lobe_id": "nope:fail"}, {"unit_ids": ["missing"]}, {}],
)
def test_unknown_targets_are_gone(world, explain, target):
    with pytest.raises(TargetGone):
        explain(world, target)


@pytest.mark.parametrize("state", ["no_layout", "sorting"])
def test_a_map_that_is_not_drawn_is_unavailable(observe_project, explain, state):
    model = model_of([], [], state=state)
    with pytest.raises(MapUnavailable):
        explain({"model": model, "project": observe_project}, {"cluster_id": "x"})
