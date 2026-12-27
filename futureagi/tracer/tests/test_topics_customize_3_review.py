"""Review new topics as the buildout extends it: GET /tracer/topics/review/
(E23) and POST /tracer/topics/review/<id>/ (E24).

Items now carry their description, whether they have a mini-map and the last
day their two weeks of counts cover, and point at an open topic of their lens
to merge into. Accepting copies the suggestion's description and quotes onto
the topic and starts sorting the last 30 days into it; reopening undoes an
ignore or a merge made in the last day, sending back only the units the
nightly refit moved."""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.topics import (
    Topic,
    TopicEdit,
    TopicOrigin,
    TopicReviewItem,
    TopicReviewState,
    TopicStatus,
)
from tracer.tests._topics import live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

pytestmark = pytest.mark.django_db

REVIEW = "/tracer/topics/review/"
FIRST_SEEN = datetime(2026, 11, 27, tzinfo=UTC)
CENTROID = [0.6, 0.8]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    return settings


@pytest.fixture
def no_resort(monkeypatch):
    """No starters module: accepting cannot start a resort."""
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", None)


@pytest.fixture
def starters(monkeypatch):
    calls = []
    module = types.ModuleType("tfc.temporal.topics.starters")

    def start_resort(project_id, organization_id, lens, topic_ids, edit_id):
        calls.append((project_id, organization_id, lens, topic_ids, edit_id))
        return f"topics-resort-{project_id}-{lens}"

    module.start_resort = start_resort
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", module)
    return calls


def map_switch(monkeypatch, *, on: bool, layout=True):
    from tracer.services.topics import map_gate, map_read

    monkeypatch.setattr(map_gate, "map_enabled", lambda organization, user=None: on)
    monkeypatch.setattr(
        map_read,
        "latest_layout",
        lambda project, lens: (
            types.SimpleNamespace(layout_version="v1") if layout else None
        ),
    )


def proposed(project, name="Price match request", lens="want", sessions=40, **fields):
    defaults = {
        "first_seen": FIRST_SEEN,
        "daily": [3, 5, 8],
        "quotes": [
            {"quote": "Do you match the price on the other site?", "session_id": "s1"},
            {"quote": "Can I get the lower price?", "session_id": "s2"},
        ],
        "centroid_ref": "c-7",
    }
    defaults.update(fields)
    return TopicReviewItem.objects.create(
        project=project, lens=lens, proposed_name=name, sessions=sessions, **defaults
    )


def listed(client, project, **query):
    return client.get(REVIEW, {"project_id": str(project.id), **query})


def decide(client, item, action, **body):
    return client.post(f"{REVIEW}{item.id}/", {"action": action, **body}, format="json")


def items_of(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]["items"]


# ─── E23 ─────────────────────────────────────────────────────────────────────
def test_items_carry_description_and_no_mini_map_while_the_map_is_off(
    auth_client, observe_project, monkeypatch
):
    map_switch(monkeypatch, on=False)
    proposed(
        observe_project, description="Asks to match a lower price.", centroid=CENTROID
    )

    item = items_of(listed(auth_client, observe_project))[0]

    assert item["description"] == "Asks to match a lower price."
    assert item["mini_map"] is False
    assert item["daily_end"] is None


@pytest.mark.parametrize(
    ("on", "layout", "centroid", "expected"),
    [
        (True, True, CENTROID, True),
        (False, True, CENTROID, False),
        (True, False, CENTROID, False),
        (True, True, [], False),
    ],
    ids=["all-there", "map-off", "no-layout", "no-centroid"],
)
def test_mini_map_needs_the_flag_a_layout_and_a_centroid(
    auth_client, observe_project, monkeypatch, on, layout, centroid, expected
):
    map_switch(monkeypatch, on=on, layout=layout)
    proposed(observe_project, centroid=centroid)
    assert items_of(listed(auth_client, observe_project))[0]["mini_map"] is expected


def test_mini_map_is_false_without_the_map_modules(
    auth_client, observe_project, monkeypatch
):
    monkeypatch.setitem(sys.modules, "tracer.services.topics.map_gate", None)
    proposed(observe_project, centroid=CENTROID)
    assert items_of(listed(auth_client, observe_project))[0]["mini_map"] is False


