"""Adding a topic, sorting, undoing the add and sorting again leaves the lens
exactly as it was: every session in the topic it came from, with its
subtopic and with who placed it.

The map's "split" and a named lasso selection both add a topic seeded by
the selected sessions. QA added two that way on a lens with no centroids
(the demo and QA seeds), undid each, and both source topics went to 0
sessions: their sessions stayed with the removed topics and read as Other.

Each add and undo goes through the edits API; each queued re-sort runs
``run_resort`` on the real store, with only the nearest-centroid search,
the embedding thresholds and the text seed's sample stubbed.
"""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

import numpy as np
import pytest
from django.utils import timezone
from rest_framework import status

from tfc.temporal.topics import resort
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicCentroid,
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
# Between X and Y, nearer Y.
MID = [0.6, 0.8, 0.0]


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


EMBED = SimpleNamespace(ASSIGN_MIN_SIM={"*": 0.55})


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    monkeypatch.setattr(
        resort, "_ee_modules", lambda: (SimpleNamespace(nearest=_nearest), EMBED)
    )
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


def _base(project):
    live(project, embed_model="m1")
    TopicTaxonomyVersion.objects.create(
        project=project, lens="want", version=1, source="setup"
    )


def _sorted(
    project, topic_row, vector, count, prefix, sub=None, by="centroid", distance=0.25
):
    """``count`` sessions of ``topic_row`` (None is Other) and ``sub``."""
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
                distance=distance,
                assigned_by=by,
                taxonomy_version=1,
            )
            for fact in facts
        ]
    )


def _centroid(project, topic_row, vector):
    TopicCentroid.objects.create(
        project=project,
        lens="want",
        taxonomy_version=1,
        topic=topic_row,
        vector=list(vector),
        member_count=0,
        embed_model="m1",
        frozen_at=timezone.now(),
    )


