"""Undoing a change to a lens's topics: POST /tracer/topics/edits/ with op
undo and the change's edit_id.

An undo applies the change's inverse and is recorded as its own edit (which
can't be undone). It is refused for a change older than 24 hours, one
already undone, one a newer change touched since, and for review decisions
and undos. Undoing an add or a split sorts the lens again.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.topics import Topic, TopicEdit, TopicStatus, TopicTaxonomyVersion
from tracer.services.topics import alerts
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_topics_customize_2_edits import Resorts, Store
from tracer.views.topics import edits as edit_views

pytestmark = pytest.mark.django_db

EDITS = "/tracer/topics/edits/"


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    return settings


@pytest.fixture(autouse=True)
def config(observe_project):
    return live(observe_project)


@pytest.fixture(autouse=True)
def facts(monkeypatch):
    return Store(monkeypatch)


@pytest.fixture(autouse=True)
def resorts(monkeypatch):
    calls = Resorts()
    monkeypatch.setattr(edit_views, "start_resort", calls)
    return calls


def edit(client, project, op, lens="want", **body):
    response = client.post(
        EDITS,
        {"project_id": str(project.id), "lens": lens, "op": op, **body},
        format="json",
    )
    return response


def done(client, project, op, **body):
    response = edit(client, project, op, **body)
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def undo(client, project, result):
    return edit(client, project, "undo", edit_id=result["edit_id"])


def undone(client, project, result):
    response = undo(client, project, result)
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()["result"]
    # An undo can't itself be undone.
    assert body["undo"] is None
    return body


def ids(*topics):
    return [str(t.id) for t in topics]


# ─── Each change and its inverse ─────────────────────────────────────────────
def test_undoing_a_rename_restores_the_name(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds", description="Money back")
    change = done(
        auth_client,
        observe_project,
        "rename",
        topic_ids=ids(refunds),
        name="Returns",
        description="Items sent back",
    )

    body = undone(auth_client, observe_project, change)

    refunds.refresh_from_db()
    assert refunds.name == "Refunds"
    assert refunds.description == "Money back"
    # Undoing the newest change keeps its version: the list is back as it
    # was, so a change and its undo count as one version, not two.
    assert body["taxonomy_version"] == 1
    recorded = TopicEdit.objects.get(op="undo")
    assert recorded.payload["edit_id"] == change["edit_id"]
    assert recorded.payload["op"] == "rename"


def test_a_renamed_topics_alerts_carry_its_name(auth_client, observe_project):
    """In Alerts and in its mails; one a person named keeps that name."""
    refunds = topic(observe_project, "Refunds")

    def alert(kind, **more):
        return alerts.save_alert(
            observe_project,
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            user=None,
            topic=refunds,
            lens="want",
            kind=kind,
            measure="resolution_rate",
            threshold=0.9,
            emails=["owner@example.com"],
            **more,
        )

    above, own = alert("measure_above"), alert("measure_below", name="Page Sam")

    def names():
        above.refresh_from_db()
        own.refresh_from_db()
        return above.name, own.name

    change = done(
        auth_client, observe_project, "rename", topic_ids=ids(refunds), name="Returns"
    )
    assert names() == ("Topic · Returns · resolution rate back above 90%", "Page Sam")

    undone(auth_client, observe_project, change)
    assert names() == ("Topic · Refunds · resolution rate back above 90%", "Page Sam")


def test_an_undo_that_keeps_the_version_drops_the_kept_split_suggestion(
    auth_client, observe_project
):
    from django.core.cache import cache

    from tracer.views.topics.edit_tools import split_cache_key

    refunds = topic(observe_project, "Refunds")
    change = done(
        auth_client, observe_project, "rename", topic_ids=ids(refunds), name="A"
    )
    key = split_cache_key(refunds.id, change["taxonomy_version"])
    cache.set(key, {"suggestions": []}, timeout=60)

    undone(auth_client, observe_project, change)

    # Kept per topic and version, it was read for the list the undo left.
    assert cache.get(key) is None


def test_undoing_an_older_change_makes_a_new_version(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    orders = topic(observe_project, "Orders")
    first = done(
        auth_client, observe_project, "rename", topic_ids=ids(refunds), name="A"
    )
    done(auth_client, observe_project, "rename", topic_ids=ids(orders), name="B")

    body = undone(auth_client, observe_project, first)

    # The list is not back to any version it had, so the undo is a new one.
    assert body["taxonomy_version"] == 3


def test_undoing_while_a_topic_still_sorts_makes_a_new_version(
    auth_client, observe_project
):
    refunds = topic(observe_project, "Refunds")
    topic(observe_project, "New", sort_progress={"started_at": "2026-12-01"})
    change = done(
        auth_client, observe_project, "rename", topic_ids=ids(refunds), name="A"
    )

    body = undone(auth_client, observe_project, change)

    # A re-sort stops when the version moves under it, so it must move.
    assert body["taxonomy_version"] == 2


def test_a_hidden_topic_still_marked_sorting_does_not_make_undo_a_new_version(
    auth_client, observe_project
):
    refunds = topic(observe_project, "Refunds")
    # A part of an undone split, left marked sorting before removals ended
    # their sort: hidden, so nothing the version could stop sorts it.
    topic(
        observe_project,
        "Old part",
        status=TopicStatus.HIDDEN,
        sort_progress={"started_at": "2026-12-01"},
    )
    change = done(
        auth_client, observe_project, "rename", topic_ids=ids(refunds), name="A"
    )

    body = undone(auth_client, observe_project, change)

    assert body["taxonomy_version"] == 1


def test_undoing_a_hide_restores_the_status(auth_client, observe_project):
    maybe = topic(observe_project, "Maybe", status=TopicStatus.CANDIDATE)
    change = done(auth_client, observe_project, "hide", topic_ids=ids(maybe))
    undone(auth_client, observe_project, change)
    maybe.refresh_from_db()
    assert maybe.status == TopicStatus.CANDIDATE


def test_undoing_an_unhide_hides_again(auth_client, observe_project):
    old = topic(observe_project, "Old", status=TopicStatus.HIDDEN)
    change = done(auth_client, observe_project, "unhide", topic_ids=ids(old))
    undone(auth_client, observe_project, change)
    old.refresh_from_db()
    assert old.status == TopicStatus.HIDDEN


def test_undoing_a_merge_and_an_unmerge(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    returns = topic(observe_project, "Returns", status=TopicStatus.CANDIDATE)
    money = topic(observe_project, "Money back")
    merge = done(
        auth_client,
        observe_project,
        "merge",
        topic_ids=ids(refunds, returns),
        into=str(money.id),
    )

    undone(auth_client, observe_project, merge)

    refunds.refresh_from_db()
    returns.refresh_from_db()
    assert (refunds.status, refunds.merged_into) == (TopicStatus.ACTIVE, None)
    assert (returns.status, returns.merged_into) == (TopicStatus.CANDIDATE, None)

    merged_again = done(
        auth_client,
        observe_project,
        "merge",
        topic_ids=ids(refunds),
        into=str(money.id),
    )
    # The first merge and its undo made one version between them.
    assert merged_again["taxonomy_version"] == 2
    unmerge = done(auth_client, observe_project, "unmerge", topic_ids=ids(refunds))
    undone(auth_client, observe_project, unmerge)
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.MERGED
    assert refunds.merged_into == money


def test_undoing_an_add_removes_the_topic_and_sorts_again(
    auth_client, observe_project, resorts
):
    change = done(auth_client, observe_project, "add", name="Price match")
    (made_id,) = change["topic_ids"]
    assert Topic.objects.get(id=made_id).sort_progress.get("started_at")

    body = undone(auth_client, observe_project, change)

    made = Topic.objects.get(id=made_id)
    assert made.status == TopicStatus.HIDDEN
    assert made.origin_ref["removed"] is True
    # A removed topic sorts nothing more: it never reads as sorting.
    assert made.sort_progress.get("finished_at")
    assert body["resort"] == "queued"
    assert resorts.calls[-1]["topic_ids"] == [made_id]


def _placed(project, topic_row, count, prefix):
    """``count`` sessions sorted into ``topic_row`` (want)."""
    from tracer.models.topics import TopicAssignment, TopicSessionFact

    facts = TopicSessionFact.no_workspace_objects.bulk_create(
        [
            TopicSessionFact(project=project, unit="sessions", unit_id=f"{prefix}{i}")
            for i in range(count)
        ]
    )
    TopicAssignment.no_workspace_objects.bulk_create(
        [
            TopicAssignment(
                project=project,
                lens="want",
                fact=fact,
                unit_id=fact.unit_id,
                started_at=fact.started_at,
                topic=topic_row,
                assigned_by="centroid",
                taxonomy_version=1,
            )
            for fact in facts
        ]
    )


def test_undoing_a_split_brings_the_source_back(auth_client, observe_project, resorts):
    from tracer.models.topics import TopicAssignment

    source = topic(observe_project, "Refunds")
    other = topic(observe_project, "Orders")
    change = done(
        auth_client,
        observe_project,
        "split",
        topic_ids=ids(source),
        parts=[{"name": "Late"}, {"name": "Lost"}],
    )
    late, lost = (Topic.objects.get(id=i) for i in change["topic_ids"])
    # What the split's re-sort did: the source's sessions went to its parts.
    _placed(observe_project, late, 3, "late-")
    _placed(observe_project, lost, 2, "lost-")
    _placed(observe_project, other, 4, "order-")

    body = undone(auth_client, observe_project, change)

    source.refresh_from_db()
    assert source.status == TopicStatus.ACTIVE
    assert "split_into" not in source.origin_ref
    assert source.sort_progress["finished_at"]
    for part in Topic.objects.filter(id__in=change["topic_ids"]):
        assert part.status == TopicStatus.HIDDEN
        assert part.origin_ref["removed"] is True
    # The parts' sessions are back in the source at once; nothing else moved.
    held = TopicAssignment.no_workspace_objects.filter(project=observe_project)
    assert held.filter(topic=source).count() == 5
    assert held.filter(topic=other).count() == 4
    assert not held.filter(topic_id__in=change["topic_ids"]).exists()
    # The re-sort drops the parts' centroids; the source is not sorted again,
    # so it never reads as sorting with no seed to sort by.
    assert body["resort"] == "queued"
    assert set(resorts.calls[-1]["topic_ids"]) == set(change["topic_ids"])


def test_undoing_a_move_that_noted_the_topic_alone_puts_the_session_back_by_hand(
    auth_client, observe_project, facts
):
    """A move saved before its sessions' whole place was noted with it."""
    orders = topic(observe_project, "Orders")
    refunds = topic(observe_project, "Refunds")
    facts.add_fact("s1", orders.id)
    change = done(
        auth_client,
        observe_project,
        "move_session",
        session_id="s1",
        into=str(refunds.id),
    )
    move = TopicEdit.objects.get(id=change["edit_id"])
    old = TopicEdit.objects.create(
        project=observe_project,
        lens=move.lens,
        op=move.op,
        payload={k: v for k, v in move.payload.items() if k != "took"},
        actor=move.actor,
    )

    body = undone(auth_client, observe_project, {"edit_id": str(old.id)})

    assert facts.assigned[-1] == ("s1", str(orders.id), "human", 0)
    # Moving sessions, and undoing it, keep the lens's version.
    assert body["taxonomy_version"] == 0
    assert not TopicTaxonomyVersion.objects.exists()


