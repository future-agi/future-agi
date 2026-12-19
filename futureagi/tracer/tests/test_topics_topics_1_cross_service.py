"""The pure rules behind "Which requests hit which failures"
(tracer/services/topics/cross.py): outcome buckets, the top pairs, the rows
with no standout cell, and which live topic each topic counts into."""

from __future__ import annotations

import pytest

from tracer.services.topics import cross


def cell(row, col, sessions, share):
    return {"row": row, "col": col, "sessions": sessions, "share_of_row": share}


def topic_row(topic_id, status="active", parent=None, merged_into=None):
    return {
        "id": topic_id,
        "name": topic_id,
        "status": status,
        "parent_id": parent,
        "merged_into_id": merged_into,
    }


# ── bucket ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("resolved", "resolved"),
        ("partially_resolved", "partial"),
        ("escalated", "escalated"),
        ("unresolved", "unresolved"),
        ("abandoned", "unresolved"),
        ("unclear", "unclear"),
        ("", "unclear"),
        (None, "unclear"),
        ("something new", "unclear"),
    ],
)
def test_bucket_maps_fact_outcomes_to_the_api_buckets(outcome, expected):
    assert cross.bucket(outcome) == expected


def test_every_bucket_is_one_of_the_five():
    assert set(cross.OUTCOME_BUCKET.values()) == set(cross.BUCKETS)


# ── hot_pairs ───────────────────────────────────────────────────────────────
def test_hot_pairs_need_the_share_and_the_sessions_and_skip_other():
    cells = [
        cell("a", "x", 40, 0.5),
        # Under 12% of its row.
        cell("a", "y", 90, 0.11),
        # Under 10 sessions.
        cell("b", "x", 9, 0.9),
        # The Other row never makes a tile.
        cell(None, "x", 500, 0.9),
        cell("b", "y", 10, 0.12),
    ]
    assert cross.hot_pairs(cells) == [cell("a", "x", 40, 0.5), cell("b", "y", 10, 0.12)]


def test_hot_pairs_order_by_sessions_then_share_and_cap_at_three():
    cells = [
        cell("a", "x", 20, 0.2),
        cell("b", "x", 30, 0.3),
        cell("c", "x", 30, 0.6),
        cell("d", "x", 25, 0.9),
        cell("e", "x", 20, 0.4),
    ]
    assert cross.hot_pairs(cells) == [
        cell("c", "x", 30, 0.6),
        cell("b", "x", 30, 0.3),
        cell("d", "x", 25, 0.9),
    ]


def test_hot_pairs_keep_the_order_of_full_ties():
    first, second = cell("a", "x", 12, 0.5), cell("b", "y", 12, 0.5)
    assert cross.hot_pairs([first, second]) == [first, second]
    assert cross.hot_pairs([second, first]) == [second, first]


def test_hot_pairs_of_nothing_is_nothing():
    assert cross.hot_pairs([]) == []


# ── no_standout ─────────────────────────────────────────────────────────────
def test_no_standout_counts_named_rows_without_a_cell_at_min_share():
    rows = [
        {"topic_id": "a", "name": "A", "sessions": 100},
        {"topic_id": "b", "name": "B", "sessions": 100},
        {"topic_id": "c", "name": "C", "sessions": 100},
        {"topic_id": None, "name": "Other", "sessions": 100},
    ]
    cells = [
        # Exactly 4%: stands out.
        cell("a", "x", 4, 0.04),
        # Under 4% only.
        cell("b", "x", 3, 0.03),
        cell("b", "y", 1, 0.01),
        # "c" has no cell at all. Other is never counted.
        cell(None, "x", 3, 0.03),
    ]
    assert cross.no_standout(rows, cells) == 2


def test_min_share_is_four_percent():
    assert cross.MIN_SHARE == 0.04
    assert cross.HOT_SHARE == 0.12
    assert cross.TOP_MIN_SESSIONS == 10
    assert cross.TOP_PAIRS == 3


# ── live_targets ────────────────────────────────────────────────────────────
def test_an_active_top_level_topic_counts_as_itself():
    assert cross.live_targets(None, "want", rows=[topic_row("a")]) == {"a": "a"}


def test_a_subtopic_counts_into_its_parent():
    rows = [topic_row("parent"), topic_row("child", parent="parent")]
    assert cross.live_targets(None, "want", rows=rows) == {
        "parent": "parent",
        "child": "parent",
    }


def test_hidden_and_candidate_topics_count_into_nothing():
    rows = [
        topic_row("hidden", status="hidden"),
        topic_row("candidate", status="candidate"),
        # A subtopic of a hidden topic is hidden with it.
        topic_row("child", parent="hidden"),
    ]
    assert cross.live_targets(None, "want", rows=rows) == {
        "hidden": None,
        "candidate": None,
        "child": None,
    }


def test_a_merge_chain_of_two_hops_ends_at_its_live_topic():
    rows = [
        topic_row("first", status="merged", merged_into="second"),
        topic_row("second", status="merged", merged_into="live"),
        topic_row("live"),
    ]
    targets = cross.live_targets(None, "short", rows=rows)
    assert targets["first"] == "live"
    assert targets["second"] == "live"


def test_a_merge_into_a_subtopic_ends_at_its_parent():
    rows = [
        topic_row("merged", status="merged", merged_into="child"),
        topic_row("child", parent="parent"),
        topic_row("parent"),
    ]
    assert cross.live_targets(None, "want", rows=rows)["merged"] == "parent"


def test_following_merges_stops_after_five_hops():
    # m1 → m2 → m3 → m4 → m5 → m6 → live: six hops from m1, five from m2.
    names = ["m1", "m2", "m3", "m4", "m5", "m6"]
    rows = [
        topic_row(name, status="merged", merged_into=nxt)
        for name, nxt in zip(names, [*names[1:], "live"], strict=True)
    ]
    rows.append(topic_row("live"))
    targets = cross.live_targets(None, "want", rows=rows)
    assert targets["m2"] == "live"
    assert targets["m1"] is None


def test_a_merge_cycle_or_a_missing_target_counts_into_nothing():
    rows = [
        topic_row("a", status="merged", merged_into="b"),
        topic_row("b", status="merged", merged_into="a"),
        topic_row("gone", status="merged", merged_into="deleted"),
    ]
    assert cross.live_targets(None, "want", rows=rows) == {
        "a": None,
        "b": None,
        "gone": None,
    }


def test_merges_into_a_hidden_topic_count_into_nothing():
    rows = [
        topic_row("merged", status="merged", merged_into="hidden"),
        topic_row("hidden", status="hidden"),
    ]
    assert cross.live_targets(None, "want", rows=rows)["merged"] is None
