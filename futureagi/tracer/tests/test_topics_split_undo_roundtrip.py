"""Splitting a topic, sorting, undoing the split and sorting again leaves
the lens exactly as it was (the QA voice project lost every call this way).

The lens here has no centroids, as a lens sorted before centroids were kept
(the demo and QA projects). The split and its undo go through the edits API;
each queued re-sort runs ``run_resort`` on the real store. Only the
nearest-centroid search, the embedding thresholds and the text seed's sample
are stubbed, except in the last case, which splits a topic of the demo seed's
own rows with the real ones.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from django.utils import timezone
from rest_framework import status

from tfc.temporal.topics import resort
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicSessionFact,
    TopicStatus,
    TopicTaxonomyVersion,
)
from tracer.services.topics import add_preview
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_topics_customize_2_edits import Resorts
from tracer.views.topics import edits as edit_views

pytestmark = pytest.mark.django_db

EDITS = "/tracer/topics/edits/"
X, Y, Z = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]
# The real ones, before the fixture below stubs them.
REAL_EE_MODULES = resort._ee_modules
REAL_LENS_SAMPLE = add_preview.lens_sample


def _nearest(vectors, centroids, min_sim):
    if not centroids:
        return [(None, None)] * len(vectors)
    matrix = np.asarray([row.vector for row in centroids], dtype=float)
    matrix = matrix / np.linalg.norm(matrix, axis=1, keepdims=True)
    found = []
    for vector in np.asarray(vectors, dtype=float):
        sims = matrix @ vector
        best = int(np.argmax(sims))
        topic_id = str(centroids[best].topic_id) if sims[best] >= min_sim else None
        found.append((topic_id, 1 - float(sims[best])))
    return found


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    nearest = SimpleNamespace(nearest=_nearest)
    embed = SimpleNamespace(ASSIGN_MIN_SIM={"*": 0.55})
    monkeypatch.setattr(resort, "_ee_modules", lambda: (nearest, embed))
    # Words alone can't be compared with these sessions: no text seeds.
    monkeypatch.setattr(
        add_preview,
        "lens_sample",
        lambda *args, **kwargs: add_preview.Sample(embed_model="hash-v1"),
    )
    return settings


@pytest.fixture
def resorts(monkeypatch):
    calls = Resorts()
    monkeypatch.setattr(edit_views, "start_resort", calls)
    return calls


def _sorted(project, topic_row, vector, count, prefix, sub=None):
    """``count`` sessions of ``topic_row`` (and ``sub``); with no ``vector``
    they have none, as most of the demo's sessions."""
    facts = TopicSessionFact.no_workspace_objects.bulk_create(
        [
            TopicSessionFact(
                project=project,
                unit="sessions",
                unit_id=f"{prefix}{i}",
                embeddings={"want": list(vector)} if vector else {},
                embed_model="m1" if vector else "",
            )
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
                sub_topic=sub,
                assigned_by="centroid",
                taxonomy_version=1,
            )
            for fact in facts
        ]
    )


def _where(project):
    """{unit id: (topic id, sub-topic id)} for every assignment of the lens."""
    return {
        row.unit_id: (
            str(row.topic_id) if row.topic_id else None,
            str(row.sub_topic_id) if row.sub_topic_id else None,
        )
        for row in TopicAssignment.no_workspace_objects.filter(
            project=project, lens="want"
        )
    }