def _where(project):
    """{unit id: (topic id, sub-topic id, placed by, distance)} for every live
    assignment of the lens."""
    return {
        row.unit_id: (
            str(row.topic_id) if row.topic_id else None,
            str(row.sub_topic_id) if row.sub_topic_id else None,
            row.assigned_by,
            row.distance,
        )
        for row in TopicAssignment.no_workspace_objects.filter(
            project=project, lens="want", deleted=False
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


def _add(client, project, resorts, name, unit_ids):
    added = _post(client, project, "add", name=name, unit_ids=unit_ids)
    _resort(project, resorts.calls[-1])
    return added


def _undo(client, project, resorts, added):
    _post(client, project, "undo", edit_id=added["edit_id"])
    _resort(project, resorts.calls[-1])


def _nothing_sorting(project):
    for row in Topic.objects.filter(project=project, lens="want"):
        progress = row.sort_progress or {}
        assert not progress.get("started_at") or progress.get("finished_at"), row


@pytest.fixture
def coding(observe_project):
    """The QA coding agent's lens: topics with subtopics and no centroids."""
    _base(observe_project)
    failing = topic(observe_project, "Fix a failing test")
    flaky = topic(observe_project, "Flaky test", parent=failing)
    snapshot = topic(observe_project, "Snapshot out of date", parent=failing)
    explain = topic(observe_project, "Explain this code")
    slow = topic(observe_project, "Why is this slow", parent=explain)
    _sorted(observe_project, failing, X, 4, "flaky-", sub=flaky)
    _sorted(observe_project, failing, X, 3, "snap-", sub=snapshot)
    _sorted(observe_project, explain, Y, 4, "slow-", sub=slow)
    _sorted(observe_project, None, Z, 2, "other-")
    return SimpleNamespace(
        project=observe_project, failing=failing, explain=explain, slow=slow
    )


def test_a_map_split_then_a_lasso_each_undone_puts_every_session_back(
    auth_client, coding, resorts
):
    """QA's steps: split a topic from the map, undo it; name a lasso
    selection as a topic, undo it. Both sources keep every session."""
    project = coding.project
    before = _where(project)

    split = _add(
        auth_client,
        project,
        resorts,
        "Fix a failing test: said tests pass without running them",
        ["flaky-0", "flaky-1"],
    )
    # The new topic took the sessions it was seeded by.
    assert _where(project)["flaky-0"][0] == split["topic_ids"][0]
    _undo(auth_client, project, resorts, split)
    assert _where(project) == before

    lasso = _add(auth_client, project, resorts, "QA r2 map topic", ["slow-0", "slow-1"])
    assert _where(project)["slow-0"][0] == lasso["topic_ids"][0]
    _undo(auth_client, project, resorts, lasso)

    assert _where(project) == before
    counts = Counter(topic_id for topic_id, *_ in _where(project).values())
    assert counts[str(coding.failing.id)] == 7
    assert counts[str(coding.explain.id)] == 4
    assert counts[None] == 2
    for row in Topic.objects.filter(id__in=[*split["topic_ids"], *lasso["topic_ids"]]):
        assert row.status == TopicStatus.HIDDEN
        assert "took" not in (row.origin_ref or {})
    _nothing_sorting(project)


def test_two_adds_undone_newest_first_put_every_session_back(
    auth_client, coding, resorts
):
    project = coding.project
    before = _where(project)
    split = _add(auth_client, project, resorts, "Said tests pass", ["flaky-0"])
    lasso = _add(auth_client, project, resorts, "Slow code", ["slow-0", "slow-1"])

    _undo(auth_client, project, resorts, lasso)
    _undo(auth_client, project, resorts, split)

    assert _where(project) == before
    _nothing_sorting(project)


def test_two_adds_undone_oldest_first_put_every_session_back(
    auth_client, coding, resorts
):
    project = coding.project
    before = _where(project)
    split = _add(auth_client, project, resorts, "Said tests pass", ["flaky-0"])
    lasso = _add(auth_client, project, resorts, "Slow code", ["slow-0", "slow-1"])

    _undo(auth_client, project, resorts, split)
    _undo(auth_client, project, resorts, lasso)

    assert _where(project) == before


def test_an_add_on_a_lens_with_centroids_gives_back_to_the_source_not_the_nearest(
    auth_client, observe_project, resorts
):
    """With centroids, the add takes only the sessions nearer to it than to
    their own topic. Undone, they go back to that topic, even where another
    topic is nearer to them, and a person's own placement stays theirs."""
    _base(observe_project)
    cancel = topic(observe_project, "Cancel subscription")
    billing = topic(observe_project, "Billing")
    _centroid(observe_project, cancel, X)
    _centroid(observe_project, billing, Y)
    # Each session's distance is the one sorting reads against its topic.
    _sorted(observe_project, cancel, X, 3, "cancel-", distance=0.0)
    _sorted(observe_project, cancel, MID, 3, "mid-", distance=0.4)
    # A person put this one in Cancel subscription before the add.
    _sorted(observe_project, cancel, MID, 1, "placed-", by="human")
    _sorted(observe_project, billing, Y, 2, "bill-", distance=0.0)
    before = _where(observe_project)

    added = _add(
        auth_client,
        observe_project,
        resorts,
        "Cancel after a price rise",
        ["mid-0", "placed-0"],
    )
    after = _where(observe_project)
    made = added["topic_ids"][0]
    assert {unit for unit, row in after.items() if row[0] == made} == {
        "mid-0",
        "mid-1",
        "mid-2",
        "placed-0",
    }

    _undo(auth_client, observe_project, resorts, added)

    assert _where(observe_project) == before


def test_removing_a_topic_still_sorting_gives_its_sessions_back(
    auth_client, coding, resorts
):
    """Hiding an added topic while it sorts removes it: its sessions go back
    to the topics they came from."""
    project = coding.project
    before = _where(project)
    added = _post(
        auth_client, project, "add", name="Said tests pass", unit_ids=["flaky-0"]
    )
    _post(auth_client, project, "hide", topic_ids=added["topic_ids"])
    _resort(project, resorts.calls[-1])

    assert _where(project) == before


def test_an_undo_landing_mid_pass_puts_every_session_back(
    auth_client, coding, resorts, monkeypatch
):
    """Undo sits in the add's toast, so it often lands while the add's
    sorting runs (its re-sort joins the running one): what the running pass
    places afterwards goes back too."""
    project = coding.project
    before = _where(project)
    added = _post(
        auth_client,
        project,
        "add",
        name="Said tests pass",
        unit_ids=["flaky-0", "flaky-1"],
    )
    undone = []

    def nearest(vectors, centroids, min_sim):
        if not undone:
            undone.append(_post(auth_client, project, "undo", edit_id=added["edit_id"]))
        return _nearest(vectors, centroids, min_sim)

    monkeypatch.setattr(
        resort, "_ee_modules", lambda: (SimpleNamespace(nearest=nearest), EMBED)
    )

    _resort(project, resorts.calls[0])

    assert undone
    assert _where(project) == before
    row = Topic.objects.get(id=added["topic_ids"][0])
    assert row.status == TopicStatus.HIDDEN
    assert "took" not in (row.origin_ref or {})
    _nothing_sorting(project)


def test_a_session_removed_during_a_pass_is_not_sorted_again(
    auth_client, coding, resorts, monkeypatch
):
    """The pass sorts the sessions it loaded when it began: one deleted since
    gets no place, and no topic counts it."""
    from tracer.services.topics import store

    project = coding.project
    lens_facts = resort._lens_facts

    def removed_meanwhile(*args):
        loaded = lens_facts(*args)
        store.tombstone_units(str(project.id), ["flaky-1", "snap-0"])
        return loaded

    monkeypatch.setattr(resort, "_lens_facts", removed_meanwhile)

    _add(auth_client, project, resorts, "Said tests pass", ["flaky-0"])

    placed = _where(project)
    assert "flaky-0" in placed
    assert not {"flaky-1", "snap-0"} & set(placed)
    held = Counter(topic_id for topic_id, *_ in placed.values() if topic_id)
    counted = TopicCentroid.objects.filter(project=project, member_count__gt=0)
    assert counted.exists()
    for row in counted:
        assert row.member_count == held[str(row.topic_id)]


def test_the_note_names_at_most_max_noted_sessions(monkeypatch):
    """Topic rows are read whole, so the note stays small."""
    from tracer.services.topics import store

    monkeypatch.setattr(store, "MAX_NOTED", 2)
    moves = {f"u{i}": (None, None, "centroid", None) for i in range(3)}
    ref = store.note_took({"seed": {}}, moves, timezone.now())
    noted = [unit for group in ref["took"]["from"] for unit in group["units"]]
    assert noted == ["u0", "u1"]
    assert ref["seed"] == {}


def test_a_full_note_takes_no_more_so_the_undo_stays_exact(
    auth_client, coding, resorts, monkeypatch
):
    """An added topic whose note is full takes nothing more: it is under-
    filled, and undoing it still puts every session back."""
    from tracer.services.topics import store

    monkeypatch.setattr(store, "MAX_NOTED", 3)
    project = coding.project
    before = _where(project)

    added = _add(auth_client, project, resorts, "Said tests pass", ["flaky-0"])
    made = added["topic_ids"][0]
    held = [unit for unit, row in _where(project).items() if row[0] == made]
    assert len(held) == 3

    _undo(auth_client, project, resorts, added)
    assert _where(project) == before


def test_the_topic_page_leaves_the_note_out(auth_client, coding, resorts):
    """The note serves the undo only: the topic's read never carries it."""
    from tracer.services.topics import topic_detail

    added = _add(auth_client, coding.project, resorts, "Said tests pass", ["flaky-0"])
    row = Topic.objects.get(id=added["topic_ids"][0])
    assert "took" in row.origin_ref
    shown = topic_detail._bare_row(row)["origin_ref"]
    assert "took" not in shown
    assert shown["seed"] == {"unit_ids": ["flaky-0"]}


def test_an_add_of_sessions_not_yet_sorted_leaves_them_unsorted_when_undone(
    auth_client, coding, resorts
):
    """A selected session with no place in the lens yet gets none back."""
    project = coding.project
    fact = TopicSessionFact.no_workspace_objects.create(
        project=project,
        unit="sessions",
        unit_id="new-0",
        embeddings={"want": list(Z)},
        embed_model="m1",
    )
    before = _where(project)
    assert fact.unit_id not in before

    added = _add(auth_client, project, resorts, "Brand new", ["new-0"])
    assert _where(project)["new-0"][0] == added["topic_ids"][0]
    _undo(auth_client, project, resorts, added)

    assert _where(project) == before