def test_daily_end_is_the_day_before_the_write_for_two_weeks_only(
    auth_client, observe_project
):
    two_weeks = proposed(
        observe_project, "Two weeks", sessions=90, daily=list(range(14))
    )
    proposed(observe_project, "Short", sessions=10, daily=[1, 2, 3])

    items = items_of(listed(auth_client, observe_project))

    by_name = {item["name"]: item for item in items}
    expected = (two_weeks.updated_at.date() - timedelta(days=1)).isoformat()
    assert by_name["Two weeks"]["daily_end"] == expected
    assert by_name["Two weeks"]["daily"] == list(range(14))
    # Stored counts are kept as they are, never padded.
    assert by_name["Short"]["daily"] == [1, 2, 3]
    assert by_name["Short"]["daily_end"] is None


def test_merge_suggestion_only_names_an_open_topic_of_the_same_lens(
    auth_client, observe_project
):
    open_target = topic(observe_project, "Discounts")
    hidden = topic(observe_project, "Old", status=TopicStatus.HIDDEN)
    other_lens = topic(observe_project, "Annoyed", lens="feel")
    proposed(observe_project, "A", sessions=50, merge_suggestion=open_target)
    proposed(observe_project, "B", sessions=40, merge_suggestion=hidden)
    proposed(observe_project, "C", sessions=30, merge_suggestion=other_lens)

    items = items_of(listed(auth_client, observe_project, lens="want"))

    assert [item["merge_suggestion"] for item in items] == [
        {"topic_id": str(open_target.id), "name": "Discounts"},
        None,
        None,
    ]


def test_the_map_only_lens_is_never_listed(auth_client, observe_project):
    proposed(observe_project, "Looked up the order", lens="did")
    proposed(observe_project, "Gift cards")
    names = [item["name"] for item in items_of(listed(auth_client, observe_project))]
    assert names == ["Gift cards"]
    assert items_of(listed(auth_client, observe_project, lens="did")) == []


# ─── E24 accept ──────────────────────────────────────────────────────────────
def test_accept_seeds_the_topic_and_starts_sorting(
    auth_client, observe_project, starters
):
    item = proposed(observe_project, description="Asks to match a lower price.")

    response = decide(auth_client, item, "accept")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["resort"] == "queued"
    accepted = Topic.objects.get(id=result["topic_id"])
    assert accepted.status == TopicStatus.ACTIVE
    assert accepted.origin == TopicOrigin.REVIEW
    assert accepted.description == "Asks to match a lower price."
    assert accepted.examples == [
        "Do you match the price on the other site?",
        "Can I get the lower price?",
    ]
    assert accepted.sort_progress["done"] == 0
    assert accepted.sort_progress["total"] is None
    assert accepted.sort_progress["started_at"]
    assert accepted.sort_progress["finished_at"] is None
    edit = TopicEdit.objects.get(project=observe_project, op="accept")
    assert starters == [
        (
            str(observe_project.id),
            str(observe_project.organization_id),
            "want",
            [result["topic_id"]],
            str(edit.id),
        )
    ]


def test_accept_without_a_starter_does_not_sort(
    auth_client, observe_project, no_resort
):
    item = proposed(observe_project)
    response = decide(auth_client, item, "accept")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["resort"] == "none"
    assert Topic.objects.get(id=result["topic_id"]).sort_progress == {}


def test_a_starter_that_fails_leaves_the_topic_added(
    auth_client, observe_project, monkeypatch
):
    module = types.ModuleType("tfc.temporal.topics.starters")

    def start_resort(*args):
        raise RuntimeError("temporal down")

    module.start_resort = start_resort
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", module)
    item = proposed(observe_project)

    response = decide(auth_client, item, "accept")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["resort"] == "none"
    item.refresh_from_db()
    assert item.state == TopicReviewState.ACCEPTED


# ─── E24 merge and ignore ────────────────────────────────────────────────────
def test_merge_needs_a_target_of_the_lens_and_moves_its_sessions_now(
    auth_client, observe_project, starters
):
    """A merge starts a re-sort that asks for no topic: it moves the merged
    suggestion's sessions into the target in minutes, as the message says,
    and the target is not marked sorting."""
    item = proposed(observe_project)
    target = topic(observe_project, "Discounts")
    other_lens = topic(observe_project, "Annoyed", lens="feel")

    refused = decide(auth_client, item, "merge", into=str(other_lens.id))
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content

    merged = decide(auth_client, item, "merge", into=str(target.id))
    assert merged.status_code == status.HTTP_200_OK, merged.content
    assert merged.json()["result"] == {
        "topic_id": str(target.id),
        "taxonomy_version": 1,
        "resort": "queued",
    }
    edit = TopicEdit.objects.get(project=observe_project, op="accept")
    # Topic list history names the suggestion and the topic it went into.
    assert edit.payload["name"] == item.proposed_name
    assert edit.payload["into_name"] == "Discounts"
    assert starters == [
        (
            str(observe_project.id),
            str(observe_project.organization_id),
            "want",
            [],
            str(edit.id),
        )
    ]
    target.refresh_from_db()
    assert target.sort_progress in ({}, None)