def _post(client, project, op, **body):
    response = client.post(
        EDITS,
        {"project_id": str(project.id), "lens": "want", "op": op, **body},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def _resort(project, call):
    return resort.run_resort(
        str(project.id), "want", topic_ids=call["topic_ids"], edit_id=call["edit_id"]
    )


def test_split_then_undo_puts_every_session_back(auth_client, observe_project, resorts):
    live(observe_project, embed_model="m1")
    TopicTaxonomyVersion.objects.create(
        project=observe_project, lens="want", version=1, source="setup"
    )
    refunds = topic(observe_project, "Refund status")
    late = topic(observe_project, "Late refund", parent=refunds)
    lost = topic(observe_project, "Lost refund", parent=refunds)
    orders = topic(observe_project, "Orders")
    _sorted(observe_project, refunds, Y, 3, "late-", sub=late)
    _sorted(observe_project, refunds, Z, 2, "lost-", sub=lost)
    # A refund near neither part.
    _sorted(observe_project, refunds, X, 1, "misc-")
    # Another topic's sessions right next to a part: never taken by it.
    _sorted(observe_project, orders, Y, 2, "order-")
    before = _where(observe_project)

    split = _post(
        auth_client,
        observe_project,
        "split",
        topic_ids=[str(refunds.id)],
        parts=[{"name": "Late refund"}, {"name": "Lost refund"}],
    )
    _resort(observe_project, resorts.calls[-1])

    after_split = _where(observe_project)
    late_part, lost_part = split["topic_ids"]
    counts = Counter(topic_id for topic_id, _ in after_split.values())
    assert counts[late_part] == 3
    assert counts[lost_part] == 2
    assert counts[str(orders.id)] == 2
    # The refund near no part stays with Refund status, hidden once the parts
    # finished: it reads as Other.
    assert after_split["misc-0"][0] == str(refunds.id)
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.HIDDEN
    assert refunds.sort_progress["finished_at"]
    for part in Topic.objects.filter(id__in=split["topic_ids"]):
        assert part.sort_progress["finished_at"]

    _post(auth_client, observe_project, "undo", edit_id=split["edit_id"])
    _resort(observe_project, resorts.calls[-1])

    assert _where(observe_project) == before
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.ACTIVE
    # Nothing reads as sorting afterwards.
    _nothing_sorting(observe_project)


def _nothing_sorting(project):
    for row in Topic.objects.filter(project=project, lens="want"):
        progress = row.sort_progress or {}
        assert not progress.get("started_at") or progress.get("finished_at"), row


def _base(project):
    live(project, embed_model="m1")
    TopicTaxonomyVersion.objects.create(
        project=project, lens="want", version=1, source="setup"
    )


def test_parts_from_subtopics_take_their_sessions_without_vectors(
    auth_client, observe_project, resorts
):
    """The demo has vectors for a sample of its sessions only: a part made
    from a subtopic still takes every session of that subtopic, and the undo
    puts each back."""
    _base(observe_project)
    refunds = topic(observe_project, "Refund status")
    late = topic(observe_project, "Late refund", parent=refunds)
    lost = topic(observe_project, "Lost refund", parent=refunds)
    orders = topic(observe_project, "Orders")
    _sorted(observe_project, refunds, None, 4, "late-", sub=late)
    _sorted(observe_project, refunds, None, 3, "lost-", sub=lost)
    _sorted(observe_project, refunds, None, 2, "misc-")
    _sorted(observe_project, orders, None, 2, "order-")
    before = _where(observe_project)

    split = _post(
        auth_client,
        observe_project,
        "split",
        topic_ids=[str(refunds.id)],
        parts=[{"name": "Late refund"}, {"name": "Lost refund"}],
    )
    assert _resort(observe_project, resorts.calls[-1]) == {"moved": 7}

    after = _where(observe_project)
    late_part, lost_part = split["topic_ids"]
    for unit_id, (topic_id, sub_id) in before.items():
        if unit_id.startswith("late-"):
            assert after[unit_id] == (late_part, sub_id)
        elif unit_id.startswith("lost-"):
            assert after[unit_id] == (lost_part, sub_id)
        else:
            assert after[unit_id] == (topic_id, sub_id)
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.HIDDEN
    _nothing_sorting(observe_project)

    _post(auth_client, observe_project, "undo", edit_id=split["edit_id"])
    _resort(observe_project, resorts.calls[-1])

    assert _where(observe_project) == before
    _nothing_sorting(observe_project)


def test_an_undo_landing_mid_pass_puts_every_session_back(
    auth_client, observe_project, resorts, monkeypatch
):
    """Undo sits in the split's toast, so it often lands while the split's
    sorting runs (its re-sort joins the running one). The running pass stops
    at the next batch, the next pass gives back what it placed meanwhile,
    and the restored topic is never hidden."""
    _base(observe_project)
    refunds = topic(observe_project, "Refund status")
    orders = topic(observe_project, "Orders")
    _sorted(observe_project, refunds, Y, 3, "late-")
    _sorted(observe_project, refunds, Z, 2, "lost-")
    _sorted(observe_project, orders, Y, 2, "order-")
    before = _where(observe_project)
    split = _post(
        auth_client,
        observe_project,
        "split",
        topic_ids=[str(refunds.id)],
        parts=[
            {"name": "Late", "unit_ids": ["late-0"]},
            {"name": "Lost", "unit_ids": ["lost-0"]},
        ],
    )
    undone = []

    def nearest(vectors, centroids, min_sim):
        if not undone:
            undone.append(
                _post(auth_client, observe_project, "undo", edit_id=split["edit_id"])
            )
        return _nearest(vectors, centroids, min_sim)

    embed = SimpleNamespace(ASSIGN_MIN_SIM={"*": 0.55})
    monkeypatch.setattr(
        resort, "_ee_modules", lambda: (SimpleNamespace(nearest=nearest), embed)
    )

    _resort(observe_project, resorts.calls[0])

    assert undone
    assert _where(observe_project) == before
    refunds.refresh_from_db()
    assert refunds.status == TopicStatus.ACTIVE
    assert "split_into" not in refunds.origin_ref
    _nothing_sorting(observe_project)


def test_a_split_and_its_undo_on_the_demo_seed(
    auth_client, organization, workspace, resorts, monkeypatch
):
    """QA split a topic of the seeded demo and every topic of the lens read 0
    and "Sorting" for good. On the seed's own rows (no centroids, vectors for
    a sample of sessions, subtopics on the assignments) with the real
    nearest-centroid search and thresholds: the split moves exactly the
    split topic's subtopic sessions of the last 30 days into its parts,
    every other session stays where it was, only the parts and the split
    topic sort, and the undo puts every session back."""
    from tracer.tests.test_seed_insights_demo import _project, _run

    monkeypatch.setattr(resort, "_ee_modules", REAL_EE_MODULES)
    monkeypatch.setattr(add_preview, "lens_sample", REAL_LENS_SAMPLE)
    # The demo's words can't be embedded the way its sessions were.
    monkeypatch.setattr(resort._Seeds, "_text", lambda self, row: None)
    _run(organization, workspace, scale=0.02, map_units=400)
    project = _project(organization, workspace)
    now = timezone.now()
    start = now - timedelta(days=resort.WINDOW_DAYS)

    rows = list(
        TopicAssignment.no_workspace_objects.filter(project=project, lens="want")
    )
    held = Counter(str(row.topic_id) for row in rows if row.topic_id)
    subs = {
        str(row.id): row
        for row in Topic.objects.filter(
            project=project, lens="want", parent__isnull=False
        )
    }
    children: dict[str, list] = {}
    for sub in subs.values():
        children.setdefault(str(sub.parent_id), []).append(sub)
    source = max(
        (
            row
            for row in Topic.objects.filter(
                project=project, lens="want", parent__isnull=True, status="active"
            )
            if len(children.get(str(row.id), [])) >= 2
        ),
        key=lambda row: held[str(row.id)],
    )
    parts = sorted(children[str(source.id)], key=lambda sub: sub.name)[:6]
    before = _where(project)
    stamps = {row.unit_id: row.started_at for row in rows}

    split = _post(
        auth_client,
        project,
        "split",
        topic_ids=[str(source.id)],
        parts=[{"name": sub.name, "unit_ids": []} for sub in parts],
    )
    call = resorts.calls[-1]
    result = resort.run_resort(
        str(project.id),
        "want",
        topic_ids=call["topic_ids"],
        edit_id=call["edit_id"],
        now=now,
    )

    made = dict(zip([str(sub.id) for sub in parts], split["topic_ids"], strict=True))
    expected = {}
    for unit_id, (topic_id, sub_id) in before.items():
        moves = (
            topic_id == str(source.id)
            and sub_id in made
            and stamps[unit_id] >= start
        )
        expected[unit_id] = (made[sub_id], sub_id) if moves else (topic_id, sub_id)
    after = _where(project)
    assert after == expected
    moved = sum(1 for unit_id in before if after[unit_id] != before[unit_id])
    assert result == {"moved": moved}
    counts = Counter(topic_id for topic_id, _ in after.values())
    for part_id in made.values():
        assert counts[part_id] > 0
    assert sum(counts[part_id] for part_id in made.values()) + counts[
        str(source.id)
    ] == held[str(source.id)]
    for row in Topic.objects.filter(project=project, lens="want"):
        progress = row.sort_progress or {}
        if str(row.id) in made.values():
            assert progress["finished_at"] and not progress.get("error"), row
        elif row.id != source.id:
            assert not progress, row
    source.refresh_from_db()
    assert source.status == TopicStatus.HIDDEN

    _post(auth_client, project, "undo", edit_id=split["edit_id"])
    call = resorts.calls[-1]
    resort.run_resort(
        str(project.id),
        "want",
        topic_ids=call["topic_ids"],
        edit_id=call["edit_id"],
        now=now,
    )

    assert _where(project) == before
    source.refresh_from_db()
    assert source.status == TopicStatus.ACTIVE
    _nothing_sorting(project)
