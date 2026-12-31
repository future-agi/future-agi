from __future__ import annotations

import inspect
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.core.management.base import CommandError
from django.utils import timezone

from model_hub.management.commands import backfill_score_tracer_project as subject
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.writers.deletes import delete_spans
from tracer.tests._tdb_seed import seed_spans


def _score(*, created_at=None):
    return subject._PendingScoreRef(
        score_id="score-1",
        organization_id="org-1",
        workspace_id="workspace-1",
        trace_id="trace-1",
        span_id="span-1",
        created_at=created_at or timezone.now() - timedelta(days=3),
    )


def _span(project_id, trace_id, span_id):
    start = datetime(2026, 12, 1, 9, tzinfo=UTC)
    return {
        "project_id": project_id,
        "trace_id": trace_id,
        "id": span_id,
        "name": "root",
        "observation_type": "llm",
        "status": "OK",
        "start_time": start,
        "end_time": start,
    }


def test_project_lookup_returns_what_the_project_holds_live():
    own, other = str(uuid.uuid4()), str(uuid.uuid4())
    held, gone, foreign = (str(uuid.uuid4()) for _ in range(3))
    seed_spans(
        [
            _span(own, held, f"{held}-span"),
            _span(own, gone, f"{gone}-span"),
            _span(other, foreign, f"{foreign}-span"),
        ]
    )
    delete_spans([(own, gone, f"{gone}-span")])

    asked = [held, gone, foreign]
    matches = subject._read_project_matches(
        own, trace_ids=asked, span_ids=[f"{trace}-span" for trace in asked]
    )
    assert matches == {("trace", held), ("span", f"{held}-span")}


def test_project_lookup_is_one_bounded_read(monkeypatch):
    budgets = []
    start = ReadDeadline.start

    def started(total_ms, *args, **kwargs):
        budgets.append(total_ms)
        return start(total_ms, *args, **kwargs)

    monkeypatch.setattr(ReadDeadline, "start", started)
    subject._read_project_matches(
        str(uuid.uuid4()), trace_ids=("trace-1",), span_ids=("span-1",)
    )
    assert budgets == [subject.SPAN_READ_TIMEOUT_MS]
    assert subject.SPAN_READ_TIMEOUT_MS < 10_000


def test_score_classification_distinguishes_resolvable_ambiguous_and_orphan():
    score = _score()
    cutoff = timezone.now() - timedelta(days=1)
    candidates = ("project-1", "project-2")

    resolved = subject._classify_score(
        score,
        candidate_project_ids=candidates,
        matches={
            ("trace", "trace-1"): {"project-1"},
            ("span", "span-1"): {"project-1"},
        },
        failed_project_ids=set(),
        orphan_before=cutoff,
        full_project_scope=True,
    )
    assert resolved == subject._ScoreClassification("resolvable", "project-1")

    ambiguous = subject._classify_score(
        score,
        candidate_project_ids=candidates,
        matches={
            ("trace", "trace-1"): {"project-1"},
            ("span", "span-1"): {"project-2"},
        },
        failed_project_ids=set(),
        orphan_before=cutoff,
        full_project_scope=True,
    )
    assert ambiguous.status == "ambiguous"

    orphan = subject._classify_score(
        score,
        candidate_project_ids=candidates,
        matches={},
        failed_project_ids=set(),
        orphan_before=cutoff,
        full_project_scope=True,
    )
    assert orphan.status == "verified_orphan"


def test_recent_project_scoped_and_failed_misses_are_never_called_orphans():
    cutoff = timezone.now() - timedelta(days=1)
    recent = _score(created_at=timezone.now())
    old = _score()
    kwargs = {
        "candidate_project_ids": ("project-1", "project-2"),
        "matches": {},
        "orphan_before": cutoff,
    }

    assert (
        subject._classify_score(
            recent,
            failed_project_ids=set(),
            full_project_scope=True,
            **kwargs,
        ).status
        == "recent_miss"
    )
    assert (
        subject._classify_score(
            old,
            failed_project_ids=set(),
            full_project_scope=False,
            **kwargs,
        ).status
        == "unscoped_miss"
    )
    assert (
        subject._classify_score(
            old,
            failed_project_ids={"project-2"},
            full_project_scope=True,
            **kwargs,
        ).status
        == "unreadable"
    )


