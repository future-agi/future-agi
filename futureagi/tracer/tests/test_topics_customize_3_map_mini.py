"""A possible new topic's mini-map: GET /tracer/topics/map/mini/ (E35) and
``tracer.services.topics.map_mini.mini``.

The island is the unsorted map points whose stored vector sits close to the
suggestion's centroid; the target is the topic it would merge into, else the
nearest topic cluster. The layout's points are stubbed; facts are real rows
written through the store, with hash-v1 vectors."""

from __future__ import annotations

import math
import sys
import types
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.topics import TopicReviewItem
from tracer.services.topics import map_mini, map_read
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

pytestmark = pytest.mark.django_db

MINI = "/tracer/topics/map/mini/"
CENTRE = [1.0, 0.0]
NEAR = [0.9, 0.1]  # cosine 0.99 to CENTRE
FAR = [0.0, 1.0]  # cosine 0
LAYOUT = types.SimpleNamespace(
    layout_version="lv-1", bounds={"min": [-9.0, -9.0, -1.0], "max": [9.0, 9.0, 1.0]}
)


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    return settings


@pytest.fixture
def map_on(monkeypatch):
    from tracer.services.topics import map_gate

    monkeypatch.setattr(map_gate, "map_enabled", lambda organization, user=None: True)


class Layout:
    """The stubbed layout: its points and how often they were read."""

    def __init__(self, monkeypatch, pts, layout=LAYOUT):
        self.pts = pts
        self.reads = 0
        monkeypatch.setattr(map_read, "latest_layout", lambda project, lens: layout)
        monkeypatch.setattr(map_read, "points", self.points)

    def points(self, project, lens, *, layout, window=None):
        self.reads += 1
        return list(self.pts)


def _facts(project, specs, unit="sessions"):
    from tracer.services.topics import store

    now = timezone.now() - timedelta(days=1)
    for unit_id, vector in specs:
        store.upsert_fact(
            project,
            unit,
            unit_id,
            started_at=now,
            last_seen_at=now,
            summary="",
            lens_readings={},
            outcome="unclear",
            embeddings={"want": vector},
            embed_model="hash-v1",
            reading_mode="model",
            read_at=now,
        )


def _ring(prefix, n, cx, cy, topic_id=None, spread=0.5):
    return [
        {
            "id": f"{prefix}{i}",
            "x": cx + spread * math.cos(i),
            "y": cy + spread * math.sin(i),
            "topic_id": topic_id,
        }
        for i in range(n)
    ]


def suggestion(project, **fields):
    defaults = {
        "lens": "want",
        "proposed_name": "Promo code question",
        "sessions": 1180,
        "centroid": CENTRE,
        "embed_model": "hash-v1",
        "daily": [],
        "quotes": [],
    }
    defaults.update(fields)
    return TopicReviewItem.objects.create(project=project, **defaults)


def scene(project, monkeypatch, *, island=5):
    """Island points near (0, 0), unrelated Other points, the topic
    "Promo code not working" near (3, 3) and "Refund status" near (-6, -6)."""
    promo = topic(project, "Promo code not working")
    refund = topic(project, "Refund status")
    near = _ring("near-", island, 0, 0)
    far = _ring("far-", 3, 8, -8)
    _facts(project, [(p["id"], NEAR) for p in near] + [(p["id"], FAR) for p in far])
    pts = (
        near
        + far
        + _ring("promo-", 12, 3, 3, topic_id=str(promo.id))
        + _ring("refund-", 15, -6, -6, topic_id=str(refund.id))
    )
    return promo, refund, Layout(monkeypatch, pts)


# ─── The service ─────────────────────────────────────────────────────────────
def test_no_layout_gives_the_empty_shape(observe_project, monkeypatch):
    live(observe_project)
    Layout(monkeypatch, [], layout=None)
    assert map_mini.mini(observe_project, suggestion(observe_project)) == {
        "points": [],
        "island": None,
        "target": None,
        "caption": "",
        "bounds": None,
    }


def test_no_centroid_gives_the_empty_shape(observe_project, monkeypatch):
    live(observe_project)
    Layout(monkeypatch, _ring("near-", 5, 0, 0))
    item = suggestion(observe_project, centroid=[])
    assert map_mini.mini(observe_project, item)["island"] is None


def test_the_island_is_the_close_unsorted_points_and_the_target_its_suggestion(
    observe_project, monkeypatch
):
    live(observe_project)
    promo, refund, _ = scene(observe_project, monkeypatch)
    # The suggestion names the farther topic: it wins over the nearest.
    item = suggestion(observe_project, merge_suggestion=refund)

    result = map_mini.mini(observe_project, item)

    islands = [p for p in result["points"] if p["cls"] == "island"]
    assert len(islands) == 5
    assert all(abs(p["x"]) < 1 and abs(p["y"]) < 1 for p in islands)
    assert result["island"]["radius"] >= 0.3
    assert all(abs(v) < 0.6 for v in result["island"]["centroid"])
    assert result["target"]["topic_id"] == str(refund.id)
    assert result["target"]["name"] == "Refund status"
    targets = [p for p in result["points"] if p["cls"] == "target"]
    assert targets and all(p["x"] < -4 for p in targets)
    assert result["caption"] == "Sits next to Refund status · 1,180 sessions"
    assert result["bounds"] == {"min": [-9.0, -9.0], "max": [9.0, 9.0]}


