"""Possible new topics: GET /tracer/topics/review/ and POST
/tracer/topics/review/<id>/.

Accepting makes an active topic, merging needs the topic to merge into, and
an ignored item is not listed again. An item is decided once. Each decision
is recorded as a topic edit. Both routes need the topics entitlement and
answer 404 while Topics is off; Viewers read the queue but can't decide.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from rest_framework import status

from tracer.models.topics import (
    Topic,
    TopicEdit,
    TopicOrigin,
    TopicReviewItem,
    TopicReviewState,
    TopicStatus,
)
from tracer.tests._topics import elsewhere, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise

pytestmark = pytest.mark.django_db

REVIEW = "/tracer/topics/review/"
FIRST_SEEN = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    return settings


def proposed(project, name="Gift cards", lens="want", sessions=40, **fields):
    return TopicReviewItem.objects.create(
        project=project,
        lens=lens,
        proposed_name=name,
        sessions=sessions,
        first_seen=FIRST_SEEN,
        daily=[3, 5, 8],
        quotes=[{"quote": "Can I pay with a gift card?", "session_id": "s1"}],
        centroid_ref="c-7",
        **fields,
    )


def listed(client, project, **query):
    return client.get(REVIEW, {"project_id": str(project.id), **query})


def decide(client, item, action, **body):
    return client.post(f"{REVIEW}{item.id}/", {"action": action, **body}, format="json")


def test_the_queue_lists_open_items_largest_first(auth_client, observe_project):
    small = proposed(observe_project, "Gift cards", sessions=12)
    large = proposed(observe_project, "Loyalty points", sessions=90)
    proposed(observe_project, "Old", state=TopicReviewState.IGNORED)
    proposed(observe_project, "Annoyed", lens="feel")

    response = listed(auth_client, observe_project, lens="want")

    assert response.status_code == status.HTTP_200_OK, response.content
    items = response.json()["result"]["items"]
    assert [item["id"] for item in items] == [str(large.id), str(small.id)]
    assert items[0] == {
        "id": str(large.id),
        "lens": "want",
        "name": "Loyalty points",
        "description": "",
        "mini_map": False,
        "daily_end": None,
        "sessions": 90,
        "first_seen": "2026-12-01T00:00:00Z",
        "daily": [3, 5, 8],
        "quotes": [{"quote": "Can I pay with a gift card?", "session_id": "s1"}],
        "merge_suggestion": None,
    }
    # Without a lens, every lens's open items.
    every = listed(auth_client, observe_project).json()["result"]["items"]
    assert len(every) == 3


def test_accepting_makes_an_active_topic(auth_client, observe_project, user):
    item = proposed(observe_project)

    response = decide(auth_client, item, "accept")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    accepted = Topic.objects.get(id=result["topic_id"])
    assert accepted.project == observe_project
    assert accepted.lens == "want"
    assert accepted.name == "Gift cards"
    assert accepted.status == TopicStatus.ACTIVE
    assert accepted.origin == TopicOrigin.REVIEW
    assert accepted.origin_ref == {"review_id": str(item.id)}
    assert accepted.first_seen_at == FIRST_SEEN
    assert accepted.created_version == result["taxonomy_version"] == 1
    item.refresh_from_db()
    assert item.state == TopicReviewState.ACCEPTED
    assert item.decided_by == user
    assert item.decided_at is not None
    recorded = TopicEdit.objects.get(project=observe_project)
    assert recorded.op == "accept"
    assert recorded.taxonomy_version == 1
    assert recorded.payload["topic_id"] == result["topic_id"]


def test_an_accepted_item_can_be_named(auth_client, observe_project):
    item = proposed(observe_project)
    response = decide(auth_client, item, "accept", name=" Paying with gift cards ")
    assert response.status_code == status.HTTP_200_OK, response.content
    accepted = Topic.objects.get(id=response.json()["result"]["topic_id"])
    assert accepted.name == "Paying with gift cards"
    assert accepted.human_locked is True


def test_merging_needs_a_topic_of_the_same_lens(
    auth_client, observe_project, organization, user
):
    item = proposed(observe_project)
    payments = topic(observe_project, "Payments")
    other_lens = topic(observe_project, "Annoyed", lens="feel")
    other_project = topic(elsewhere(organization, user), "Payments")

    missing = decide(auth_client, item, "merge")
    assert missing.status_code == status.HTTP_400_BAD_REQUEST
    for target in (other_lens, other_project):
        refused = decide(auth_client, item, "merge", into=str(target.id))
        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    item.refresh_from_db()
    assert item.state == TopicReviewState.OPEN
    assert not TopicEdit.objects.exists()

    merged = decide(auth_client, item, "merge", into=str(payments.id))
    assert merged.status_code == status.HTTP_200_OK, merged.content
    assert merged.json()["result"] == {
        "topic_id": str(payments.id),
        "resort": "none",
        "taxonomy_version": 1,
    }
    item.refresh_from_db()
    assert item.state == TopicReviewState.MERGED
    assert Topic.objects.filter(project=observe_project).count() == 2
    recorded = TopicEdit.objects.get(project=observe_project)
    assert recorded.op == "accept"
    assert recorded.payload["action"] == "merge"


def test_an_ignored_item_is_not_listed_again(auth_client, observe_project):
    item = proposed(observe_project)

    response = decide(auth_client, item, "ignore")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "topic_id": None,
        "taxonomy_version": 0,
        "resort": "none",
    }
    item.refresh_from_db()
    assert item.state == TopicReviewState.IGNORED
    # Recorded, so a refit doesn't propose it again.
    recorded = TopicEdit.objects.get(project=observe_project)
    assert recorded.op == "ignore"
    assert recorded.payload == {"review_id": str(item.id), "centroid_ref": "c-7"}
    assert listed(auth_client, observe_project).json()["result"]["items"] == []
    assert not Topic.objects.exists()


@pytest.mark.parametrize("first", ["accept", "ignore"])
def test_an_item_is_decided_once(auth_client, observe_project, first):
    item = proposed(observe_project)
    assert decide(auth_client, item, first).status_code == status.HTTP_200_OK
    for action in ("accept", "ignore"):
        again = decide(auth_client, item, action)
        assert again.status_code == status.HTTP_409_CONFLICT, again.content
        assert again.json()["code"] == "already_decided"
    assert TopicEdit.objects.filter(project=observe_project).count() == 1
    expected = 1 if first == "accept" else 0
    assert Topic.objects.filter(project=observe_project).count() == expected


def test_both_routes_need_the_topics_feature(auth_client, observe_project):
    enterprise("turing_models")
    item = proposed(observe_project)
    for response in (
        listed(auth_client, observe_project),
        decide(auth_client, item, "accept"),
    ):
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert response.json()["error"]["detail"]["feature"] == "insights"
    item.refresh_from_db()
    assert item.state == TopicReviewState.OPEN


def test_both_routes_are_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on
):
    topics_on.TOPICS_TAB = False
    item = proposed(observe_project)
    assert listed(auth_client, observe_project).status_code == 404
    assert decide(auth_client, item, "accept").status_code == 404
    item.refresh_from_db()
    assert item.state == TopicReviewState.OPEN


def test_a_viewer_reads_the_queue_but_cannot_decide(
    organization, workspace, observe_project
):
    item = proposed(observe_project)
    client = viewer(organization, workspace)
    assert listed(client, observe_project).status_code == status.HTTP_200_OK
    refused = decide(client, item, "accept")
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    item.refresh_from_db()
    assert item.state == TopicReviewState.OPEN
    assert not Topic.objects.exists()


def test_items_of_a_project_the_caller_cannot_read_are_not_found(
    auth_client, organization, user
):
    item = proposed(elsewhere(organization, user))
    assert decide(auth_client, item, "accept").status_code == 404
    item.refresh_from_db()
    assert item.state == TopicReviewState.OPEN
    assert not Topic.objects.exists()
