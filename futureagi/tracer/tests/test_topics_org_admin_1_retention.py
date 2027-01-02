"""Topics data follows its source (CONTRACT §2.2.15).

While plan windows are enforced, retention tombstones the Topics readings
(facts, their topic assignments and map points) of units that started before
the organization's cutoff; otherwise it leaves them as they are. A deleted
session or trace always tombstones its own, under any spelling of its id. The
review quotes and root-cause evidence that cite them are dropped. The
returned counts are unchanged. Without the Topics store nothing else
changes. A failure inside a delete rolls the delete back.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from tracer.models.topics import Topic, TopicReviewItem
from tracer.models.trace_session import TraceSession
from tracer.services import analysis_retention as retention

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def no_external_edges(monkeypatch):
    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", lambda run_id: None)
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", lambda ids: None
    )
    monkeypatch.setattr(
        retention,
        "_session_aliases",
        lambda ids: {value: value for value in retention._uuids(ids)},
    )


@pytest.fixture
def cutoff():
    return timezone.now() - timedelta(days=30)


@pytest.fixture
def plan_windows(monkeypatch):
    monkeypatch.setattr(retention, "_plan_windows_enforced", lambda: True)


def _fact(project, unit_id, started_at, *, unit="sessions", attrs=None):
    from tracer.models.topics import TopicSessionFact

    return TopicSessionFact.objects.create(
        project=project,
        unit=unit,
        unit_id=unit_id,
        user_id="",
        started_at=started_at,
        last_seen_at=started_at,
        summary="Asked for a refund",
        lens_readings={},
        outcome="unresolved",
        failure_present=True,
        signals={},
        no_tool=False,
        silent_failure=False,
        quotes=[{"quote": "where is my money", "turn": 1}],
        metrics={},
        attrs=attrs or {},
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        read_at=started_at,
    )


def _assign_and_place(project, fact):
    from tracer.models.topics import (
        TopicAssignment,
        TopicMapPoint,
        TopicReadingVerdict,
    )

    TopicReadingVerdict.objects.create(
        project=project,
        lens="want",
        fact=fact,
        verdict="right",
        read_at=fact.read_at,
    )
    TopicAssignment.objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=fact.unit_id,
        started_at=fact.started_at,
        topic=None,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    TopicMapPoint.objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=fact.unit_id,
        x=0.0,
        y=0.0,
        z=0.0,
        placed=False,
        layout_version="v1",
    )


def _deleted(model, **filters) -> list[bool]:
    return list(model._base_manager.filter(**filters).values_list("deleted", flat=True))


def _live_config(project):
    from tracer.tests._topics import live

    return live(project)


# ─── Retention ───────────────────────────────────────────────────────────────
def test_retention_leaves_readings_as_they_are_by_default(observe_project, cutoff):
    """A window nobody chose must not empty a reading: its words, its place
    and the quotes citing it stay."""
    from tracer.models.topics import TopicAssignment, TopicMapPoint, TopicSessionFact

    _live_config(observe_project)
    old = _fact(observe_project, str(uuid.uuid4()), cutoff - timedelta(days=2))
    _assign_and_place(observe_project, old)
    quotes = [{"quote": "old words", "session_id": old.unit_id}]
    evidence = [{"quote": "old words", "unit_id": old.unit_id}]
    item = TopicReviewItem.objects.create(
        project=observe_project, lens="want", proposed_name="Refunds", quotes=quotes
    )
    cause = Topic.objects.create(
        project=observe_project,
        lens="want",
        name="Refund status",
        root_cause={"text": "Refunds look done", "evidence": evidence},
    )

    retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )

    kept = TopicSessionFact._base_manager.get(pk=old.pk)
    assert (kept.deleted, kept.deleted_at) == (False, None)
    assert kept.summary == "Asked for a refund"
    assert kept.quotes == [{"quote": "where is my money", "turn": 1}]
    assert _deleted(TopicAssignment, fact_id=old.pk) == [False]
    assert _deleted(TopicMapPoint, fact_id=old.pk) == [False]
    item.refresh_from_db()
    cause.refresh_from_db()
    assert item.quotes == quotes
    assert cause.root_cause["evidence"] == evidence


@pytest.mark.parametrize("enforced", [True, False, None])
def test_plan_windows_are_enforced_only_when_billing_says_so(monkeypatch, enforced):
    """``None`` is a build whose billing package is absent."""
    import sys

    billing = None
    if enforced is not None:
        billing = SimpleNamespace(plan_windows_enforced=lambda: enforced)
    monkeypatch.setitem(sys.modules, "ee.usage.services.retention_policy", billing)
    assert retention._plan_windows_enforced() is bool(enforced)


def test_retention_tombstones_old_readings_and_keeps_new_ones(
    observe_project, cutoff, plan_windows
):
    from tracer.models.topics import (
        TopicAssignment,
        TopicMapPoint,
        TopicReadingVerdict,
        TopicSessionFact,
    )

    _live_config(observe_project)
    old = _fact(observe_project, str(uuid.uuid4()), cutoff - timedelta(days=2))
    new = _fact(observe_project, str(uuid.uuid4()), cutoff + timedelta(days=2))
    _assign_and_place(observe_project, old)
    _assign_and_place(observe_project, new)

    counts = retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )

    assert counts == {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}
    assert _deleted(TopicSessionFact, pk=old.pk) == [True]
    assert _deleted(TopicSessionFact, pk=new.pk) == [False]
    assert _deleted(TopicAssignment, fact_id=old.pk) == [True]
    assert _deleted(TopicAssignment, fact_id=new.pk) == [False]
    assert _deleted(TopicMapPoint, fact_id=old.pk) == [True]
    assert _deleted(TopicMapPoint, fact_id=new.pk) == [False]
    # What people said of an old reading is not kept in any form.
    said = TopicReadingVerdict.objects.values_list("fact_id", flat=True)
    assert list(said) == [new.pk]


def test_retention_drops_quotes_and_evidence_of_expired_units(
    observe_project, cutoff, plan_windows
):
    _live_config(observe_project)
    old_id, new_id = str(uuid.uuid4()), str(uuid.uuid4())
    _fact(observe_project, old_id, cutoff - timedelta(days=2))
    _fact(observe_project, new_id, cutoff + timedelta(days=2))
    item = TopicReviewItem.objects.create(
        project=observe_project,
        lens="want",
        proposed_name="Price match",
        quotes=[
            {"quote": "old words", "session_id": uuid.UUID(old_id).hex},
            {"quote": "new words", "session_id": new_id},
        ],
    )
    cause = Topic.objects.create(
        project=observe_project,
        lens="want",
        name="Refund status",
        root_cause={
            "text": "Refunds look done while pending",
            "evidence": [
                {"quote": "old words", "unit_id": old_id},
                {"quote": "new words", "unit_id": new_id},
            ],
            "fix": None,
            "as_of": "2026-12-01T00:00:00Z",
        },
    )

    retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )

    item.refresh_from_db()
    cause.refresh_from_db()
    assert item.quotes == [{"quote": "new words", "session_id": new_id}]
    assert cause.root_cause["evidence"] == [{"quote": "new words", "unit_id": new_id}]
    assert cause.root_cause["text"] == "Refunds look done while pending"


# ─── A deleted source ────────────────────────────────────────────────────────
def test_a_deleted_session_tombstones_its_readings_under_any_spelling(observe_project):
    from tracer.models.topics import TopicSessionFact

    _live_config(observe_project)
    now = timezone.now()
    session_id = uuid.uuid4()
    trace_id = uuid.uuid4()
    other = uuid.uuid4()
    by_hex = _fact(observe_project, session_id.hex, now)
    by_dashes = _fact(observe_project, str(session_id), now - timedelta(hours=1))
    by_trace = _fact(observe_project, str(trace_id), now, unit="traces")
    by_call_session = _fact(
        observe_project,
        str(uuid.uuid4()),
        now,
        unit="traces",
        attrs={"session_id": str(session_id)},
    )
    untouched = _fact(observe_project, str(other), now)

    counts = retention.retire_analysis_sources(
        project_id=observe_project.id,
        trace_ids=[str(trace_id)],
        session_ids=[str(session_id)],
    )

    assert counts == {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}
    for fact in (by_hex, by_dashes, by_trace, by_call_session):
        assert _deleted(TopicSessionFact, pk=fact.pk) == [True]
    assert _deleted(TopicSessionFact, pk=untouched.pk) == [False]


def test_without_the_topics_store_nothing_else_changes(
    observe_project, cutoff, monkeypatch, plan_windows
):
    from tracer.models.topics import TopicSessionFact

    _live_config(observe_project)
    old = _fact(observe_project, str(uuid.uuid4()), cutoff - timedelta(days=2))
    monkeypatch.setattr(retention, "_topic_store", lambda: None)

    counts = retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )
    retired = retention.retire_analysis_sources(
        project_id=observe_project.id, session_ids=[old.unit_id]
    )

    assert counts == {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}
    assert retired == {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}
    assert _deleted(TopicSessionFact, pk=old.pk) == [False]


def test_the_store_import_failing_reads_as_no_store(monkeypatch):
    import sys

    import tracer.services.topics as topics_package

    monkeypatch.delattr(topics_package, "store", raising=False)
    monkeypatch.setitem(sys.modules, "tracer.services.topics.store", None)
    assert retention._topic_store() is None


def test_a_topics_failure_rolls_the_session_delete_back(observe_project, monkeypatch):
    from tracer.services.topics import store
    from tracer.views.trace_session import _soft_delete_trace_session_tree

    _live_config(observe_project)
    session = TraceSession.objects.create(project=observe_project)

    def broken(project_id, unit_ids):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(store, "tombstone_units", broken)
    with pytest.raises(RuntimeError):
        _soft_delete_trace_session_tree([session])

    assert _deleted(TraceSession, pk=session.pk) == [False]