def test_a_suggestion_with_too_few_dots_is_still_the_one_named(
    observe_project, monkeypatch
):
    """QA read "Sits next to Other" where Merge into suggested another
    topic: the caption names the suggestion even when it can't be ringed,
    and no other topic is ringed in its place."""
    live(observe_project)
    scene(observe_project, monkeypatch)
    billing = topic(observe_project, "Billing")
    item = suggestion(observe_project, merge_suggestion=billing)

    result = map_mini.mini(observe_project, item)

    assert result["caption"] == "Sits next to Billing · 1,180 sessions"
    assert result["target"] is None


def test_without_a_suggestion_the_target_is_the_nearest_cluster(
    observe_project, monkeypatch
):
    live(observe_project)
    promo, _, _ = scene(observe_project, monkeypatch)
    result = map_mini.mini(observe_project, suggestion(observe_project))
    assert result["target"]["topic_id"] == str(promo.id)
    assert result["caption"] == "Sits next to Promo code not working · 1,180 sessions"


def test_too_few_close_points_draw_nothing(observe_project, monkeypatch):
    live(observe_project)
    scene(observe_project, monkeypatch, island=2)
    assert map_mini.mini(observe_project, suggestion(observe_project))["island"] is None


def test_vectors_of_another_embedding_model_are_never_compared(
    observe_project, monkeypatch
):
    live(observe_project)
    scene(observe_project, monkeypatch)
    item = suggestion(observe_project, embed_model="serving:other")
    assert map_mini.mini(observe_project, item)["island"] is None


def test_points_are_capped_keeping_up_to_200_island_points(
    observe_project, monkeypatch
):
    live(observe_project)
    promo = topic(observe_project, "Promo code not working")
    refund = topic(observe_project, "Refund status")
    near = _ring("near-", 210, 0, 0, spread=1.0)
    _facts(observe_project, [(p["id"], NEAR) for p in near])
    Layout(
        monkeypatch,
        near
        + _ring("promo-", 600, 4, 4, topic_id=str(promo.id), spread=1.5)
        + _ring("refund-", 600, -4, -4, topic_id=str(refund.id), spread=1.5),
    )

    result = map_mini.mini(observe_project, suggestion(observe_project))

    classes = [p["cls"] for p in result["points"]]
    assert classes.count("island") == 200
    assert len(classes) - classes.count("island") <= 600 + 2


def test_a_simulator_project_counts_calls(observe_project, monkeypatch):
    observe_project.source = "simulator"
    observe_project.save()
    live(observe_project, unit="traces")
    promo = topic(observe_project, "Promo code not working")
    near = _ring("near-", 5, 0, 0)
    _facts(observe_project, [(p["id"], NEAR) for p in near], unit="traces")
    Layout(monkeypatch, near + _ring("promo-", 12, 3, 3, topic_id=str(promo.id)))

    result = map_mini.mini(observe_project, suggestion(observe_project))

    assert result["caption"] == "Sits next to Promo code not working · 1,180 calls"


def test_the_result_is_cached_per_item_and_layout(observe_project, monkeypatch):
    live(observe_project)
    _, _, layout = scene(observe_project, monkeypatch)
    item = suggestion(observe_project)
    first = map_mini.mini(observe_project, item)
    second = map_mini.mini(observe_project, item)
    assert first == second
    assert layout.reads == 1


# ─── The route ───────────────────────────────────────────────────────────────
def fetch(client, project, item_id):
    return client.get(MINI, {"project_id": str(project.id), "review_id": str(item_id)})


def test_the_route_answers_the_mini_map(
    auth_client, observe_project, monkeypatch, map_on
):
    live(observe_project)
    scene(observe_project, monkeypatch)
    item = suggestion(observe_project)
    response = fetch(auth_client, observe_project, item.id)
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["caption"].startswith("Sits next to ")
    assert {p["cls"] for p in result["points"]} >= {"island", "target"}


def test_not_found_while_the_map_is_off(auth_client, observe_project, monkeypatch):
    from tracer.services.topics import map_gate

    live(observe_project)
    item = suggestion(observe_project)
    monkeypatch.setattr(map_gate, "map_enabled", lambda organization, user=None: False)
    assert fetch(auth_client, observe_project, item.id).status_code == 404
    monkeypatch.setitem(sys.modules, "tracer.services.topics.map_gate", None)
    assert fetch(auth_client, observe_project, item.id).status_code == 404


def test_topics_off_while_not_live(auth_client, observe_project, map_on):
    item = suggestion(observe_project)
    response = fetch(auth_client, observe_project, item.id)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topics_off"


def test_an_unknown_or_foreign_item_is_not_found(
    auth_client, observe_project, organization, user, map_on
):
    from tracer.tests._topics import elsewhere

    live(observe_project)
    other = suggestion(elsewhere(organization, user))
    assert fetch(auth_client, observe_project, other.id).status_code == 404
    assert (
        fetch(
            auth_client, observe_project, "00000000-0000-4000-8000-000000000000"
        ).status_code
        == 404
    )


def test_not_found_while_topics_is_off(auth_client, observe_project, topics_on, map_on):
    live(observe_project)
    item = suggestion(observe_project)
    topics_on.TOPICS_TAB = False
    assert fetch(auth_client, observe_project, item.id).status_code == 404
