"""Writing the conversation map's positions (map_job).

A layout writes the sample's positions and places the rest of the last 14
days next to them; a rerun on the same data keeps dots near where they were;
placement adds only units read since; old points are retired; a busy lens is
skipped. Rows are updated, never duplicated.
"""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pytest
from django.utils import timezone

from ee.agenthub.topics import map_job
from tracer.tests._topics import live, topic
from tracer.tests.test_topics_map_1_read import assign, fact

pytestmark = pytest.mark.django_db

DIM = 8


def _vector(rng, base: int) -> list[float]:
    vector = np.zeros(DIM)
    vector[base] = 1.0
    vector += rng.normal(0, 0.05, DIM)
    return [float(v) for v in vector / np.linalg.norm(vector)]


def seed(
    project,
    lens,
    topic_row,
    n,
    *,
    prefix,
    days_ago,
    base,
    rng,
    embed_model="hash-v1",
    extra=None,
):
    now = timezone.now()
    made = []
    for i in range(n):
        embeddings = {lens: _vector(rng, base)}
        if extra:
            embeddings.update(extra(rng))
        f = fact(
            project,
            f"{prefix}-{i:03d}",
            now - timedelta(days=days_ago, minutes=i),
            embeddings=embeddings,
            embed_model=embed_model,
        )
        assign(project, lens, f, topic_row)
        made.append(f)
    return made


