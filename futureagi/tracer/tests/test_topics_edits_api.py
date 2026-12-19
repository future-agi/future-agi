"""A person's changes to topics: GET and POST /tracer/topics/edits/.

Renaming, hiding, unhiding and merging change the topics, record one topic
edit and make the lens's next taxonomy version. Splitting, adding and moving
a session are refused until sessions can be sorted again. Both routes need
the topics entitlement (402) and answer 404 while Topics is off; Viewers read
the edits but can't make them, and topics of other projects are not found.
"""

from __future__ import annotations

import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from tracer.models.topics import (
    Topic,
    TopicEdit,
    TopicStatus,
    TopicTaxonomySource,
    TopicTaxonomyVersion,
)
from tracer.tests._topics import (
    elsewhere,
    live,
    member,
    switch_on,
    topic,
    viewer,
    without_workspace,
)
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.tests.test_instant_eval_insights_roles import REFUSED

pytestmark = pytest.mark.django_db

EDITS = "/tracer/topics/edits/"


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    return settings


@pytest.fixture(autouse=True)
def active_project(observe_project):
    return live(observe_project)


def edit(client, project, op, lens="want", **body):
    return client.post(
        EDITS,
        {"project_id": str(project.id), "lens": lens, "op": op, **body},
        format="json",
    )


def ids(*topics):
    return [str(t.id) for t in topics]


def read(client, project, lens="want"):
    return client.get(EDITS, {"project_id": str(project.id), "lens": lens})


