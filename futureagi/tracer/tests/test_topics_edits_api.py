"""A person's changes to topics: GET and POST /tracer/topics/edits/.

Renaming, hiding, unhiding and merging change the topics, record one topic
edit and make the lens's next taxonomy version. Splitting, adding and moving
a session are refused until sessions can be sorted again. Both routes need
the topics entitlement (402) and answer 404 while Topics is off; Viewers read
the edits but can't make them, and topics of other projects are not found.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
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
    assert other_lens == {
        "version": 0,
        "current_at": None,
        "first": None,
        "edits": [],
        "hidden": [],
    }


def test_the_history_names_the_first_topic_list(auth_client, observe_project):
    """The history's first entry is the list Topics made at setup: when, and
    how many topics it found (not ones found later, added by a person, or
    Other). The newest version says when it was made."""
    setup_at = timezone.now() - timedelta(days=20)
    TopicTaxonomyVersion.objects.create(
        project=observe_project,
        lens="want",
        version=1,
        source=TopicTaxonomySource.SETUP,
        frozen_at=setup_at,
    )
    edited_at = timezone.now() - timedelta(days=2)
    TopicTaxonomyVersion.objects.create(
        project=observe_project,
        lens="want",
        version=2,
        source=TopicTaxonomySource.HUMAN,
        frozen_at=edited_at,
    )
    for name in ("Refunds", "Track an order"):
        topic(observe_project, name, first_seen_at=setup_at)
    topic(observe_project, "Price match", first_seen_at=edited_at)
    topic(observe_project, "Other", first_seen_at=setup_at)
    topic(observe_project, "Mine", origin="user", first_seen_at=setup_at)

    body = read(auth_client, observe_project).json()["result"]

    assert body["version"] == 2
    assert body["first"]["version"] == 1
    assert body["first"]["topics"] == 2
    assert body["first"]["units"] == "sessions"
    assert body["first"]["at"][:10] == setup_at.date().isoformat()
    assert body["current_at"][:10] == edited_at.date().isoformat()


def test_a_topic_added_at_night_is_not_of_the_first_list(auth_client, observe_project):
    """It is first seen when the earliest of its sessions began, which is
    before Topics was turned on for sessions of those 30 days."""
    setup_at = timezone.now() - timedelta(days=1)
    sources = (TopicTaxonomySource.SETUP, TopicTaxonomySource.REFIT)
    for version, source in enumerate(sources, start=1):
        TopicTaxonomyVersion.objects.create(
            project=observe_project, lens="want", version=version, source=source
        )
    topic(observe_project, "Refunds", created_version=1, first_seen_at=setup_at)
    earlier = setup_at - timedelta(days=19)
    topic(observe_project, "Invoices", created_version=2, first_seen_at=earlier)

    body = read(auth_client, observe_project).json()["result"]

    assert body["version"] == 2
    assert (body["first"]["version"], body["first"]["topics"]) == (1, 1)


def test_the_history_keeps_to_the_current_list(auth_client, observe_project):
    """A list made again (a reseed) starts over: changes to the list before
    it are left out, so they never fill the newest EDITS_SHOWN."""
    before = TopicEdit.objects.create(
        project=observe_project,
        lens="want",
        op="hide",
        at=timezone.now() - timedelta(days=1),
        taxonomy_version=26,
    )
    TopicTaxonomyVersion.objects.create(
        project=observe_project,
        lens="want",
        version=1,
        source=TopicTaxonomySource.SETUP,
        # Backdated to the day Topics was turned on, as the seed writes it.
        frozen_at=timezone.now() - timedelta(days=30),
    )
    after = TopicEdit.objects.create(
        project=observe_project, lens="want", op="hide", taxonomy_version=2
    )

    body = read(auth_client, observe_project).json()["result"]

    listed = [item["id"] for item in body["edits"]]
    assert listed == [str(after.id)]
    assert str(before.id) not in listed


def test_the_history_lists_the_lens_hidden_topics(auth_client, observe_project):
    """A hidden topic is found again under Edit topics, by name, with Show
    it; a hidden subtopic, another lens's, or a topic a person added and
    removed is not listed."""
    gifts = Topic.objects.create(
        project=observe_project, lens="want", name="Gift cards", status="hidden"
    )
    Topic.objects.create(
        project=observe_project,
        lens="want",
        name="Flaky retry",
        status=TopicStatus.HIDDEN,
        origin="user",
        origin_ref={"removed": True},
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


# ─── Add to topic from the map ───────────────────────────────────────────────
def test_a_move_from_the_map_moves_every_unit_its_dots_stand_for(
    auth_client, observe_project, monkeypatch
):
    """Dots picked on the map with the map's window end: each moves every
    unit it stands for, the answer counts them, and Undo puts each back."""
    from datetime import timedelta

    from django.core.cache import cache

    from tracer.models.topics import TopicAssignment
    from tracer.services.topics import map_read
    from tracer.tests.test_topics_map_1_read import NOW, layout, scattered

    cache.clear()
    # One dot for every 5 units.
    monkeypatch.setattr(map_read, "sessions_per_point", lambda total: 5)
    orders = topic(observe_project, "Orders")
    refunds = topic(observe_project, "Refunds")
    layout(observe_project, "want")
    scattered(observe_project, "want", orders, 60, prefix="o")
    scattered(observe_project, "want", refunds, 20, prefix="r", offset=5.0)
    build = map_read.map_model(
        observe_project,
        "want",
        window=(NOW - timedelta(days=7), NOW),
        unit_ids=None,
        topic_id=None,
        max_points=6000,
        compare=False,
    )
    dots = [p["id"] for p in build["points"] if p["cluster_id"] == str(orders.id)]
    picked = dots[:3]
    stood = map_read.represented_units(observe_project, "want", picked, end=NOW)
    assert len(stood) > len(picked)

    response = edit(
        auth_client,
        observe_project,
        "move_session",
        unit_ids=picked,
        into=str(refunds.id),
        map_end=NOW.isoformat(),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["moved"] == len(stood)
    moved = TopicAssignment.objects.filter(
        project=observe_project, lens="want", unit_id__in=stood
    )
    assert {row.topic_id for row in moved} == {refunds.id}
    assert {row.assigned_by for row in moved} == {"human"}
    assert TopicAssignment.objects.filter(topic=orders).count() == 60 - len(stood)

    undo = edit(auth_client, observe_project, "undo", edit_id=result["undo"]["edit_id"])

    assert undo.status_code == status.HTTP_200_OK, undo.content
    assert TopicAssignment.objects.filter(topic=orders).count() == 60


def test_a_move_of_named_sessions_moves_only_those(auth_client, observe_project):
    from tracer.models.topics import TopicAssignment
    from tracer.tests.test_topics_map_1_read import scattered

    orders = topic(observe_project, "Orders")
    refunds = topic(observe_project, "Refunds")
    scattered(observe_project, "want", orders, 6, prefix="o")

    response = edit(
        auth_client,
        observe_project,
        "move_session",
        unit_ids=["o-001", "o-002"],
        into=str(refunds.id),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["moved"] == 2
    assert TopicAssignment.objects.filter(topic=refunds).count() == 2


def live_rows(project):
    from tracer.models.topics import TopicAssignment

    return TopicAssignment.no_workspace_objects.filter(project=project, lens="want")


def placed(project) -> dict:
    """{unit id: (topic id, sub-topic id, placed by, distance)} now."""
    return {
        row.unit_id: (row.topic_id, row.sub_topic_id, row.assigned_by, row.distance)
        for row in live_rows(project)
    }


@pytest.mark.parametrize("into", ["other", "topic"])
def test_undoing_a_move_puts_each_session_back_exactly(
    auth_client, observe_project, into
):
    """Undo returns a sorted session to its topic, subtopic, placer and
    distance, and leaves one that had no place without one."""
    from tracer.models.topics import TopicAssignment
    from tracer.tests.test_topics_map_1_read import NOW, assign, fact

    orders = topic(observe_project, "Orders")
    late = topic(observe_project, "Late delivery", parent=orders)
    refunds = topic(observe_project, "Refunds")
    sorted_row = assign(
        observe_project, "want", fact(observe_project, "u", NOW), orders, late
    )
    TopicAssignment.objects.filter(pk=sorted_row.pk).update(distance=0.25)
    fact(observe_project, "v", NOW)
    rows = live_rows(observe_project)
    before = placed(observe_project)
    response = edit(
        auth_client,
        observe_project,
        "move_session",
        unit_ids=["u", "v"],
        into=str(refunds.id) if into == "topic" else None,
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert set(rows.values_list("assigned_by", flat=True)) == {"human"}
    assert rows.count() == 2
    assert not rows.filter(sub_topic=late).exists()
    # The history shows the move, not the note of where each session was.
    (item,) = read(auth_client, observe_project).json()["result"]["edits"]
    assert sorted(item["payload"]["unit_ids"]) == ["u", "v"]
    assert item["payload"]["from"] == {"u": str(orders.id), "v": None}
    assert "was" not in item["payload"]

    undo = edit(
        auth_client,
        observe_project,
        "undo",
        edit_id=response.json()["result"]["undo"]["edit_id"],
    )

    assert undo.status_code == status.HTTP_200_OK, undo.content
    assert placed(observe_project) == before
    assert before == {"u": (orders.id, late.id, "centroid", 0.25)}
    assert rows.filter(sub_topic=late).count() == 1
    # Both can be moved again.
    again = edit(auth_client, observe_project, "move_session", unit_ids=["u", "v"])
    assert again.status_code == status.HTTP_200_OK, again.content
    assert rows.count() == 2


def test_undoing_a_move_of_more_sessions_than_a_topic_notes_puts_all_back(
    auth_client, observe_project, monkeypatch
):
    from tracer.models.topics import TopicAssignment
    from tracer.services.topics import store
    from tracer.tests.test_topics_map_1_read import NOW, assign, fact

    monkeypatch.setattr(store, "MAX_NOTED", 1)
    orders = topic(observe_project, "Orders")
    late = topic(observe_project, "Late delivery", parent=orders)
    billing = topic(observe_project, "Billing")
    refunds = topic(observe_project, "Refunds")
    for unit_id, parent, sub, distance in [
        ("a", orders, late, 0.1),
        ("b", orders, None, 0.2),
        ("c", billing, None, 0.3),
    ]:
        row = assign(
            observe_project, "want", fact(observe_project, unit_id, NOW), parent, sub
        )
        TopicAssignment.objects.filter(pk=row.pk).update(distance=distance)
    before = placed(observe_project)
    response = edit(
        auth_client,
        observe_project,
        "move_session",
        unit_ids=["a", "b", "c"],
        into=str(refunds.id),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    moved_to = live_rows(observe_project).values_list("topic_id", flat=True)
    assert set(moved_to) == {refunds.id}

    undo = edit(
        auth_client,
        observe_project,
        "undo",
        edit_id=response.json()["result"]["undo"]["edit_id"],
    )

    assert undo.status_code == status.HTTP_200_OK, undo.content
    assert placed(observe_project) == before
    assert before == {
        "a": (orders.id, late.id, "centroid", 0.1),
        "b": (orders.id, None, "centroid", 0.2),
        "c": (billing.id, None, "centroid", 0.3),
    }


def test_a_move_whose_subtopic_changed_since_cannot_be_undone(
    auth_client, observe_project
):
    from tracer.models.topics import TopicAssignment
    from tracer.tests.test_topics_map_1_read import NOW, assign, fact

    orders = topic(observe_project, "Orders")
    late = topic(observe_project, "Late delivery", parent=orders)
    refunds = topic(observe_project, "Refunds")
    assign(observe_project, "want", fact(observe_project, "u", NOW), orders, late)
    response = edit(
        auth_client,
        observe_project,
        "move_session",
        unit_ids=["u"],
        into=str(refunds.id),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    hidden = edit(auth_client, observe_project, "hide", topic_ids=ids(late))
    assert hidden.status_code == status.HTTP_200_OK, hidden.content

    undo = edit(
        auth_client,
        observe_project,
        "undo",
        edit_id=response.json()["result"]["undo"]["edit_id"],
    )

    assert undo.status_code == status.HTTP_409_CONFLICT, undo.content
    assert undo.json()["code"] == "undo_stale"
    row = TopicAssignment.no_workspace_objects.get(
        project=observe_project, lens="want", unit_id="u", deleted=False
    )
    assert (row.topic_id, row.sub_topic_id) == (refunds.id, None)
