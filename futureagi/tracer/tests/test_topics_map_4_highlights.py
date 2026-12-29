"""The map's "Show me" links: ``map_lobes.highlights`` (map-4, F205).

Models are E33-shaped dicts built by hand; no database is touched."""

from __future__ import annotations

import pytest

from tracer.services.topics.map_lobes import highlights

pytestmark = pytest.mark.unit


def mix(resolved=0, partial=0, escalated=0, unresolved=0, unclear=0):
    return {
        "resolved": resolved,
        "partial": partial,
        "escalated": escalated,
        "unresolved": unresolved,
        "unclear": unclear,
    }


def cluster(cid, name, size, *, kind="topic", outcome=None, flags=None, **extra):
    return {
        "id": cid,
        "kind": kind,
        "topic_id": None if kind in ("other", "emerging") else cid,
        "name": name,
        "short_name": extra.pop("short_name", name),
        "size": size,
        "share": extra.pop("share", 0.05),
        "outcome_mix": outcome or mix(resolved=size),
        "flags": {
            "new": False,
            "no_tool": False,
            "hidden": False,
            "merged": False,
            **(flags or {}),
        },
        "since": extra.pop("since", None),
        "lobes": extra.pop("lobes", []),
        "links": extra.pop("links", []),
        "region": extra.pop("region", None),
        "merged_into": extra.pop("merged_into", None),
        **extra,
    }


def lobe(lid, name, size, unresolved, why):
    return {
        "id": lid,
        "name": name,
        "size": size,
        "outcome_mix": mix(resolved=size - unresolved, unresolved=unresolved),
        "why": why,
    }


def model(lens, clusters, many="sessions"):
    return {
        "meta": {"lens": lens, "unit_label": {"one": many[:-1], "many": many}},
        "clusters": clusters,
        "points": [],
    }


REFUND_WHY = "Prompt v2.4 100% here vs 86% overall · 91% failed · since Nov 24"


def support_want():
    return [
        cluster(
            "refund",
            "Refund status",
            12480,
            lobes=[lobe("refund:fail", "Prompt v2.4 part", 2840, 2584, REFUND_WHY)],
        ),
        cluster(
            "cancel", "Cancel subscription", 1320, flags={"new": True}, since="Nov 26"
        ),
        cluster(
            "sug:price",
            "Price match",
            410,
            kind="emerging",
            flags={"new": True},
            since="Nov 27",
        ),
        cluster(
            "address",
            "Change address",
            2200,
            outcome=mix(resolved=1100, unresolved=1100),
            share=0.02,
        ),
        cluster("other", "Other", 9000, kind="other"),
    ]


def test_what_users_want_leads_with_the_failing_part_then_new_then_suggested():
    items = highlights(model("want", support_want()))

    assert [item["id"] for item in items] == [
        "h-refund:fail",
        "h-new-cancel",
        "h-em-sug:price",
    ]
    assert items[0] == {
        "id": "h-refund:fail",
        "kind": "lobe",
        "label": "Refund status: failing part",
        "cluster_id": "refund",
        "lobe_id": "refund:fail",
        "text": f"2,840 sessions · {REFUND_WHY}",
    }
    assert items[1]["label"] == "New: Cancel subscription"
    assert items[1]["kind"] == "new"
    assert items[1]["text"] == "1,320 sessions · since Nov 26"
    assert items[2]["label"] == "Suggested: Price match"
    assert items[2]["kind"] == "emerging"
    assert items[2]["text"] == "410 sessions · since Nov 27"


def test_a_suggestion_is_never_taken_for_a_new_topic():
    clusters = [c for c in support_want() if c["id"] != "cancel"]

    items = highlights(model("want", clusters))

    assert [item["kind"] for item in items] == ["lobe", "emerging", "island-bad"]
    assert items[2] == {
        "id": "h-bad-address",
        "kind": "island-bad",
        "label": "Change address",
        "cluster_id": "address",
        "lobe_id": None,
        "text": "50% unresolved",
    }


def test_custom_lenses_follow_the_want_order_and_island_bad_fills_in():
    clusters = [
        cluster(
            "billing",
            "Billing",
            500,
            outcome=mix(resolved=250, unresolved=250),
            lobes=[
                lobe(
                    "billing:fail",
                    "Agent 1.9 part",
                    120,
                    100,
                    "Agent 1.9 100% here vs 20% overall · 83% failed",
                )
            ],
        ),
        cluster("refill", "Refill", 400, outcome=mix(resolved=100, unresolved=300)),
    ]

    items = highlights(model("lens_custom", clusters, many="runs"))

    assert [item["id"] for item in items] == ["h-billing:fail", "h-bad-refill"]
    assert items[0]["label"] == "Billing: Agent 1.9 part"
    assert items[0]["text"].startswith("120 runs · Agent 1.9")
    assert items[1]["text"] == "75% unresolved"


def test_where_it_falls_short_prefers_a_no_tool_group():
    clusters = [
        cluster(
            "tool-failed",
            "Tool failed",
            6000,
            short_name="Tool failed",
            lobes=[lobe("tool-failed:fail", "Refund status on v2.4", 900, 800, "why")],
        ),
        cluster(
            "worse", "Wrong answer", 3000, outcome=mix(resolved=600, unresolved=2400)
        ),
        cluster(
            "no-tool",
            "No tool for it",
            2000,
            outcome=mix(resolved=1000, unresolved=1000),
            flags={"no_tool": True},
        ),
    ]

    items = highlights(model("short", clusters))

    assert [item["id"] for item in items] == ["h-tool-failed:fail", "h-bad-no-tool"]
    assert items[0]["label"] == "Tool failed: Refund status on v2.4"


