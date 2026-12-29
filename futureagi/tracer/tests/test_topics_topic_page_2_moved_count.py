"""How often a falls-short topic happens (What moved, count mode).

The design's how-often view (explore.js t3Freq) names the four biggest
sub-topic steps whatever their size and folds the rest into
"Everything else (N)"; the measure views keep their threshold and Others.
"""

from __future__ import annotations

from tracer.services.topics.explore import moved


def row(key, n, name):
    return {
        "key": key,
        "topic_id": key,
        "name": name,
        "n": n,
        "v": None,
        "hidden": False,
        "sorting": False,
        "expected_handoff": False,
        "np": False,
        "is_other": False,
    }


def counted(now, prev):
    res = moved.count_steps(now, prev)
    return moved.assemble(
        res,
        mode="count",
        pct=False,
        decimals=0,
        start_label="Last week",
        end_label="This week",
        with_end=True,
    )


def test_three_sub_topics_are_all_named_however_small_a_step():
    now = [
        row("s1", 4970, "Refund still pending"),
        row("s2", 2879, "Order change not saved"),
        row("s3", 949, "Subscription still active"),
    ]
    prev = [
        row("s1", 1348, "Refund still pending"),
        row("s2", 2894, "Order change not saved"),
        row("s3", 358, "Subscription still active"),
    ]

    items, named, numbers = counted(now, prev)

    assert [(i["name"], i["value"]) for i in named] == [
        ("Refund still pending", 3622),
        ("Subscription still active", 591),
        ("Order change not saved", -15),
    ]
    assert not any(i["kind"] == "others" for i in items)
    assert (numbers["start"], numbers["end"]) == (4600, 8798)


def test_past_four_sub_topics_the_rest_is_everything_else():
    sizes = [(500, 100), (300, 100), (250, 100), (200, 100), (110, 100), (95, 100)]
    now = [row(f"s{i}", n, f"Part {i}") for i, (n, _) in enumerate(sizes)]
    prev = [row(f"s{i}", n, f"Part {i}") for i, (_, n) in enumerate(sizes)]

    items, named, _numbers = counted(now, prev)

    assert [i["name"] for i in named] == ["Part 0", "Part 1", "Part 2", "Part 3"]
    others = next(i for i in items if i["kind"] == "others")
    assert others["name"] == "Everything else (2)"
    assert others["value"] == 10 - 5
    steps = [i["value"] for i in items if i["kind"] in ("topic", "others")]
    shown = steps[: len(named)] + [others["value"]]
    assert sum(shown) == 1455 - 600


def test_the_measure_views_keep_their_threshold_and_others():
    steps = [
        {"d": -0.05, "topic_id": "a", "hidden": False},
        {"d": -0.001, "topic_id": "b", "hidden": False},
    ]

    named, listed, _unlisted = moved.fold(steps, -0.051, pct=True)

    assert [s["topic_id"] for s in named] == ["a"]
    assert [s["topic_id"] for s in listed] == ["b"]
