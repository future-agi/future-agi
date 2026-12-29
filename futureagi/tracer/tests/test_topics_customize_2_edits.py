"""E26's newer changes to a lens's topics: POST /tracer/topics/edits/ with
add, split, move_session, unmerge, reorder, mark_handoff, and hide of a topic
still sorting in (a removal).

Every change needs Topics live (409 topics_off). Adding, splitting and
removing queue a re-sort through ``starters.start_resort`` after the change
is saved; a build without it refuses them (409 needs_sorting). Viewers can't
make changes, and topics of other projects are not found.

The hourly sweep mutes the alerts of hidden and merged topics; showing a
topic again (unhide, unmerge, or undoing a hide, merge or split) turns those
alerts back on, but never a mute a person chose.

The Topics store is stubbed: facts and assignments live in memory here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from rest_framework import status

from tracer.models.monitor import UserAlertMonitor
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicEdit,
    TopicStatus,
    TopicTaxonomyVersion,
)
from tracer.services.topics import alerts, store
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_roles import REFUSED
from tracer.views.topics import edits as edit_views

pytestmark = pytest.mark.django_db

EDITS = "/tracer/topics/edits/"
SORTING = {"done": 0, "total": 10, "started_at": "2026-12-01T00:00:00+00:00"}


class Resorts:
    """The re-sorts started, in order."""

    def __init__(self):
        self.calls = []

    def __call__(self, project_id, organization_id, lens, topic_ids, edit_id):
        self.calls.append(
            {
                "project_id": project_id,
                "organization_id": organization_id,
                "lens": lens,
                "topic_ids": list(topic_ids),
                "edit_id": edit_id,
            }
        )
        return f"topics-resort-{project_id}-{lens}"


class Rows(list):
    """Enough of a fact queryset for a change."""

    def only(self, *names):
        return self


class Store:
    """Facts and the assignments written, in memory."""

    def __init__(self, monkeypatch):
        self.facts_by_id: dict[str, SimpleNamespace] = {}
        self.current: dict[str, str | None] = {}
        self.assigned: list[tuple] = []
        monkeypatch.setattr(store, "facts", self.facts)
        monkeypatch.setattr(store, "assign", self.assign)
        # A person's moves are written in one batch.
        monkeypatch.setattr(store, "assign_many", self.assign_many)
        monkeypatch.setattr(store, "assignments", self.assignments)

    def add_fact(self, unit_id, topic_id=None):
        self.facts_by_id[unit_id] = SimpleNamespace(
            unit_id=unit_id, started_at=datetime(2026, 12, 1, tzinfo=UTC)
        )
        self.current[unit_id] = str(topic_id) if topic_id else None

    def facts(self, project, *, unit=None, window=None, unit_ids=None):
        rows = list(self.facts_by_id.values())
        if unit_ids is not None:
            rows = [fact for fact in rows if fact.unit_id in unit_ids]
        return Rows(rows)

    def assign(
        self,
        project,
        lens,
        fact,
        topic_id,
        *,
        sub_topic_id=None,
        distance=None,
        assigned_by,
        taxonomy_version,
    ):
        self.assigned.append((fact.unit_id, topic_id, assigned_by, taxonomy_version))
        self.current[fact.unit_id] = topic_id
        return SimpleNamespace(unit_id=fact.unit_id, topic_id=topic_id)

    def assign_many(
        self, project, lens, facts, topic_id, *, assigned_by, taxonomy_version
    ):
        for fact in facts:
            self.assign(
                project,
                lens,
                fact,
                topic_id,
                assigned_by=assigned_by,
                taxonomy_version=taxonomy_version,
            )
        return len(list(facts))

    def assignments(
        self,
        project,
        lens,
        *,
        window=None,
        topic_ids=None,
        unit_ids=None,
        include_other=True,
    ):
        return [
            SimpleNamespace(
                unit_id=unit_id,
                topic_id=topic_id,
                sub_topic_id=None,
                assigned_by="centroid",
                taxonomy_version=1,
            )
            for unit_id, topic_id in self.current.items()
            if unit_ids is None or unit_id in unit_ids
        ]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    # Topics bills and is licensed as part of Insights (CONTRACT Q2).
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
    return client.post(
        EDITS,
        {"project_id": str(project.id), "lens": lens, "op": op, **body},
        format="json",
    )


def ids(*topics):
    return [str(t.id) for t in topics]


def ok(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def refused(response, code, status_code=status.HTTP_409_CONFLICT):
    assert response.status_code == status_code, response.content
    assert response.json()["code"] == code
    return response


# ─── Add ─────────────────────────────────────────────────────────────────────
def test_add_makes_a_sorting_topic_and_queues_a_resort(
    auth_client, observe_project, resorts
):
    result = ok(
        edit(
            auth_client,
            observe_project,
            "add",
            name=" Price match ",
            examples=["Can you match this price?", " ", "Do you price match?"],
        )
    )

    (made,) = Topic.objects.filter(project=observe_project)
    assert result["topic_ids"] == [str(made.id)]
    assert result["resort"] == "queued"
    assert result["taxonomy_version"] == 1
    assert result["undo"] == {"op": "undo", "edit_id": result["edit_id"]}
    assert made.name == "Price match"
    assert made.status == TopicStatus.CANDIDATE
    assert made.origin == "user"
    assert made.human_locked is True
    assert made.named_by == "human"
    assert made.examples == ["Can you match this price?", "Do you price match?"]
    assert made.description == (
        'Matches phrases like "Can you match this price?", "Do you price match?".'
    )
    assert made.created_version == 1
    assert made.sort_progress["started_at"]
    assert made.sort_progress["finished_at"] is None
    recorded = TopicEdit.objects.get(project=observe_project)
    assert recorded.op == "add"
    assert recorded.payload["names"] == {str(made.id): "Price match"}
    # Started once, after the change was saved, naming the new topic.
    assert resorts.calls == [
        {
            "project_id": str(observe_project.id),
            "organization_id": str(observe_project.organization_id),
            "lens": "want",
            "topic_ids": [str(made.id)],
            "edit_id": result["edit_id"],
        }
    ]


def test_add_with_sessions_places_them_by_hand(auth_client, observe_project, facts):
    facts.add_fact("u1")
    facts.add_fact("u2")

    result = ok(
        edit(
            auth_client,
            observe_project,
            "add",
            name="Price match",
            unit_ids=["u1", "u2", "u3"],
        )
    )

    (made_id,) = result["topic_ids"]
    assert facts.assigned == [("u1", made_id, "human", 1), ("u2", made_id, "human", 1)]
    made = Topic.objects.get(id=made_id)
    assert made.origin_ref["seed"] == {"unit_ids": ["u1", "u2", "u3"]}
    # Where each placed session was, so undoing the add gives it back.
    assert made.origin_ref["took"]["from"] == [
        {
            "topic": None,
            "sub": None,
            "by": "centroid",
            "units": ["u1", "u2"],
            "dist": [None, None],
        }
    ]
    assert TopicEdit.objects.get().payload["unit_ids_count"] == 2


def test_add_refuses_a_name_already_taken(auth_client, observe_project, resorts):
    topic(observe_project, "Refunds")
    refused(
        edit(auth_client, observe_project, "add", name=" refunds "), "already_exists"
    )
    assert not TopicEdit.objects.exists()
    assert not TopicTaxonomyVersion.objects.exists()
    assert resorts.calls == []


def test_add_refuses_a_list_lens_and_an_unknown_one(
    auth_client, observe_project, config
):
    config.lenses = [
        "want",
        {
            "id": "reason",
            "name": "Reason",
            "question": "Why?",
            "mode": "list",
            "labels": ["Late", "Lost"],
        },
    ]
    config.save(update_fields=["lenses"])
    refused(
        edit(auth_client, observe_project, "add", lens="reason", name="Damaged"),
        "list_lens",
    )
    unknown = edit(auth_client, observe_project, "add", lens="nope", name="Damaged")
    assert unknown.status_code == status.HTTP_400_BAD_REQUEST
    assert not Topic.objects.exists()


def test_add_takes_up_to_three_examples(auth_client, observe_project):
    response = edit(
        auth_client, observe_project, "add", name="Price", examples=["a", "b", "c", "d"]
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not Topic.objects.exists()


# ─── Split ───────────────────────────────────────────────────────────────────
def test_split_keeps_the_source_sorting_and_makes_its_parts(
    auth_client, observe_project, resorts
):
    """The source stays on the list, sorting, until its parts finish (the
    re-sort hides it then): the design keeps it while the new topics sort."""
    source = topic(observe_project, "Refunds")
    child = topic(observe_project, "Late refunds", parent=source)

    result = ok(
        edit(
            auth_client,
            observe_project,
            "split",
            topic_ids=ids(source),
            parts=[
                {"name": "late refunds", "unit_ids": None},
                {"name": "Refund status", "unit_ids": ["u1", "u2"]},
            ],
        )
    )

    assert result["resort"] == "queued"
    late, refund_status = (Topic.objects.get(id=i) for i in result["topic_ids"])
    source.refresh_from_db()
    assert source.status == TopicStatus.ACTIVE
    assert source.sort_progress["started_at"]
    assert source.sort_progress["finished_at"] is None
    assert source.origin_ref["split_into"] == result["topic_ids"]
    for part in (late, refund_status):
        assert part.status == TopicStatus.CANDIDATE
        assert part.origin == "user"
        assert part.description == "Split from Refunds."
        assert part.origin_ref["split_from"] == str(source.id)
        assert part.sort_progress["finished_at"] is None
    # A part named like a subtopic is seeded from it.
    assert late.origin_ref["seed"] == {"sub_topic_id": str(child.id)}
    assert refund_status.origin_ref["seed"] == {"unit_ids": ["u1", "u2"]}
    (call,) = resorts.calls
    assert set(result["topic_ids"]) <= set(call["topic_ids"])
    payload = TopicEdit.objects.get(op="split").payload
    assert payload["from_status"] == {str(source.id): "active"}
    assert [p["name"] for p in payload["parts"]] == ["late refunds", "Refund status"]


def test_split_parts_count_only_what_the_source_holds(
    auth_client, observe_project, facts, monkeypatch
):
    """The progress denominator is the split topic's own units from the
    first write (QA saw the whole lens, 4,426, before 512)."""
    source = topic(observe_project, "Add an endpoint")
    other = topic(observe_project, "Orders")
    for i in range(3):
        facts.add_fact(f"s{i}", source.id)
    for i in range(5):
        facts.add_fact(f"o{i}", other.id)
    every = facts.assignments

    def held(project, lens, *, topic_ids=None, **kwargs):
        rows = every(project, lens, **kwargs)
        return [r for r in rows if topic_ids is None or r.topic_id in topic_ids]

    monkeypatch.setattr(store, "assignments", held)

    result = ok(
        edit(
            auth_client,
            observe_project,
            "split",
            topic_ids=ids(source),
            parts=[
                {"name": "REST route", "unit_ids": ["s0"]},
                {"name": "Webhook receiver", "unit_ids": ["s1"]},
            ],
        )
    )

    source.refresh_from_db()
    assert source.sort_progress["total"] == 3
    for part in Topic.objects.filter(id__in=result["topic_ids"]):
        assert part.sort_progress["total"] == 3
        assert part.sort_progress["done"] == 0


def test_a_topic_still_sorting_cannot_be_split(auth_client, observe_project):
    source = topic(observe_project, "Refunds", sort_progress=SORTING)
    refused(
        edit(
            auth_client,
            observe_project,
            "split",
            topic_ids=ids(source),
            parts=[{"name": "A"}, {"name": "B"}],
        ),
        "still_sorting",
    )
    assert Topic.objects.count() == 1


@pytest.mark.parametrize(
    "parts",
    [
        [{"name": "A"}, {"name": " a "}],
        [{"name": "Refunds"}, {"name": "B"}],
        [{"name": "Only one"}],
    ],
    ids=["duplicate", "same-as-source", "one-part"],
)
def test_split_parts_need_their_own_names(auth_client, observe_project, parts):
    source = topic(observe_project, "Refunds")
    response = edit(
        auth_client, observe_project, "split", topic_ids=ids(source), parts=parts
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    source.refresh_from_db()
    assert source.status == TopicStatus.ACTIVE
    assert not TopicEdit.objects.exists()


# ─── Move sessions ───────────────────────────────────────────────────────────
def test_moving_a_session_places_it_by_hand(auth_client, observe_project, facts):
    orders = topic(observe_project, "Orders")
    refunds = topic(observe_project, "Refunds")
    facts.add_fact("s1", orders.id)

    result = ok(
        edit(
            auth_client,
            observe_project,
            "move_session",
            session_id="s1",
            into=str(refunds.id),
        )
    )

    assert facts.assigned == [("s1", str(refunds.id), "human", 0)]
    assert result["resort"] == "none"
    # Moving sessions keeps the lens's version.
    assert result["taxonomy_version"] == 0
    assert not TopicTaxonomyVersion.objects.exists()
    recorded = TopicEdit.objects.get()
    assert recorded.taxonomy_version is None
    assert recorded.payload["from"] == {"s1": str(orders.id)}
    assert recorded.payload["into_name"] == "Refunds"

    # Into Other.
    ok(edit(auth_client, observe_project, "move_session", unit_ids=["s1"], into=None))
    assert facts.assigned[-1] == ("s1", None, "human", 0)


def test_moving_sessions_not_sorted_yet_is_not_found(auth_client, observe_project):
    response = edit(auth_client, observe_project, "move_session", session_id="s9")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not TopicEdit.objects.exists()


# ─── Unmerge, reorder, hand-off ──────────────────────────────────────────────
def test_unmerge_restores_the_status_before_the_merge(auth_client, observe_project):
    maybe = topic(observe_project, "Maybe", status=TopicStatus.CANDIDATE)
    target = topic(observe_project, "Orders")
    ok(
        edit(
            auth_client,
            observe_project,
            "merge",
            topic_ids=ids(maybe),
            into=str(target.id),
        )
    )

    result = ok(edit(auth_client, observe_project, "unmerge", topic_ids=ids(maybe)))

    maybe.refresh_from_db()
    assert maybe.status == TopicStatus.CANDIDATE
    assert maybe.merged_into is None
    assert result["taxonomy_version"] == 2
    payload = TopicEdit.objects.get(op="unmerge").payload
    assert payload["into"] == str(target.id)
    # Only a merged topic can be unmerged.
    again = edit(auth_client, observe_project, "unmerge", topic_ids=ids(maybe))
    assert again.status_code == status.HTTP_400_BAD_REQUEST


def test_reorder_sets_positions_and_keeps_the_version(auth_client, observe_project):
    a, b, c = (topic(observe_project, name) for name in ("A", "B", "C"))
    d = topic(observe_project, "D", position=5)

    result = ok(
        edit(
            auth_client,
            observe_project,
            "reorder",
            order=ids(b, a, c),
            topic_ids=ids(b),
        )
    )

    positions = {
        t.name: t.position for t in Topic.objects.filter(id__in=ids(a, b, c, d))
    }
    assert positions == {"B": 0, "A": 1, "C": 2, "D": None}
    assert result["taxonomy_version"] == 0
    assert result["resort"] == "none"
    assert not TopicTaxonomyVersion.objects.exists()
    payload = TopicEdit.objects.get(op="reorder").payload
    assert payload["moved"] == {"topic_id": str(b.id), "name": "B", "position": 1}
    assert payload["from_positions"][str(d.id)] == 5


def test_reorder_needs_topics_of_the_lens(
    auth_client, observe_project, organization, user
):
    a = topic(observe_project, "A")
    theirs = topic(elsewhere(organization, user), "Theirs")
    response = edit(auth_client, observe_project, "reorder", order=ids(a, theirs))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    a.refresh_from_db()
    assert a.position is None


def test_mark_handoff_sets_the_flag(auth_client, observe_project):
    agent = topic(observe_project, "Talk to a person")
    result = ok(
        edit(auth_client, observe_project, "mark_handoff", topic_ids=ids(agent))
    )
    agent.refresh_from_db()
    assert agent.expected_handoff is True
    assert result["taxonomy_version"] == 1
    assert TopicEdit.objects.get().payload["from"] == {str(agent.id): False}


# ─── Hide and remove ─────────────────────────────────────────────────────────
def test_hiding_a_topic_still_sorting_removes_it(auth_client, observe_project, resorts):
    fresh = topic(observe_project, "Price match", sort_progress=SORTING)
    result = ok(edit(auth_client, observe_project, "hide", topic_ids=ids(fresh)))
    fresh.refresh_from_db()
    assert fresh.status == TopicStatus.HIDDEN
    assert fresh.origin_ref["removed"] is True
    assert result["resort"] == "queued"
    assert resorts.calls[0]["topic_ids"] == [str(fresh.id)]
    payload = TopicEdit.objects.get().payload
    assert payload["removed"] == [str(fresh.id)]
    assert payload["from_status"] == {str(fresh.id): "active"}


def test_removing_a_topic_that_could_not_sort_removes_it(
    auth_client, observe_project, resorts
):
    # It holds nothing ("Couldn't sort"): Remove topic takes it off as
    # removed, with nothing to give back or sort again (it was only hidden).
    probe = topic(
        observe_project,
        "Price match request",
        origin="user",
        sort_progress={
            "done": 0,
            "total": 0,
            "started_at": "2026-12-01T00:00:00+00:00",
            "finished_at": "2026-12-01T00:00:02+00:00",
            "error": "no_seed",
        },
    )
    result = ok(edit(auth_client, observe_project, "hide", topic_ids=ids(probe)))
    probe.refresh_from_db()
    assert probe.status == TopicStatus.HIDDEN
    assert probe.origin_ref["removed"] is True
    assert result["resort"] == "none"
    assert resorts.calls == []
    assert TopicEdit.objects.get().payload["removed"] == [str(probe.id)]


def test_a_plain_hide_queues_nothing(auth_client, observe_project, resorts):
    done = topic(observe_project, "Refunds")
    result = ok(edit(auth_client, observe_project, "hide", topic_ids=ids(done)))
    done.refresh_from_db()
    assert "removed" not in done.origin_ref
    assert result["resort"] == "none"
    assert resorts.calls == []


def test_hiding_a_topic_a_person_added_removes_it_once_sorted(
    auth_client, observe_project, resorts
):
    """A topic a person added is removed, not hidden, whatever its sorting
    state; a part of a split topic is hidden as any topic is."""
    finished = {**SORTING, "finished_at": "2026-12-01T01:00:00+00:00"}
    mine = topic(observe_project, "Flaky retry", origin="user", sort_progress=finished)
    part = topic(
        observe_project,
        "Card refunds",
        origin="user",
        origin_ref={"split_from": "src"},
        sort_progress=finished,
    )

    result = ok(edit(auth_client, observe_project, "hide", topic_ids=ids(mine)))
    mine.refresh_from_db()
    assert mine.status == TopicStatus.HIDDEN
    assert mine.origin_ref["removed"] is True
    assert result["resort"] == "queued"
    assert TopicEdit.objects.get().payload["removed"] == [str(mine.id)]

    split = ok(edit(auth_client, observe_project, "hide", topic_ids=ids(part)))
    part.refresh_from_db()
    assert "removed" not in part.origin_ref
    assert split["resort"] == "none"


# ─── Alerts come back with the topic ─────────────────────────────────────────
def alert_on(project, watched) -> UserAlertMonitor:
    return alerts.save_alert(
        project,
        organization=project.organization,
        workspace=project.workspace,
        user=None,
        topic=watched,
        lens=watched.lens,
        kind="measure_below",
        measure="resolution_rate",
        threshold=0.85,
        emails=["owner@example.com"],
    )


def swept(project, watched, reason: str) -> None:
    """Mutes the topic's alert as the hourly sweep does once the topic is
    hidden or merged."""
    assert alerts.disable_for_topics(project, [watched.id], reason) == 1


def muted(monitor: UserAlertMonitor) -> bool:
    monitor.refresh_from_db()
    return bool(monitor.is_mute)


def test_hiding_or_merging_stops_the_alert_at_once(auth_client, observe_project):
    """The alert stops watching with the edit, not at the next sweep, so
    Alerts never reads Healthy for a topic that is off the list."""
    refunds = topic(observe_project, "Refunds")
    orders = topic(observe_project, "Orders")
    hidden = alert_on(observe_project, refunds)
    merged = alert_on(observe_project, orders)
    ok(edit(auth_client, observe_project, "hide", topic_ids=ids(refunds)))
    assert muted(hidden)
    assert hidden.logs[-1]["event"] == "topic_hidden"

    target = topic(observe_project, "Account")
    ok(
        edit(
            auth_client,
            observe_project,
            "merge",
            topic_ids=ids(orders),
            into=str(target.id),
        )
    )
    assert muted(merged)
    assert merged.logs[-1]["event"] == "topic_merged"


def test_unhiding_turns_the_topics_alert_back_on(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    monitor = alert_on(observe_project, refunds)
    ok(edit(auth_client, observe_project, "hide", topic_ids=ids(refunds)))
    swept(observe_project, refunds, "topic_hidden")
    assert muted(monitor)

    ok(edit(auth_client, observe_project, "unhide", topic_ids=ids(refunds)))

    assert not muted(monitor)
    assert monitor.logs[-1]["event"] == "topic_restored"


def test_undoing_a_hide_turns_the_alert_back_on(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    monitor = alert_on(observe_project, refunds)
    hidden = ok(edit(auth_client, observe_project, "hide", topic_ids=ids(refunds)))
    swept(observe_project, refunds, "topic_hidden")

    ok(edit(auth_client, observe_project, "undo", edit_id=hidden["edit_id"]))

    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.ACTIVE
    assert not muted(monitor)


def test_unmerging_turns_the_alert_back_on(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    orders = topic(observe_project, "Orders")
    monitor = alert_on(observe_project, refunds)
    ok(
        edit(
            auth_client,
            observe_project,
            "merge",
            topic_ids=ids(refunds),
            into=str(orders.id),
        )
    )
    swept(observe_project, refunds, "topic_merged")

    ok(edit(auth_client, observe_project, "unmerge", topic_ids=ids(refunds)))

    assert not muted(monitor)


def test_undoing_a_merge_turns_the_alert_back_on(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    orders = topic(observe_project, "Orders")
    monitor = alert_on(observe_project, refunds)
    merged = ok(
        edit(
            auth_client,
            observe_project,
            "merge",
            topic_ids=ids(refunds),
            into=str(orders.id),
        )
    )
    swept(observe_project, refunds, "topic_merged")

    ok(edit(auth_client, observe_project, "undo", edit_id=merged["edit_id"]))

    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.ACTIVE
    assert not muted(monitor)


def test_undoing_a_split_turns_the_sources_alert_back_on(auth_client, observe_project):
    source = topic(observe_project, "Refunds")
    monitor = alert_on(observe_project, source)
    split = ok(
        edit(
            auth_client,
            observe_project,
            "split",
            topic_ids=ids(source),
            parts=[{"name": "Late refunds"}, {"name": "Refund status"}],
        )
    )
    swept(observe_project, source, "topic_hidden")

    ok(edit(auth_client, observe_project, "undo", edit_id=split["edit_id"]))

    source.refresh_from_db()
    assert source.status == TopicStatus.ACTIVE
    assert not muted(monitor)


def test_an_unmerge_back_to_hidden_leaves_the_alert_off(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds", status=TopicStatus.HIDDEN)
    orders = topic(observe_project, "Orders")
    monitor = alert_on(observe_project, refunds)
    ok(
        edit(
            auth_client,
            observe_project,
            "merge",
            topic_ids=ids(refunds),
            into=str(orders.id),
        )
    )
    swept(observe_project, refunds, "topic_merged")

    ok(edit(auth_client, observe_project, "unmerge", topic_ids=ids(refunds)))

    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.HIDDEN
    assert muted(monitor)


def test_a_mute_a_person_chose_stays_after_unhiding(auth_client, observe_project):
    refunds = topic(observe_project, "Refunds")
    monitor = alert_on(observe_project, refunds)
    # Muted by a person: no topic event in its log.
    UserAlertMonitor.no_workspace_objects.filter(id=monitor.id).update(
        is_mute=True, logs=[]
    )
    ok(edit(auth_client, observe_project, "hide", topic_ids=ids(refunds)))

    ok(edit(auth_client, observe_project, "unhide", topic_ids=ids(refunds)))

    assert muted(monitor)


# ─── Gates ───────────────────────────────────────────────────────────────────
def _bodies(project):
    refunds = topic(project, "Refunds")
    orders = topic(project, "Orders")
    return {
        "rename": {"topic_ids": ids(refunds), "name": "New"},
        "hide": {"topic_ids": ids(refunds)},
        "merge": {"topic_ids": ids(refunds), "into": str(orders.id)},
        "add": {"name": "New"},
        "split": {"topic_ids": ids(refunds), "parts": [{"name": "A"}, {"name": "B"}]},
        "move_session": {"session_id": "s1"},
        "reorder": {"order": ids(orders, refunds)},
        "mark_handoff": {"topic_ids": ids(refunds)},
    }


@pytest.mark.parametrize(
    "op",
    [
        "rename",
        "hide",
        "merge",
        "add",
        "split",
        "move_session",
        "reorder",
        "mark_handoff",
    ],
)
def test_every_change_needs_topics_live(auth_client, observe_project, op):
    TopicConfig.objects.filter(project=observe_project).update(status="off")
    body = _bodies(observe_project)[op]
    refused(edit(auth_client, observe_project, op, **body), "topics_off")
    assert not TopicEdit.objects.exists()
    assert not TopicTaxonomyVersion.objects.exists()


def test_changes_that_sort_need_the_resort(auth_client, observe_project, monkeypatch):
    monkeypatch.setattr(edit_views, "start_resort", None)
    refused(edit(auth_client, observe_project, "add", name="New"), "needs_sorting")
    fresh = topic(observe_project, "Fresh", sort_progress=SORTING)
    refused(
        edit(auth_client, observe_project, "hide", topic_ids=ids(fresh)),
        "needs_sorting",
    )
    fresh.refresh_from_db()
    assert fresh.status == TopicStatus.ACTIVE
    assert Topic.objects.count() == 1
    assert not TopicEdit.objects.exists()
    assert not TopicTaxonomyVersion.objects.exists()
    # A plain rename needs no sorting.
    ok(edit(auth_client, observe_project, "rename", topic_ids=ids(fresh), name="Now"))


def test_a_resort_that_fails_to_start_keeps_the_change(
    auth_client, observe_project, monkeypatch
):
    def broken(*args, **kwargs):
        raise RuntimeError("temporal unreachable")

    monkeypatch.setattr(edit_views, "start_resort", broken)
    result = ok(edit(auth_client, observe_project, "add", name="New"))
    assert result["resort"] == "queued"
    assert Topic.objects.filter(id=result["topic_ids"][0]).exists()


@pytest.mark.parametrize(
    "op", ["add", "split", "move_session", "unmerge", "reorder", "mark_handoff", "undo"]
)
def test_a_viewer_cannot_make_the_newer_changes(
    organization, workspace, observe_project, op
):
    body = {**_bodies(observe_project).get(op, {})}
    if op == "unmerge":
        body = {"topic_ids": ids(topic(observe_project, "Merged"))}
    if op == "undo":
        body = {"edit_id": "00000000-0000-0000-0000-000000000001"}
    response = edit(viewer(organization, workspace), observe_project, op, **body)
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSED in str(response.data)
    assert not TopicEdit.objects.exists()


def test_topics_of_another_project_are_not_found(
    auth_client, observe_project, organization, user
):
    theirs = topic(elsewhere(organization, user), "Refunds")
    for op, body in (
        ("split", {"topic_ids": ids(theirs), "parts": [{"name": "A"}, {"name": "B"}]}),
        ("mark_handoff", {"topic_ids": ids(theirs)}),
        ("unmerge", {"topic_ids": ids(theirs)}),
    ):
        response = edit(auth_client, observe_project, op, **body)
        assert response.status_code == status.HTTP_404_NOT_FOUND, (op, response.content)
    theirs.refresh_from_db()
    assert theirs.status == TopicStatus.ACTIVE
    assert not TopicEdit.objects.exists()