@pytest.fixture
def observe_project(db, organization, workspace):
    # tracer/tests/conftest.py's fixture does not reach this package.
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    return Project.objects.create(
        name="Map job project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def project(observe_project):
    live(observe_project, embed_model="hash-v1")
    return observe_project


def points(project, lens="want", **filters):
    from tracer.models.topics import TopicMapPoint

    return TopicMapPoint.objects.filter(project=project, lens=lens, **filters)


def test_a_layout_writes_the_sample_and_places_the_rest_of_two_weeks(
    project, monkeypatch
):
    from tracer.models.topics import TopicConfig, TopicMapLayout

    rng = np.random.default_rng(1)
    refunds, delivery = topic(project, "Refunds"), topic(project, "Delivery")
    recent = seed(project, "want", refunds, 20, prefix="a", days_ago=2, base=0, rng=rng)
    recent += seed(
        project, "want", delivery, 20, prefix="b", days_ago=3, base=1, rng=rng
    )
    older = seed(
        project, "want", refunds, 6, prefix="old", days_ago=20, base=0, rng=rng
    )
    monkeypatch.setattr(map_job, "SAMPLE_CAP", 30)

    result = map_job.layout_lens(str(project.id), "want")

    assert result["skipped"] is None
    assert result["points"] == 30
    layout = TopicMapLayout.objects.get(project=project, lens="want")
    assert layout.layout_version == result["layout_version"]
    assert layout.point_count == 30
    assert set(layout.bounds) == {"min", "max"}
    assert points(project, placed=False).count() == 30
    placed = points(project, placed=True)
    assert placed.count() == result["placed"]
    # Only units of the last 14 days are placed; every recent unit has a dot.
    assert {p.fact_id for p in placed}.isdisjoint({f.id for f in older})
    drawn = {p.fact_id for p in points(project)}
    assert {f.id for f in recent} <= drawn
    assert all(p.layout_version == layout.layout_version for p in points(project))
    for p in points(project):
        assert (
            -10.01 <= p.x <= 10.01 and -10.01 <= p.y <= 10.01 and -3.01 <= p.z <= 3.01
        )
    assert TopicConfig.objects.get(project=project).last_layout_at is not None


def test_a_rerun_keeps_dots_near_their_place_and_never_duplicates(project):
    rng = np.random.default_rng(2)
    refunds, delivery = topic(project, "Refunds"), topic(project, "Delivery")
    groups = {
        "a": seed(
            project, "want", refunds, 15, prefix="a", days_ago=2, base=0, rng=rng
        ),
        "b": seed(
            project, "want", delivery, 15, prefix="b", days_ago=2, base=3, rng=rng
        ),
    }

    map_job.layout_lens(str(project.id), "want")
    first = {p.fact_id: (p.id, np.array([p.x, p.y, p.z])) for p in points(project)}
    map_job.layout_lens(str(project.id), "want")
    second = {p.fact_id: (p.id, np.array([p.x, p.y, p.z])) for p in points(project)}

    assert set(first) == set(second)
    assert points(project).count() == 30
    # The same rows were updated in place.
    assert all(first[k][0] == second[k][0] for k in first)
    # Each group stays where it was (the box is 20 wide).
    for facts in groups.values():
        before = np.mean([first[f.id][1] for f in facts], axis=0)
        after = np.mean([second[f.id][1] for f in facts], axis=0)
        assert np.linalg.norm(after - before) < 2.5


def test_readings_from_another_embedding_model_are_left_out(project):
    rng = np.random.default_rng(3)
    refunds = topic(project, "Refunds")
    seed(project, "want", refunds, 12, prefix="a", days_ago=2, base=0, rng=rng)
    other = seed(
        project,
        "want",
        refunds,
        5,
        prefix="x",
        days_ago=2,
        base=0,
        rng=rng,
        embed_model="provider:other",
    )

    map_job.layout_lens(str(project.id), "want")

    drawn = {p.fact_id for p in points(project)}
    assert len(drawn) == 12
    assert drawn.isdisjoint({f.id for f in other})


def test_too_few_readings_are_skipped(project):
    rng = np.random.default_rng(4)
    seed(
        project,
        "want",
        topic(project, "Refunds"),
        5,
        prefix="a",
        days_ago=2,
        base=0,
        rng=rng,
    )
    assert map_job.layout_lens(str(project.id), "want")["skipped"] == "too_few"
    assert not points(project).exists()


def test_feel_is_laid_out_on_its_vector_joined_with_the_want_vector(project):
    from tracer.models.topics import TopicConfig

    rng = np.random.default_rng(5)
    frustrated = topic(project, "Frustrated", lens="feel")
    with_want = seed(
        project,
        "feel",
        frustrated,
        3,
        prefix="f",
        days_ago=2,
        base=0,
        rng=rng,
        extra=lambda r: {"want": _vector(r, 4)},
    )
    without_want = seed(
        project, "feel", frustrated, 2, prefix="g", days_ago=2, base=0, rng=rng
    )
    config = TopicConfig.objects.get(project=project)

    ids, units, matrix = map_job._vectors(
        config, "feel", [f.id for f in with_want + without_want]
    )

    assert len(ids) == 5 and len(units) == 5
    assert matrix.shape == (5, 2 * DIM)
    assert np.allclose(np.linalg.norm(matrix, axis=1), 1.0)
    row = ids.index(without_want[0].id)
    assert np.allclose(matrix[row, DIM:], 0.0)
    row = ids.index(with_want[0].id)
    assert not np.allclose(matrix[row, DIM:], 0.0)


def test_a_held_lock_skips_the_run(project, monkeypatch):
    rng = np.random.default_rng(6)
    seed(
        project,
        "want",
        topic(project, "Refunds"),
        12,
        prefix="a",
        days_ago=2,
        base=0,
        rng=rng,
    )
    monkeypatch.setattr(map_job, "_try_lock", lambda key: False)
    assert map_job.layout_lens(str(project.id), "want")["skipped"] == "busy"
    assert map_job.place_lens(str(project.id), "want")["skipped"] == "busy"
    assert not points(project).exists()


def test_the_lock_key_is_stable_per_project_and_lens():
    assert map_job.lock_key("p", "want") == map_job.lock_key("p", "want")
    assert map_job.lock_key("p", "want") != map_job.lock_key("p", "short")
    assert -(2**63) <= map_job.lock_key("p", "want") < 2**63


def test_placing_adds_only_units_read_since_the_layout(project):
    rng = np.random.default_rng(7)
    refunds = topic(project, "Refunds")
    seed(project, "want", refunds, 15, prefix="a", days_ago=2, base=0, rng=rng)
    layout = map_job.layout_lens(str(project.id), "want")
    before = {p.fact_id: (p.x, p.y, p.z) for p in points(project)}
    fresh = seed(project, "want", refunds, 3, prefix="new", days_ago=0, base=0, rng=rng)

    result = map_job.place_lens(str(project.id), "want")

    assert result["placed"] == 3
    assert result["layout_version"] == layout["layout_version"]
    placed = points(project, placed=True)
    assert {p.fact_id for p in placed} == {f.id for f in fresh}
    after = {p.fact_id: (p.x, p.y, p.z) for p in points(project) if p.fact_id in before}
    assert after == before
    # A second run finds nothing new.
    assert map_job.place_lens(str(project.id), "want")["placed"] == 0


def test_a_unit_removed_while_the_layout_is_worked_out_gets_no_dot(
    project, monkeypatch
):
    from tracer.services.topics import store

    rng = np.random.default_rng(9)
    refunds = topic(project, "Refunds")
    units = seed(project, "want", refunds, 15, prefix="a", days_ago=2, base=0, rng=rng)
    worked_out = map_job.map_layout.layout

    def removed_meanwhile(*args):
        store.tombstone_units(str(project.id), [units[0].unit_id])
        return worked_out(*args)

    monkeypatch.setattr(map_job.map_layout, "layout", removed_meanwhile)

    result = map_job.layout_lens(str(project.id), "want")

    assert result["points"] == 14
    assert {p.fact_id for p in points(project)} == {f.id for f in units[1:]}


def test_points_older_than_30_days_are_retired(project):
    from tracer.models.topics import TopicMapPoint

    rng = np.random.default_rng(8)
    refunds = topic(project, "Refunds")
    seed(project, "want", refunds, 12, prefix="a", days_ago=2, base=0, rng=rng)
    ancient = fact(
        project,
        "ancient",
        timezone.now() - timedelta(days=40),
        embeddings={"want": _vector(rng, 0)},
    )
    stale = TopicMapPoint.objects.create(
        project=project,
        lens="want",
        fact=ancient,
        unit_id="ancient",
        x=0.0,
        y=0.0,
        z=0.0,
        placed=False,
        layout_version="old",
    )

    map_job.layout_lens(str(project.id), "want")

    stale = TopicMapPoint.all_objects.get(id=stale.id)
    assert stale.deleted is True
    assert stale.deleted_at is not None


def test_nothing_is_laid_out_unless_topics_is_live(observe_project):
    from tracer.models.topics import TopicConfig, TopicConfigStatus

    TopicConfig.objects.create(
        project=observe_project, status=TopicConfigStatus.BACKFILLING
    )
    assert map_job.layout_lens(str(observe_project.id), "want")["skipped"] == "off"
    assert map_job.layout_lens(str(observe_project.id), "tone")["skipped"] == "off"