def test_candidate_projects_are_tenant_scoped():
    projects = (
        subject._ProjectRef("same", "org-1", "workspace-1"),
        subject._ProjectRef("legacy", "org-1", None),
        subject._ProjectRef("other-workspace", "org-1", "workspace-2"),
        subject._ProjectRef("other-org", "org-2", "workspace-1"),
    )

    assert subject._candidate_project_ids(_score(), projects) == ("same", "legacy")


def test_strict_project_failure_raises_before_partial_match_can_be_used(monkeypatch):
    score = _score()
    projects = (
        subject._ProjectRef("project-1", "org-1", "workspace-1"),
        subject._ProjectRef("project-2", "org-1", "workspace-1"),
    )

    def read(project_id, **_kwargs):
        if project_id == "project-2":
            raise TimeoutError("bounded read expired")
        return {("trace", "trace-1")}

    monkeypatch.setattr(subject, "_read_project_matches", read)

    with pytest.raises(subject.ScoreTracerProjectReadError) as exc_info:
        subject._read_batch_matches(
            (score,),
            projects=projects,
            allow_partial=False,
        )
    assert exc_info.value.project_id == "project-2"


def test_allow_partial_marks_whole_candidate_scope_unreadable(monkeypatch):
    score = _score()
    projects = (
        subject._ProjectRef("project-1", "org-1", "workspace-1"),
        subject._ProjectRef("project-2", "org-1", "workspace-1"),
    )

    def read(project_id, **_kwargs):
        if project_id == "project-2":
            raise TimeoutError("bounded read expired")
        return {("trace", "trace-1")}

    monkeypatch.setattr(subject, "_read_project_matches", read)
    matches, failures, candidates = subject._read_batch_matches(
        (score,),
        projects=projects,
        allow_partial=True,
    )

    assert failures == {"project-2"}
    assert matches[("trace", "trace-1")] == {"project-1"}
    classification = subject._classify_score(
        score,
        candidate_project_ids=candidates[score.score_id],
        matches=matches,
        failed_project_ids=failures,
        orphan_before=timezone.now() - timedelta(days=1),
        full_project_scope=True,
    )
    assert classification.status == "unreadable"


def test_gate_rejects_partial_scope_before_running():
    command = subject.Command()
    with pytest.raises(CommandError, match="complete global scan"):
        command.handle(
            gate=True,
            audit_only=True,
            allow_partial=True,
            project_id=None,
            max_scores=None,
            start_after=None,
            dry_run=False,
        )


def test_gate_requires_explicit_read_only_audit_mode():
    command = subject.Command()
    with pytest.raises(CommandError, match="requires --audit-only"):
        command.handle(
            gate=True,
            audit_only=False,
            allow_partial=False,
            project_id=None,
            max_scores=None,
            start_after=None,
            dry_run=False,
        )


def test_gate_fails_when_a_resolvable_null_score_remains(monkeypatch):
    result = {
        "ready": False,
        "resolvable": 1,
        "ambiguous": 0,
        "recent_misses": 0,
        "unreadable": 0,
        "remaining": 1,
        "last_score_id": "score-1",
        "failed_projects": (),
    }
    monkeypatch.setattr(subject, "backfill_tracer_project_ids", lambda **_kw: result)

    with pytest.raises(CommandError, match="readiness gate failed"):
        subject.Command().handle(
            gate=True,
            audit_only=True,
            allow_partial=False,
            project_id=None,
            max_scores=None,
            start_after=None,
            dry_run=False,
            chunk_size=250,
            sleep=0.0,
            orphan_grace_hours=24.0,
        )


def test_original_migration_now_inherits_strict_default_without_rewrite():
    signature = inspect.signature(subject.backfill_tracer_project_ids)
    assert signature.parameters["allow_partial"].default is False
