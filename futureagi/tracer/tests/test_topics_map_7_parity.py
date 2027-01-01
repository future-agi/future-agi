"""The conversation map's Other and its hollow dots, as the design draws them.

The catch-all topic (a top-level topic named "Other") is not a kind of
request, so its units draw with the units that fit no topic: one Other cloud,
which suggestions are carved out of. A dot is hollow only when it was placed
by its neighbours after the nightly layout ran, so the layout's own
placements are never drawn as recent.
"""

from __future__ import annotations

import sys
from datetime import timedelta

import pytest
from django.core.cache import cache

from tracer.tests.test_topics_map_1_read import (
    NOW,
    assign,
    fact,
    group,
    layout,
    model_for,
    place,
)


@pytest.fixture
def live_project(db, observe_project):
    from tracer.tests._topics import live

    cache.clear()
    live(observe_project, embed_model="hash-v1")
    return observe_project


@pytest.fixture
def no_map_lobes(monkeypatch):
    # The optional parts module is absent: every hook falls back.
    monkeypatch.setitem(sys.modules, "tracer.services.topics.map_lobes", None)


@pytest.mark.django_db
def test_the_catch_all_topic_draws_as_other(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    catch_all = topic(live_project, "Other")
    layout(live_project, "want")
    group(live_project, "want", refunds, 10, prefix="r")
    group(live_project, "want", catch_all, 6, prefix="c", centre=(6.0, 6.0))
    group(live_project, "want", None, 3, prefix="n", centre=(-6.0, 6.0))

    result = model_for(live_project)

    clusters = {c["id"]: c for c in result["clusters"]}
    assert str(catch_all.id) not in clusters
    other = clusters["other"]
    assert other["kind"] == "other"
    assert other["size"] == 9
    assert other["dots"] == 9
    assert other["color_index"] == 8
    drawn = [p for p in result["points"] if p["id"].startswith(("c-", "n-"))]
    assert len(drawn) == 9
    assert {p["cluster_id"] for p in drawn} == {"other"}
    assert {p["topic_id"] for p in drawn} == {None}
    assert clusters[str(refunds.id)]["size"] == 10
    assert result["meta"]["total"] == 19
    # The map names outcomes in the project's words, as the overview does.
    assert result["meta"]["outcome_labels"]["unresolved"] == "Unresolved"


@pytest.mark.django_db
def test_suggestions_are_carved_out_of_the_catch_all_topic(live_project, no_map_lobes):
    from tracer.models.topics import TopicReviewItem
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    catch_all = topic(live_project, "other")
    layout(live_project, "want")
    group(live_project, "want", refunds, 10, prefix="r")
    item = TopicReviewItem.objects.create(
        project=live_project,
        lens="want",
        proposed_name="Price match request",
        sessions=4,
        first_seen=NOW - timedelta(days=2),
        daily=[1, 1, 2],
        quotes=[],
        centroid=[0.0, 1.0, 0.0],
        embed_model="hash-v1",
        merge_suggestion=refunds,
    )
    group(
        live_project,
        "want",
        catch_all,
        4,
        prefix="near",
        centre=(-5.0, 0.0),
        embeddings={"want": [0.0, 1.0, 0.0]},
    )
    group(
        live_project,
        "want",
        catch_all,
        6,
        prefix="far",
        centre=(5.0, -5.0),
        embeddings={"want": [0.0, 0.0, 1.0]},
    )

    result = model_for(live_project)

    clusters = {c["id"]: c for c in result["clusters"]}
    island = clusters[f"sug:{item.id}"]
    assert island["kind"] == "emerging"
    assert island["size"] == 4
    assert island["since"] == "Dec 7"
    assert island["emerging"]["merge_into"] == {
        "topic_id": str(refunds.id),
        "name": "Refund status",
    }
    assert clusters["other"]["size"] == 6
    carved = {p["id"] for p in result["points"] if p["cluster_id"] == f"sug:{item.id}"}
    assert carved == {f"near-{i:03d}" for i in range(4)}

    # Ignored: the next read, cache and all, draws its dots as Other.
    item.state = "ignored"
    item.save()
    again = {c["id"]: c for c in model_for(live_project)["clusters"]}
    assert f"sug:{item.id}" not in again
    assert again["other"]["size"] == 10


@pytest.mark.django_db
def test_an_island_merges_into_the_topic_that_review_names(live_project, no_map_lobes):
    """An open one of its grouping, or none: nobody can choose another."""
    from tracer.models.topics import TopicReviewItem
    from tracer.tests._topics import topic
    from tracer.views.topics.review import _merge_suggestion

    refunds = topic(live_project, "Refund status")
    layout(live_project, "want")
    group(live_project, "want", refunds, 10, prefix="r")
    group(
        live_project,
        "want",
        None,
        4,
        prefix="near",
        centre=(-5.0, 0.0),
        embeddings={"want": [0.0, 1.0, 0.0]},
    )
    item = TopicReviewItem.objects.create(
        project=live_project,
        lens="want",
        proposed_name="Price match request",
        sessions=4,
        centroid=[0.0, 1.0, 0.0],
        embed_model="hash-v1",
    )
    found = {
        "open": refunds,
        "merged since": topic(
            live_project, "Where is it", status="merged", merged_into=refunds
        ),
        "hidden since": topic(live_project, "Returns", status="hidden"),
        "removed since": topic(live_project, "Exchanges", deleted=True),
        "of another grouping": topic(live_project, "Annoyed", "feel"),
        "none": None,
    }

    on_map, in_review = {}, {}
    for what, target in found.items():
        item.merge_suggestion = target
        item.save()
        cache.clear()
        clusters = {c["id"]: c for c in model_for(live_project)["clusters"]}
        on_map[what] = clusters[f"sug:{item.id}"]["emerging"]["merge_into"]
        listed = _merge_suggestion(TopicReviewItem.objects.get(id=item.id))
        in_review[what] = listed and {**listed, "topic_id": str(listed["topic_id"])}

    named = {"topic_id": str(refunds.id), "name": "Refund status"}
    assert on_map == {
        "open": named,
        "merged since": named,
        "hidden since": None,
        "removed since": None,
        "of another grouping": None,
        "none": None,
    }
    assert on_map == in_review


@pytest.mark.django_db
def test_the_mini_map_reads_the_catch_all_topic_as_unsorted(live_project):
    from tracer.services.topics import map_read
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    catch_all = topic(live_project, "Other")
    made = layout(live_project, "want")
    group(live_project, "want", refunds, 2, prefix="r")
    group(live_project, "want", catch_all, 2, prefix="c", centre=(6.0, 6.0))

    rows = map_read.points(live_project, "want", layout=made)

    topics = {row["id"]: row["topic_id"] for row in rows}
    assert topics["r-000"] == str(refunds.id)
    assert topics["c-000"] is None and topics["c-001"] is None


@pytest.mark.django_db
def test_only_units_read_after_the_layout_are_hollow(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    layout(live_project, "want")  # computed three hours before NOW
    rows = {
        # Placed by the nightly run itself: read before it ran.
        "nightly": (NOW - timedelta(days=1), True),
        # Placed by its neighbours since: read after the run.
        "recent": (NOW - timedelta(hours=1), True),
        # Laid out by the run.
        "laid-out": (NOW - timedelta(hours=1), False),
    }
    for unit_id, (started, placed) in rows.items():
        f = fact(live_project, unit_id, started)
        assign(live_project, "want", f, refunds)
        place(live_project, "want", f, 0.0, 0.0, placed=placed)

    result = model_for(live_project)

    hollow = {p["id"]: p["placed"] for p in result["points"]}
    assert hollow == {"nightly": False, "recent": True, "laid-out": False}