def test_ignore_answers_resort_none(auth_client, observe_project):
    item = proposed(observe_project)
    response = decide(auth_client, item, "ignore")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "topic_id": None,
        "taxonomy_version": 0,
        "resort": "none",
    }


@pytest.mark.parametrize("first", ["accept", "merge", "ignore"])
def test_a_decided_item_is_not_decided_again(
    auth_client, observe_project, no_resort, first
):
    item = proposed(observe_project)
    target = topic(observe_project, "Discounts")
    body = {"into": str(target.id)} if first == "merge" else {}
    assert decide(auth_client, item, first, **body).status_code == 200
    for action in ("accept", "merge", "ignore"):
        extra = {"into": str(target.id)} if action == "merge" else {}
        again = decide(auth_client, item, action, **extra)
        assert again.status_code == status.HTTP_409_CONFLICT, again.content
        assert again.json()["code"] == "already_decided"


# ─── E24 reopen ──────────────────────────────────────────────────────────────
def test_reopening_an_ignore_lists_it_again(auth_client, observe_project):
    item = proposed(observe_project)
    assert decide(auth_client, item, "ignore").status_code == 200

    response = decide(auth_client, item, "reopen")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "topic_id": None,
        "taxonomy_version": 0,
        "resort": "none",
    }
    item.refresh_from_db()
    assert item.state == TopicReviewState.OPEN
    assert item.decided_by is None
    assert item.decided_at is None
    undo = TopicEdit.objects.get(project=observe_project, op="undo")
    assert undo.payload == {"review_id": str(item.id), "undo_of": "ignore"}
    assert [i["id"] for i in items_of(listed(auth_client, observe_project))] == [
        str(item.id)
    ]


def _fact(project, unit_id, started_at):
    from tracer.services.topics import store

    return store.upsert_fact(
        project,
        "sessions",
        unit_id,
        started_at=started_at,
        last_seen_at=started_at,
        summary="Asked for a price match.",
        lens_readings={"want": {"answer": "price match", "label": "Price match"}},
        outcome="resolved",
        embeddings={"want": CENTROID},
        embed_model="hash-v1",
        reading_mode="model",
        read_at=started_at,
    )


def test_reopening_a_merge_sends_back_only_what_the_refit_moved(
    auth_client, observe_project
):
    from tracer.services.topics import store

    live(observe_project)
    item = proposed(observe_project, centroid=CENTROID, embed_model="hash-v1")
    target = topic(observe_project, "Discounts")
    merged = decide(auth_client, item, "merge", into=str(target.id))
    assert merged.status_code == 200, merged.content
    merge_version = merged.json()["result"]["taxonomy_version"]

    now = timezone.now()
    absorbed = _fact(observe_project, "s-absorbed", now - timedelta(days=1))
    person = _fact(observe_project, "s-person", now - timedelta(days=1))
    older = _fact(observe_project, "s-older", now - timedelta(days=2))
    store.assign(
        observe_project,
        "want",
        absorbed,
        str(target.id),
        distance=0.1,
        assigned_by="refit",
        taxonomy_version=merge_version,
    )
    store.assign(
        observe_project,
        "want",
        person,
        str(target.id),
        assigned_by="human",
        taxonomy_version=merge_version,
    )
    # Moved by another refit, not by this merge.
    store.assign(
        observe_project,
        "want",
        older,
        str(target.id),
        distance=0.2,
        assigned_by="refit",
        taxonomy_version=merge_version + 5,
    )

    response = decide(auth_client, item, "reopen")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["topic_id"] is None
    assert result["taxonomy_version"] == merge_version + 1
    assert result["resort"] == "none"
    rows = {
        row.unit_id: row
        for row in store.assignments(observe_project, "want", include_other=True)
    }
    assert rows["s-absorbed"].topic_id is None
    assert str(rows["s-person"].topic_id) == str(target.id)
    assert str(rows["s-older"].topic_id) == str(target.id)
    undo = TopicEdit.objects.get(project=observe_project, op="undo")
    assert undo.payload["undo_of"] == "merge"
    assert undo.payload["topic_id"] == str(target.id)
    item.refresh_from_db()
    assert item.state == TopicReviewState.OPEN