def test_undoing_a_reorder_restores_positions(auth_client, observe_project):
    a = topic(observe_project, "A", position=0)
    b = topic(observe_project, "B", position=1)
    c = topic(observe_project, "C")
    change = done(
        auth_client, observe_project, "reorder", order=ids(c, b, a), topic_ids=ids(c)
    )

    undone(auth_client, observe_project, change)

    positions = {t.name: t.position for t in Topic.objects.filter(id__in=ids(a, b, c))}
    assert positions == {"A": 0, "B": 1, "C": None}


def test_undoing_a_hand_off_mark(auth_client, observe_project):
    agent = topic(observe_project, "Talk to a person")
    change = done(auth_client, observe_project, "mark_handoff", topic_ids=ids(agent))
    undone(auth_client, observe_project, change)
    agent.refresh_from_db()
    assert agent.expected_handoff is False


# ─── Refusals ────────────────────────────────────────────────────────────────
def _refused(response, code):
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == code


def test_a_change_is_undone_once(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    change = done(auth_client, observe_project, "hide", topic_ids=ids(refunds))
    undone(auth_client, observe_project, change)
    _refused(undo(auth_client, observe_project, change), "already_undone")
    assert TopicEdit.objects.filter(op="undo").count() == 1


def test_a_change_older_than_a_day_stays(auth_client, observe_project, user):
    refunds = topic(observe_project, "Refunds")
    old = TopicEdit.objects.create(
        project=observe_project,
        lens="want",
        op="rename",
        payload={"topic_ids": ids(refunds), "from": "Old", "name": "Refunds"},
        actor=user,
        at=timezone.now() - timedelta(hours=25),
        taxonomy_version=1,
    )
    _refused(
        edit(auth_client, observe_project, "undo", edit_id=str(old.id)), "undo_expired"
    )
    refunds.refresh_from_db()
    assert refunds.name == "Refunds"


def test_a_change_touched_since_is_stale(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    first = done(
        auth_client, observe_project, "rename", topic_ids=ids(refunds), name="Returns"
    )
    done(auth_client, observe_project, "rename", topic_ids=ids(refunds), name="Money")
    _refused(undo(auth_client, observe_project, first), "undo_stale")
    refunds.refresh_from_db()
    assert refunds.name == "Money"


def test_an_undo_and_a_review_decision_cannot_be_undone(
    auth_client, observe_project, user
):
    refunds = topic(observe_project, "Refunds")
    change = done(auth_client, observe_project, "hide", topic_ids=ids(refunds))
    body = undone(auth_client, observe_project, change)
    _refused(
        edit(auth_client, observe_project, "undo", edit_id=body["edit_id"]),
        "not_undoable",
    )
    decision = TopicEdit.objects.create(
        project=observe_project, lens="want", op="ignore", payload={}, actor=user
    )
    _refused(
        edit(auth_client, observe_project, "undo", edit_id=str(decision.id)),
        "not_undoable",
    )


def test_an_unknown_change_is_not_found(auth_client, observe_project):
    response = edit(
        auth_client,
        observe_project,
        "undo",
        edit_id="00000000-0000-0000-0000-000000000009",
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
