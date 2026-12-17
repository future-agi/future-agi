"""Splitting a topic, sorting, undoing the split and sorting again leaves
the lens exactly as it was (the QA voice project lost every call this way).

The lens here has no centroids, as a lens sorted before centroids were kept
(the demo and QA projects). The split and its undo go through the edits API;
each queued re-sort runs ``run_resort`` on the real store. Only the
nearest-centroid search, the embedding thresholds and the text seed's sample
are stubbed.
"""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

import numpy as np
import pytest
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
    facts = TopicSessionFact.no_workspace_objects.bulk_create(
        [
            TopicSessionFact(
                project=project,
                unit="sessions",
                unit_id=f"{prefix}{i}",
                embeddings={"want": list(vector)},
                embed_model="m1",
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


def test_split_then_undo_puts_every_session_back(
    auth_client, observe_project, resorts
):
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
    for row in Topic.objects.filter(project=observe_project, lens="want"):
        progress = row.sort_progress or {}
        assert not progress.get("started_at") or progress.get("finished_at"), row