def test_reopening_a_merge_during_the_nightly_run_sends_its_sessions_back(
    auth_client, observe_project
):
    """They wait to go to the topic at the end of the run: they would have
    gone there after the merge was undone."""
    from tracer.services.topics import night, store

    live(observe_project)
    item = proposed(observe_project, centroid=CENTROID, embed_model="hash-v1")
    target = topic(observe_project, "Discounts")
    merged = decide(auth_client, item, "merge", into=str(target.id))
    version = merged.json()["result"]["taxonomy_version"]
    absorbed = _fact(observe_project, "s-absorbed", timezone.now() - timedelta(days=1))
    night.begin(observe_project)
    place, waits_at = night.place(observe_project, "want", target.id)
    assert place is None and waits_at != str(target.id)
    placed = {
        "sub_topic_id": waits_at,
        "assigned_by": "refit",
        "taxonomy_version": version,
    }
    store.assign(observe_project, "want", absorbed, place, **placed)

    response = decide(auth_client, item, "reopen")

    assert response.status_code == status.HTTP_200_OK, response.content
    night.settle(observe_project)
    night.end(observe_project)
    row = store.assignments(observe_project, "want", include_other=True).get()
    assert (row.topic_id, row.sub_topic_id) == (None, None)


def test_reopening_after_a_day_is_refused(auth_client, observe_project):
    item = proposed(observe_project)
    assert decide(auth_client, item, "ignore").status_code == 200
    TopicReviewItem.objects.filter(id=item.id).update(
        decided_at=timezone.now() - timedelta(hours=25)
    )
    response = decide(auth_client, item, "reopen")
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "undo_expired"
    item.refresh_from_db()
    assert item.state == TopicReviewState.IGNORED


def test_an_added_topic_is_not_reopened_here(auth_client, observe_project, no_resort):
    item = proposed(observe_project)
    assert decide(auth_client, item, "accept").status_code == 200
    response = decide(auth_client, item, "reopen")
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "cannot_reopen"
    # It points to the way back that exists (history has no undo for it).
    assert "Hide it in Edit topics" in response.content.decode()


def test_an_open_item_is_not_reopened(auth_client, observe_project):
    item = proposed(observe_project)
    response = decide(auth_client, item, "reopen")
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "not_decided"


# ─── Gates ───────────────────────────────────────────────────────────────────
def test_a_viewer_cannot_decide_or_reopen(organization, workspace, observe_project):
    item = proposed(observe_project)
    client = viewer(organization, workspace)
    for action in ("accept", "reopen"):
        refused = decide(client, item, action)
        assert refused.status_code == status.HTTP_403_FORBIDDEN
    item.refresh_from_db()
    assert item.state == TopicReviewState.OPEN


def test_both_routes_are_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on
):
    topics_on.TOPICS_TAB = False
    item = proposed(observe_project)
    assert listed(auth_client, observe_project).status_code == 404
    assert decide(auth_client, item, "reopen").status_code == 404


def test_the_original_serializer_names_stay_importable():
    from tracer.serializers import topics as frozen
    from tracer.serializers import topics_review_extra as extra

    for name in (
        "TopicReviewItemSerializer",
        "TopicReviewListResponseSerializer",
        "TopicReviewDecisionRequestSerializer",
        "TopicReviewDecisionResponseSerializer",
    ):
        assert hasattr(frozen, name)
    assert issubclass(
        extra.TopicReviewItemV2Serializer, frozen.TopicReviewItemSerializer
    )
    assert issubclass(
        extra.TopicReviewDecisionV2Serializer, frozen.TopicReviewDecisionSerializer
    )
    request = extra.TopicReviewDecisionV2RequestSerializer(data={"action": "merge"})
    assert not request.is_valid()
    assert "into" in request.errors
    assert extra.TopicReviewDecisionV2RequestSerializer(
        data={"action": "reopen"}
    ).is_valid()