def test_what_the_ai_did_lists_the_failing_regions_in_order():
    clusters = [
        cluster(
            "w", "Looked it up and answered", 9000, kind="behaviour", region="worked"
        ),
        cluster(
            "loop",
            "Offered the same discount again",
            800,
            kind="behaviour",
            region="loops",
        ),
        cluster(
            "hand",
            "Handed over without a reason",
            700,
            kind="behaviour",
            region="hand_over",
        ),
        cluster(
            "quiet",
            "Said done while the tool said pending",
            1500,
            kind="behaviour",
            region="failed_quietly",
            short_name="Said done while pending",
            links=[
                {
                    "lens": "want",
                    "cluster_id": "refund",
                    "name": "Refund status",
                    "share": 0.82,
                }
            ],
            lobes=[
                {
                    "id": "quiet:fail",
                    "name": "From Refund status",
                    "size": 1200,
                    "outcome_mix": mix(),
                }
            ],
        ),
        cluster(
            "dead-small",
            "Couldn't, no next step",
            300,
            kind="behaviour",
            region="dead_ends",
        ),
        cluster(
            "dead",
            "Said it can't, no next step",
            1100,
            kind="behaviour",
            region="dead_ends",
        ),
    ]

    items = highlights(model("did", clusters))

    assert [item["id"] for item in items] == ["h-beh-quiet", "h-beh-dead", "h-beh-loop"]
    assert items[0] == {
        "id": "h-beh-quiet",
        "kind": "behaviour",
        "label": "Said done while pending",
        "cluster_id": "quiet",
        "lobe_id": "quiet:fail",
        "text": "1,500 sessions · 82% Refund status",
    }
    assert items[1]["text"] == "1,100 sessions"
    assert items[1]["lobe_id"] is None


def test_how_it_feels_leads_with_what_frustrated_users_wanted():
    clusters = [
        cluster(
            "frustrated",
            "Frustrated",
            3000,
            kind="feeling",
            links=[
                {
                    "lens": "want",
                    "cluster_id": "refund",
                    "name": "Refund status",
                    "share": 0.62,
                }
            ],
        ),
        cluster(
            "confused",
            "Confused",
            2000,
            kind="feeling",
            lobes=[lobe("confused:fail", "Agent 1.9 part", 400, 300, "why")],
        ),
    ]

    items = highlights(model("feel", clusters))

    assert items[0] == {
        "id": "h-feel",
        "kind": "behaviour",
        "label": "Frustrated: Refund status",
        "cluster_id": "frustrated",
        "lobe_id": None,
        "text": "62% of frustrated",
    }
    assert items[1]["id"] == "h-confused:fail"


def test_hidden_and_merged_groups_are_left_out_and_no_group_shows_twice():
    clusters = [
        cluster(
            "hidden",
            "Hidden one",
            9000,
            flags={"hidden": True},
            lobes=[lobe("hidden:fail", "Prompt v2.4 part", 5000, 5000, "why")],
        ),
        cluster(
            "merged",
            "Merged one",
            8000,
            merged_into="refund",
            flags={"new": True},
        ),
        cluster(
            "refund",
            "Refund status",
            5000,
            flags={"new": True},
            since="Nov 26",
            outcome=mix(resolved=2000, unresolved=3000),
            lobes=[lobe("refund:fail", "Prompt v2.4 part", 900, 800, "why")],
        ),
    ]

    items = highlights(model("want", clusters))

    assert [item["cluster_id"] for item in items] == ["refund"]
    assert items[0]["kind"] == "lobe"


def test_at_most_three_links():
    clusters = support_want() + [
        cluster(
            "bad2",
            "Wrong refund amount",
            900,
            outcome=mix(resolved=100, unresolved=800),
        ),
    ]

    assert len(highlights(model("want", clusters))) == 3


def test_an_empty_model_has_no_links():
    assert highlights({}) == []
    assert highlights(model("want", [])) == []
    assert highlights(model("did", [cluster("other", "Other", 10, kind="other")])) == []


def test_the_unit_word_comes_from_the_meta():
    items = highlights(model("want", support_want(), many="runs"))

    assert items[0]["text"].startswith("2,840 runs · ")
    assert items[1]["text"] == "1,320 runs · since Nov 26"


def test_expected_hand_overs_never_lead_the_failing_parts():
    # "Talk to a human" hands over by design: its part's 3,400 escalations
    # are the group working, so the refund part leads.
    talk = lobe("talk:fail", "Ignored request for a human", 3793, 100, "")
    talk["outcome_mix"] = mix(resolved=293, escalated=3400, unresolved=100)
    clusters = [
        cluster(
            "talk",
            "Talk to a human",
            9000,
            flags={"handoff_expected": True},
            lobes=[talk],
        ),
        *support_want(),
    ]

    items = highlights(model("want", clusters))

    assert items[0]["id"] == "h-refund:fail"