# ─── Rename ──────────────────────────────────────────────────────────────────
def test_a_rename_makes_the_next_version_and_records_one_edit(
    auth_client, observe_project, user
):
    TopicTaxonomyVersion.objects.create(project=observe_project, lens="want", version=3)
    refunds = topic(observe_project, "Refunds")

    response = edit(
        auth_client,
        observe_project,
        "rename",
        topic_ids=ids(refunds),
        name=" Money back ",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["taxonomy_version"] == 4
    assert result["resort"] == "none"
    refunds.refresh_from_db()
    assert refunds.name == "Money back"
    # A renamed topic keeps its name through refits.
    assert refunds.human_locked is True
    (recorded,) = TopicEdit.objects.filter(project=observe_project)
    assert str(recorded.id) == result["edit_id"]
    assert recorded.op == "rename"
    assert recorded.payload == {
        "topic_ids": ids(refunds),
        "from": "Refunds",
        "name": "Money back",
    }
    assert recorded.actor == user
    assert recorded.taxonomy_version == 4
    version = TopicTaxonomyVersion.objects.get(
        project=observe_project, lens="want", version=4
    )
    assert version.source == TopicTaxonomySource.HUMAN

    listed = read(auth_client, observe_project)
    assert listed.status_code == status.HTTP_200_OK, listed.content
    body = listed.json()["result"]
    assert body["version"] == 4
    assert [item["id"] for item in body["edits"]] == [result["edit_id"]]
    assert body["edits"][0]["actor"] == {"id": str(user.pk), "name": user.name}
    # Another lens has its own versions and edits.
    other_lens = read(auth_client, observe_project, lens="short").json()["result"]
    assert other_lens == {"version": 0, "edits": [], "hidden": []}


def test_the_history_lists_the_lens_hidden_topics(auth_client, observe_project):
    """A hidden topic is found again under Edit topics, by name, with Show
    it; a hidden subtopic or another lens's is not listed."""
    live(observe_project)
    gifts = Topic.objects.create(
        project=observe_project, lens="want", name="Gift cards", status="hidden"
    )
    Topic.objects.create(
        project=observe_project, lens="want", name="Refunds", status="active"
    )
    Topic.objects.create(
        project=observe_project,
        lens="want",
        name="Partial",
        status=TopicStatus.HIDDEN,
        parent=gifts,
    )
    Topic.objects.create(
        project=observe_project, lens="short", name="Loops", status="hidden"
    )

    body = read(auth_client, observe_project).json()["result"]

    assert body["hidden"] == [{"id": str(gifts.id), "name": "Gift cards"}]


@pytest.mark.parametrize(
    "body",
    [
        {"name": ""},
        {"name": "   "},
        {"topic_ids": []},
        {"extra_topic": True},
    ],
)
def test_a_rename_needs_one_topic_and_a_name(auth_client, observe_project, body):
    refunds = topic(observe_project, "Refunds")
    other = topic(observe_project, "Orders")
    request = {"topic_ids": ids(refunds), "name": "Money back", **body}
    if request.pop("extra_topic", False):
        request["topic_ids"] = ids(refunds, other)
    response = edit(auth_client, observe_project, "rename", **request)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert not TopicEdit.objects.exists()
    refunds.refresh_from_db()
    assert refunds.name == "Refunds"


# ─── Hide and unhide ─────────────────────────────────────────────────────────
def test_hide_and_unhide_round_trip(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    orders = topic(observe_project, "Orders", status=TopicStatus.CANDIDATE)

    hidden = edit(auth_client, observe_project, "hide", topic_ids=ids(refunds, orders))
    assert hidden.status_code == status.HTTP_200_OK, hidden.content
    assert hidden.json()["result"]["taxonomy_version"] == 1
    statuses = Topic.objects.filter(project=observe_project).values_list(
        "status", flat=True
    )
    assert set(statuses) == {TopicStatus.HIDDEN}

    shown = edit(auth_client, observe_project, "unhide", topic_ids=ids(refunds))
    assert shown.status_code == status.HTTP_200_OK, shown.content
    assert shown.json()["result"]["taxonomy_version"] == 2
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.ACTIVE
    ops = TopicEdit.objects.filter(project=observe_project).order_by("at")
    assert list(ops.values_list("op", flat=True)) == ["hide", "unhide"]

    # Only a hidden topic can be shown again.
    again = edit(auth_client, observe_project, "unhide", topic_ids=ids(refunds))
    assert again.status_code == status.HTTP_400_BAD_REQUEST
    assert TopicEdit.objects.filter(project=observe_project).count() == 2


# ─── Merge ───────────────────────────────────────────────────────────────────
def test_a_merge_points_the_topics_at_their_target(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    returns = topic(observe_project, "Returns")
    money = topic(observe_project, "Money back")

    response = edit(
        auth_client,
        observe_project,
        "merge",
        topic_ids=ids(refunds, returns),
        into=str(money.id),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    for merged in (refunds, returns):
        merged.refresh_from_db()
        assert merged.status == TopicStatus.MERGED
        assert merged.merged_into == money
    money.refresh_from_db()
    assert money.status == TopicStatus.ACTIVE
    recorded = TopicEdit.objects.get(project=observe_project)
    assert recorded.payload["into"] == str(money.id)
    assert sorted(recorded.payload["topic_ids"]) == sorted(ids(refunds, returns))
    # A merged topic can't be changed again.
    renamed = edit(
        auth_client, observe_project, "rename", topic_ids=ids(refunds), name="Again"
    )
    assert renamed.status_code == status.HTTP_400_BAD_REQUEST


def test_the_merge_target_must_be_of_the_same_project_and_lens(
    auth_client, observe_project, organization, user
):
    refunds = topic(observe_project, "Refunds")
    other_lens = topic(observe_project, "Annoyed", lens="feel")
    other_project = topic(elsewhere(organization, user), "Refunds")
    hidden = topic(observe_project, "Old", status=TopicStatus.HIDDEN)

    for target in (other_lens, other_project, hidden):
        response = edit(
            auth_client,
            observe_project,
            "merge",
            topic_ids=ids(refunds),
            into=str(target.id),
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.ACTIVE
    assert not TopicEdit.objects.exists()
    assert not TopicTaxonomyVersion.objects.exists()


def test_a_topic_cannot_be_merged_into_itself(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    response = edit(
        auth_client,
        observe_project,
        "merge",
        topic_ids=ids(refunds),
        into=str(refunds.id),
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.ACTIVE
    assert not TopicEdit.objects.exists()


# ─── Changes that need sorting ───────────────────────────────────────────────
@pytest.mark.parametrize("op", ["split", "add", "move_session"])
def test_changes_that_need_sorting_are_refused_while_off(
    auth_client, observe_project, op
):
    refunds = topic(observe_project, "Refunds")
    active = observe_project.topic_config
    active.status = "off"
    active.enabled = False
    active.save()
    response = edit(
        auth_client,
        observe_project,
        op,
        topic_ids=ids(refunds),
        name="New",
        session_id="s1",
        into=None,
    )
    # An incomplete split fails validation before checking project state.
    if op == "split":
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "parts" in response.json()["detail"]
    else:
        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        assert response.json()["code"] == "topics_off"
    assert not TopicEdit.objects.exists()
    assert not TopicTaxonomyVersion.objects.exists()


# ─── Licence, switch, roles and scope ────────────────────────────────────────
@pytest.mark.parametrize("switched_on", [True, False])
def test_both_routes_need_the_topics_feature(
    auth_client, observe_project, topics_on, switched_on
):
    enterprise("turing_models")
    topics_on.TOPICS_TAB = switched_on
    refunds = topic(observe_project, "Refunds")
    responses = [
        read(auth_client, observe_project),
        edit(auth_client, observe_project, "hide", topic_ids=ids(refunds)),
    ]
    for response in responses:
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert response.json()["error"]["detail"]["feature"] == "insights"
    assert not TopicEdit.objects.exists()


def test_both_routes_are_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on
):
    topics_on.TOPICS_TAB = False
    refunds = topic(observe_project, "Refunds")
    assert read(auth_client, observe_project).status_code == status.HTTP_404_NOT_FOUND
    hidden = edit(auth_client, observe_project, "hide", topic_ids=ids(refunds))
    assert hidden.status_code == status.HTTP_404_NOT_FOUND
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.ACTIVE


def test_a_viewer_reads_the_edits_but_cannot_make_one(
    organization, workspace, observe_project
):
    refunds = topic(observe_project, "Refunds")
    client = viewer(organization, workspace)
    assert read(client, observe_project).status_code == status.HTTP_200_OK
    refused = edit(client, observe_project, "hide", topic_ids=ids(refunds))
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSED in str(refused.data)
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.ACTIVE
    assert not TopicEdit.objects.exists()


def test_topics_of_another_project_are_not_found(
    auth_client, observe_project, organization, user
):
    other = elsewhere(organization, user)
    theirs = topic(other, "Refunds")
    # Named under the caller's own project, it isn't one of its topics.
    response = edit(auth_client, observe_project, "hide", topic_ids=ids(theirs))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    # Its own project is in a workspace the caller can't read.
    response = edit(auth_client, other, "hide", topic_ids=ids(theirs))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert read(auth_client, other).status_code == status.HTTP_404_NOT_FOUND
    # A project of another organization reads the same.
    foreign = elsewhere(Organization.objects.create(name="Elsewhere"), user)
    assert read(auth_client, foreign).status_code == status.HTTP_404_NOT_FOUND
    # An unknown topic, too.
    unknown = edit(auth_client, observe_project, "hide", topic_ids=[str(uuid.uuid4())])
    assert unknown.status_code == status.HTTP_404_NOT_FOUND
    theirs.refresh_from_db()
    assert theirs.status == TopicStatus.ACTIVE
    assert not TopicEdit.objects.exists()


def test_without_a_workspace_only_an_admin_reads_the_edits(
    monkeypatch, organization, observe_project, user
):
    client = without_workspace(monkeypatch, organization, member(organization))
    assert read(client, observe_project).status_code == status.HTTP_404_NOT_FOUND
    owner = without_workspace(monkeypatch, organization, user)
    assert read(owner, observe_project).status_code == status.HTTP_200_OK
