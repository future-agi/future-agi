"""Source-retention cleanup uses real PG rows; only external edges are faked."""

import json
import sys
import uuid
from datetime import timedelta
from types import ModuleType, SimpleNamespace
from unittest import mock

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.services import analysis_retention as retention
from tracer.tests.test_insights_api import insight_enabled as insight_enabled
from tracer.tests.test_why_explanations import services as services

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


@pytest.fixture
def cutoff():
    return timezone.now() - timedelta(days=30)


@pytest.fixture(autouse=True)
def no_external_evidence(monkeypatch):
    forgotten = []
    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", forgotten.append)
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", lambda ids: None
    )
    # Only the remote remap metadata is replaced, not PG deletion decisions.
    monkeypatch.setattr(
        retention,
        "_session_aliases",
        lambda ids: {value: value for value in retention._uuids(ids)},
    )
    return forgotten


def report(
    project,
    stamp,
    *,
    config=None,
    status="completed",
    unit="sessions",
    legacy=False,
    taxonomy=None,
):
    config = config or InsightConfig.objects.create(
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        name="Failures",
        question="What failed?",
        lens="failures",
        unit=unit,
    )
    run = InsightRun.objects.create(
        config=config,
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        unit=unit,
        status=status,
        source_created_at=None if legacy else stamp,
        settings={"taxonomy": taxonomy} if taxonomy else {},
        result={"summary": {"quote": "private source text"}},
        progress={"recent": ["private source text"]},
    )
    row = InsightUnit.objects.create(
        run=run,
        unit_id=str(uuid.uuid4()),
        time=stamp,
        status="done",
        content="private source text",
        excerpt="private source",
        summary="private summary",
        lens_answer="The requested cancellation was ignored.",
    )
    return config, run, row


def instant(project, stamp, *, unit="traces", row_id=None):
    task = EvalTask.objects.create(
        project=project,
        name="Instant eval · question",
        filters={},
        sampling_rate=100,
        run_type=RunType.HISTORICAL,
        row_type=unit,
        status=EvalTaskStatus.RUNNING,
    )
    run = InstantEvalRun.objects.create(
        eval_task=task,
        project=project,
        organization=project.organization,
        unit=unit,
        row_type=unit,
        rows_requested=1,
        population=1,
        questions=1,
    )
    row = InstantEvalRow.objects.create(
        task=task,
        row_id=row_id or str(uuid.uuid4()),
        unit=unit,
        time=stamp,
        source_created_at=stamp,
        excerpt="private excerpt",
    )
    InstantEvalAnswer.objects.create(
        task=task, row=row, config_id=uuid.uuid4(), label="private result", time=stamp
    )
    return task, run, row


def expired(run):
    run.refresh_from_db()
    assert run.deleted is True
    assert run.status == "failed"
    assert run.result == run.settings == {}
    assert "recent" not in run.progress
    # Soft delete only (cos-1202-ee-retention-soft-delete): units stay behind
    # the deleted run and are never removed.


def test_retention_uses_source_time_and_preserves_other_orgs_and_newer_runs(
    observe_project, cutoff, django_capture_on_commit_callbacks, no_external_evidence
):
    _, old, _ = report(observe_project, cutoff - timedelta(seconds=1))
    _, fresh, _ = report(observe_project, cutoff)
    org = Organization.objects.create(name="Other retention org")
    project = Project.objects.create(
        name="Other project",
        organization=org,
        trace_type="observe",
        model_type=observe_project.model_type,
    )
    _, other, _ = report(project, cutoff - timedelta(days=10))
    task, run, _ = instant(observe_project, cutoff - timedelta(seconds=1))
    fresh_task, _, _ = instant(observe_project, cutoff)
    with django_capture_on_commit_callbacks(execute=True):
        result = retention.expire_analysis_data(
            organization_id=observe_project.organization_id, cutoff=cutoff
        )
    assert result == {"instant_eval_runs": 1, "insight_runs": 1, "why_explanations": 0}
    expired(old)
    assert (
        InsightRun._base_manager.filter(
            id__in=[fresh.id, other.id], deleted=False
        ).count()
        == 2
    )
    run.refresh_from_db()
    assert run.cancelled_at is not None and run.answers_version == 1
    assert EvalTask._base_manager.get(id=task.id).deleted
    # Soft delete only: the expired task's rows and answers stay.
    assert InstantEvalRow.objects.filter(task=task).count() == 1
    assert InstantEvalAnswer.objects.filter(task=task).count() == 1
    assert not EvalTask._base_manager.get(id=fresh_task.id).deleted
    assert InstantEvalRow.objects.filter(task=fresh_task).count() == 1
    assert no_external_evidence == [str(old.id)]
    assert retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    ) == {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}


def test_unlimited_retention_preserves_all_copies(observe_project, cutoff):
    _, run, _ = report(observe_project, cutoff - timedelta(days=100))
    task, _, _ = instant(observe_project, None)
    assert retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=None
    ) == {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}
    assert InsightRun.objects.filter(pk=run.pk).exists()
    assert InstantEvalRow.objects.filter(task=task).exists()


def test_legacy_user_provenance_is_oldest_not_displayed_latest(observe_project, cutoff):
    _, old, old_unit = report(
        observe_project, cutoff + timedelta(days=10), legacy=True, unit="users"
    )
    old_unit.metrics = {"source_created_at": (cutoff - timedelta(days=1)).isoformat()}
    old_unit.save(update_fields=["metrics"])
    _, fresh, fresh_unit = report(
        observe_project, cutoff + timedelta(days=10), legacy=True, unit="users"
    )
    fresh_unit.metrics = {"source_created_at": (cutoff + timedelta(days=1)).isoformat()}
    fresh_unit.save(update_fields=["metrics"])
    retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )
    expired(old)
    fresh.refresh_from_db()
    assert fresh.source_created_at == cutoff + timedelta(days=1)
    fresh_unit.refresh_from_db()
    assert fresh_unit.time == cutoff + timedelta(days=10)


def test_finite_policy_retires_unknown_legacy_payload_but_not_empty_pending_run(
    observe_project, cutoff
):
    config, unknown, _ = report(observe_project, None, legacy=True)
    pending = InsightRun.objects.create(
        config=config,
        project=observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        unit="sessions",
    )
    InsightUnit.objects.create(run=pending, unit_id="pending-without-source-yet")
    retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )
    expired(unknown)
    pending.refresh_from_db()
    assert not pending.deleted and pending.status == "pending"


def test_deleted_report_payload_is_purged_too(observe_project, cutoff):
    _, run, _ = report(observe_project, cutoff - timedelta(days=1))
    InsightRun._base_manager.filter(pk=run.pk).update(deleted=True)
    retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )
    expired(run)


def test_retired_legacy_run_is_not_retired_again(
    observe_project, cutoff, django_capture_on_commit_callbacks, no_external_evidence
):
    _, run, unit = report(
        observe_project, cutoff + timedelta(days=10), legacy=True, unit="users"
    )
    unit.metrics = {"source_created_at": (cutoff - timedelta(days=1)).isoformat()}
    unit.save(update_fields=["metrics"])
    with django_capture_on_commit_callbacks(execute=True):
        assert retention.expire_analysis_data(
            organization_id=observe_project.organization_id, cutoff=cutoff
        ) == {"instant_eval_runs": 0, "insight_runs": 1, "why_explanations": 0}
    expired(run)
    deleted_at = run.deleted_at
    # The kept units of a deleted run no longer select it for the backfill.
    with django_capture_on_commit_callbacks(execute=True):
        assert retention.expire_analysis_data(
            organization_id=observe_project.organization_id, cutoff=cutoff
        ) == {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}
    run.refresh_from_db()
    assert run.deleted_at == deleted_at
    assert InsightUnit.objects.filter(run=run).count() == 1
    assert no_external_evidence == [str(run.id)]


def test_span_copy_retirement_skips_already_deleted_tasks(
    observe_project, cutoff, monkeypatch, django_capture_on_commit_callbacks
):
    paused = []
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", paused.extend
    )
    task, run, _ = instant(
        observe_project, cutoff + timedelta(days=1), unit="spans", row_id="span-1"
    )
    sources = [("span-1", uuid.uuid4())]
    with django_capture_on_commit_callbacks(execute=True):
        retention.retire_instant_tasks_for_spans(observe_project, sources)
    assert paused == [str(task.id)]
    task = EvalTask._base_manager.get(pk=task.id)
    run.refresh_from_db()
    assert task.deleted and run.cancelled_at is not None
    first = (task.deleted_at, run.cancelled_at, run.answers_version)
    # A repeat delete of the same spans leaves the retired task untouched.
    with django_capture_on_commit_callbacks(execute=True):
        retention.retire_instant_tasks_for_spans(observe_project, sources)
    task = EvalTask._base_manager.get(pk=task.id)
    run.refresh_from_db()
    assert (task.deleted_at, run.cancelled_at, run.answers_version) == first
    assert paused == [str(task.id)]
    assert InstantEvalRow.objects.filter(task=task).count() == 1


def run_again(origin, previous, *, arrived, stored=None):
    """A later run of ``origin``'s report as the pipeline saves it: sorted into
    the origin's categories, compared with ``previous``, and with the oldest
    date of them all."""
    taxonomy = {"source_run_id": str(origin.id), "subs": [{"name": "Refunds"}]}
    _, run, unit = report(
        origin.project,
        stored or origin.source_created_at,
        config=origin.config,
        taxonomy=taxonomy,
    )
    unit.metrics = {"source_created_at": arrived.isoformat()}
    unit.save(update_fields=["metrics"])
    run.result = {
        "summary": {"quote": "words of its own"},
        "categories": [{"name": "Refunds"}],
        "changes": {
            "previous_run_id": str(previous.id),
            "metrics": [{"previous": 0.5}],
        },
    }
    run.save(update_fields=["result"])
    return run


def expire(project, cutoff):
    return retention.expire_analysis_data(
        organization_id=project.organization_id, cutoff=cutoff
    )["insight_runs"]


def test_a_later_run_goes_by_the_text_it_read_itself(observe_project, cutoff):
    config, origin, _ = report(observe_project, cutoff - timedelta(days=9))
    config.taxonomy = {
        "source_run_id": str(origin.id),
        "subs": [{"name": "Refunds"}],
    }
    config.save(update_fields=["taxonomy"])
    second = run_again(origin, origin, arrived=cutoff - timedelta(days=1))
    third = run_again(origin, second, arrived=cutoff + timedelta(days=8))
    fourth = run_again(origin, third, arrived=cutoff + timedelta(days=15))
    _, independent, _ = report(
        observe_project, cutoff + timedelta(days=3), config=config
    )

    assert expire(observe_project, cutoff) == 2

    expired(origin)
    expired(second)
    for run, arrived in ((third, 8), (fourth, 15)):
        run.refresh_from_db()
        assert (run.deleted, run.status) == (False, "completed")
        assert run.result["summary"] == {"quote": "words of its own"}
        assert run.result["categories"] == [{"name": "Refunds"}]
        assert run.source_created_at == cutoff + timedelta(days=arrived)
    # The numbers of the second run are gone with it; the third one is still there.
    assert "changes" not in third.result
    assert fourth.result["changes"]["previous_run_id"] == str(third.id)
    assert InsightRun.objects.filter(id=independent.id).exists()
    # The next run finds new categories.
    config.refresh_from_db()
    assert config.taxonomy == {}
    assert expire(observe_project, cutoff) == 0


def test_a_comparison_goes_with_the_run_it_names_whatever_the_dates_say(
    observe_project, cutoff
):
    """As after a night that broke off between the two, or in later nights,
    when the later run has its own date already."""
    _, origin, _ = report(observe_project, cutoff - timedelta(days=1))
    later = run_again(
        origin,
        origin,
        arrived=cutoff + timedelta(days=5),
        stored=cutoff + timedelta(days=5),
    )
    retention._retire_insight(origin.id, observe_project.organization_id)

    assert expire(observe_project, cutoff) == 0

    later.refresh_from_db()
    assert not later.deleted
    assert later.result == {
        "summary": {"quote": "words of its own"},
        "categories": [{"name": "Refunds"}],
    }


def test_a_later_run_with_text_of_unknown_age_goes_by_the_date_it_took_over(
    observe_project, cutoff
):
    _, origin, _ = report(observe_project, cutoff - timedelta(days=1))
    later = run_again(origin, origin, arrived=cutoff + timedelta(days=5))
    InsightUnit.objects.create(run=later, unit_id="skipped", status="skipped")
    unknown = run_again(origin, origin, arrived=cutoff + timedelta(days=5))
    InsightUnit.objects.create(run=unknown, unit_id="undated", content="old words")

    assert expire(observe_project, cutoff) == 2

    expired(unknown)
    later.refresh_from_db()
    assert not later.deleted


@pytest.mark.parametrize("night_before", [False, True])
@pytest.mark.parametrize("unit", ["traces", "sessions"])
def test_a_deleted_source_takes_every_run_that_copied_from_it(
    observe_project, cutoff, unit, night_before
):
    """Also when retention took the run that had read it and left the younger ones:
    these were sorted into its categories."""
    _, origin, read = report(observe_project, cutoff - timedelta(days=9), unit=unit)
    second = run_again(origin, origin, arrived=cutoff + timedelta(days=1))
    third = run_again(origin, second, arrived=cutoff + timedelta(days=5))
    _, unrelated, _ = report(observe_project, cutoff + timedelta(days=2), unit=unit)
    if night_before:
        assert expire(observe_project, cutoff) == 1
        for run in (second, third):
            run.refresh_from_db()
            assert not run.deleted

    ids = {"traces": "trace_ids", "sessions": "session_ids"}[unit]
    deleted = {"project_id": observe_project.id, ids: [read.unit_id]}
    taken = retention.retire_analysis_sources(**deleted)["insight_runs"]

    assert taken == (2 if night_before else 3)
    for run in (origin, second, third):
        expired(run)
    unrelated.refresh_from_db()
    assert not unrelated.deleted
    assert retention.retire_analysis_sources(**deleted)["insight_runs"] == 0


@pytest.mark.parametrize("night_before", [False, True])
def test_a_deleted_source_takes_the_run_that_was_compared_with_its_reader(
    observe_project, cutoff, night_before
):
    """The comparison goes in the night, but the summary may name its numbers."""
    _, origin, _ = report(observe_project, cutoff + timedelta(days=1), unit="traces")
    _, reader, read = report(observe_project, cutoff - timedelta(days=1), unit="traces")
    later = run_again(origin, reader, arrived=cutoff + timedelta(days=5))
    if night_before:
        assert expire(observe_project, cutoff) == 1
        later.refresh_from_db()
        assert not later.deleted and "changes" not in later.result

    retention.retire_analysis_sources(
        project_id=observe_project.id, trace_ids=[read.unit_id]
    )

    expired(later)
    origin.refresh_from_db()
    assert not origin.deleted


@pytest.mark.parametrize("unit", ["sessions", "traces"])
def test_a_delete_finished_later_takes_what_was_written_from_a_reader_that_is_gone(
    observe_project, cutoff, unit
):
    """A delete that could not ask ClickHouse for the session's other ids is
    finished by a retry, and by then retention may have taken the run that had
    read one of them. The younger run goes for what that one had read, though
    it was made since the delete itself."""
    session_id = str(uuid.uuid4())
    _, reader, read = report(observe_project, cutoff - timedelta(days=9), unit=unit)
    InsightUnit.objects.filter(pk=read.pk).update(
        metrics={"source_session_ids": [session_id]}
    )
    later = run_again(reader, reader, arrived=cutoff + timedelta(days=5))
    assert expire(observe_project, cutoff) == 1

    def finish(deleted_at, *, whole):
        return retention.retire_session_copies(
            project_id=observe_project.id,
            session_ids=[session_id],
            whole=whole,
            cutoff=deleted_at,
            fenced_at=deleted_at,
        )["insight_runs"]

    # A reader made since the delete had read what is left of the session.
    assert finish(reader.created_at - timedelta(seconds=1), whole=True) == 0
    if unit == "traces":
        # What was read trace by trace goes only with the whole session.
        assert finish(reader.created_at, whole=False) == 0
    later.refresh_from_db()
    assert not later.deleted

    assert finish(reader.created_at, whole=unit == "traces") == 1

    expired(later)
    assert finish(reader.created_at, whole=True) == 0


def test_the_count_is_what_the_job_then_takes(observe_project, cutoff, monkeypatch):
    """One selection for both, so the number that is read before the deletion is
    turned on is the number that goes."""
    from tracer.models.topics import TopicReviewItem
    from tracer.models.why import WhyExplanation
    from tracer.tests.test_topics_org_admin_1_retention import _fact, _live_config

    monkeypatch.setattr(retention, "_plan_windows_enforced", lambda: True)

    old, young = cutoff - timedelta(days=3), cutoff + timedelta(days=3)
    _, origin, _ = report(observe_project, old)
    run_again(origin, origin, arrived=young)
    _, deleted, _ = report(observe_project, old + timedelta(days=1))
    InsightRun._base_manager.filter(pk=deleted.pk).update(deleted=True)
    report(observe_project, None, legacy=True)
    report(observe_project, young)
    instant(observe_project, old)
    instant(observe_project, young)
    explanation(observe_project, (str(uuid.uuid4()), uuid.uuid4().hex), old)
    explanation(observe_project, (str(uuid.uuid4()), uuid.uuid4().hex), young)
    _live_config(observe_project)
    old_id, young_id = str(uuid.uuid4()), str(uuid.uuid4())
    _fact(observe_project, old_id, old)
    _fact(observe_project, young_id, young)
    for unit_id in (old_id, young_id):
        TopicReviewItem.objects.create(
            project=observe_project,
            lens="want",
            proposed_name=f"Price match {unit_id}",
            quotes=[{"quote": "words", "session_id": unit_id}],
        )

    def stored():
        return [
            list(model._base_manager.order_by("pk").values())
            for model in (InsightRun, EvalTask, TopicReviewItem, WhyExplanation)
        ]

    def count():
        return retention.count_expired_analysis(
            organization_id=observe_project.organization_id, cutoff=cutoff
        )

    before = stored()
    counted = count()
    assert stored() == before
    assert counted == {
        "insight_reports": (2, old),
        "insight_reports_no_date": (1, None),
        "insight_comparisons": (1, None),
        "change_explanations": (1, old),
        "topic_facts": (1, old),
        "topic_quotes": (1, None),
        "instant_evals": (1, old),
    }

    result = retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )

    assert result == {"instant_eval_runs": 1, "insight_runs": 3, "why_explanations": 1}
    after = stored()
    changed = [
        sum(row != then for row, then in zip(rows, thens, strict=True))
        for rows, thens in zip(before, after, strict=True)
    ]
    # Three reports are gone, and the one that is run again lost its comparison.
    assert changed == [4, 1, 1, 1]
    assert {rows for rows, _oldest in count().values()} == {0}


def test_units_readback_refuses_after_source_retention(
    auth_client, observe_project, insight_enabled, cutoff
):
    _, run, _ = report(observe_project, cutoff - timedelta(days=1))
    url = f"/tracer/insights/runs/{run.id}/units/?include_content=true&limit=1"
    before = auth_client.get(url)
    assert before.status_code == 200
    assert before.json()["result"]["units"][0]["content"] == "private source text"
    retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )
    after = auth_client.get(url)
    assert after.status_code == 404
    assert "private source" not in after.content.decode()


def test_prepare_cannot_restore_content_after_source_deletion(
    observe_project, monkeypatch, cutoff
):
    from ee.agenthub.insights import pipeline
    from ee.agenthub.insights.units import UnitText

    _, run, row = report(observe_project, cutoff + timedelta(days=1), status="pending")
    monkeypatch.setattr(pipeline, "check_setup", lambda: None)

    def load(*args, **kwargs):
        retention.retire_insight_runs([run.id], organization_id=run.organization_id)
        return {
            row.unit_id: UnitText(
                unit_id=row.unit_id, content="stale late content", time=timezone.now()
            )
        }

    monkeypatch.setattr(pipeline, "load_units", load)
    with pytest.raises(pipeline.InsightRunNotRunning):
        pipeline.prepare(str(run.id))
    expired(run)


def test_saved_read_and_final_taxonomy_cannot_resurrect_deleted_content(
    observe_project, cutoff
):
    from ee.agenthub.insights import pipeline
    from ee.agenthub.insights.llm import Spend

    config, run, row = report(
        observe_project, cutoff + timedelta(days=1), status="running"
    )
    retention.retire_insight_runs([run.id], organization_id=run.organization_id)
    row.summary = "late private summary"
    assert pipeline._save_read(run.id, [row], Spend()) is False
    run.status = "completed"
    pipeline._settle_written(
        run, {"tops": [{"name": "late private taxonomy"}], "subs": []}
    )
    config.refresh_from_db()
    assert config.taxonomy == {}
    expired(run)


def test_organise_cannot_save_after_cleanup_during_model_work(
    observe_project, monkeypatch, cutoff
):
    from ee.agenthub.insights import pipeline

    _, run, _ = report(observe_project, cutoff + timedelta(days=1), status="running")

    def organise(*args):
        retention.retire_insight_runs([run.id], organization_id=run.organization_id)
        return [{"id": "top", "name": "private"}], [], {}, {}, {}

    monkeypatch.setattr(pipeline, "_organise", organise)
    with pytest.raises(pipeline.InsightRunNotRunning):
        pipeline.organise(str(run.id))
    expired(run)


def test_instant_rows_and_answers_cannot_return_after_retirement(
    observe_project, cutoff
):
    from tracer.services.instant_eval_answers import record_answer, record_answers
    from tracer.services.instant_eval_rows import write_rows

    task, _, row = instant(observe_project, cutoff - timedelta(days=1), unit="sessions")
    entry = EvalLogger.objects.create(
        eval_task_id=str(task.id),
        target_type="session",
        trace_session_id=uuid.UUID(row.row_id),
        status="completed",
    )
    retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )
    facets = {
        row.row_id: {
            "time": timezone.now(),
            "end_user_id": None,
            "user_label": "",
            "model": "",
            "turns": 1,
            "duration_ms": 10,
            "error": False,
            "excerpt": "late private text",
            "trace_id": None,
        }
    }
    assert write_rows(task.id, "sessions", [(row.row_id, 0)], facets) == 0
    assert record_answer(entry.id) == 0
    assert record_answers(task.id, [entry.id]) == 0
    # Soft delete only: the original row and answer stay, and nothing new was
    # written behind the deleted task.
    assert EvalTask._base_manager.get(pk=task.id).deleted
    assert InstantEvalRow.objects.filter(task=task).count() == 1
    assert not InstantEvalRow.objects.filter(
        task=task, excerpt="late private text"
    ).exists()
    assert InstantEvalAnswer.objects.filter(task=task).count() == 1


def test_materialization_rejects_expired_source_not_fresh_run_timestamp(
    observe_project, monkeypatch, cutoff
):
    from tracer.services.instant_eval_rows import write_rows

    task, _, row = instant(observe_project, cutoff + timedelta(days=1), unit="sessions")
    monkeypatch.setattr(
        "tfc.ee_gates.trace_retention_cutoff", lambda *args, **kwargs: cutoff
    )
    facets = {
        "late": {
            "time": timezone.now(),
            "source_created_at": cutoff - timedelta(days=1),
        }
    }
    assert write_rows(task.id, "sessions", [("late", 0)], facets) == 0
    # Soft delete only: the earlier row stays; the late one is never written.
    assert not InstantEvalRow.objects.filter(task=task, row_id="late").exists()
    assert InstantEvalRow.objects.filter(task=task).count() == 1
    assert EvalTask._base_manager.get(pk=task.id).deleted


def test_source_deletion_matches_current_provenance_and_preserves_unrelated_runs(
    observe_project, cutoff
):
    trace_id = str(uuid.uuid4())
    _, related, row = report(observe_project, cutoff + timedelta(days=1), unit="users")
    row.metrics = {"source_trace_ids": [trace_id], "source_session_ids": []}
    row.save(update_fields=["metrics"])
    _, unrelated, unit = report(
        observe_project, cutoff + timedelta(days=1), unit="users"
    )
    unit.metrics = {"source_trace_ids": [str(uuid.uuid4())], "source_session_ids": []}
    unit.save(update_fields=["metrics"])
    retention.retire_analysis_sources(
        project_id=observe_project.id, trace_ids=[trace_id]
    )
    expired(related)
    assert InsightRun.objects.filter(id=unrelated.id).exists()


def test_pg_trace_delete_retires_materialized_trace_and_session_copies(
    observe_project, cutoff
):
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession
    from tracer.views.trace import _soft_delete_trace_tree

    session = TraceSession.objects.create(project=observe_project)
    trace = Trace.objects.create(project=observe_project, session=session)
    _, run, row = report(observe_project, cutoff + timedelta(days=1))
    row.unit_id = str(session.id)
    row.save(update_fields=["unit_id"])
    task, _, _ = instant(
        observe_project, cutoff + timedelta(days=1), row_id=str(trace.id)
    )
    _soft_delete_trace_tree([trace])
    expired(run)
    # Soft delete only: the task is retired (marked deleted) and its row stays.
    assert EvalTask._base_manager.get(pk=task.id).deleted
    assert InstantEvalRow.objects.filter(task=task).count() == 1


def test_ch_only_session_delete_retires_copies_without_a_pg_source(
    observe_project, monkeypatch, cutoff
):
    from tracer.views import trace_session as view

    session_id = str(uuid.uuid4())
    _, run, row = report(observe_project, cutoff + timedelta(days=1))
    row.unit_id = session_id
    row.save(update_fields=["unit_id"])
    fake = mock.Mock()
    monkeypatch.setattr(
        view,
        "_resolve_ch_session_fields",
        lambda *args: {
            "project_id": str(observe_project.id),
            "external_session_id": "customer-session",
            "first_seen": timezone.now(),
        },
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.curated_writer._get_client", lambda: fake
    )
    target = view.TraceSessionView()
    target.kwargs = {"pk": session_id}
    response = target._destroy_ch_only_session(SimpleNamespace())
    assert response.status_code == 204
    fake.insert.assert_called_once()
    expired(run)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("traces_expire", [True, False])
def test_cloud_scheduler_uses_trace_entitlement_not_report_creation_time(
    observe_project, monkeypatch, cutoff, settings, traces_expire
):
    # The Cloud scheduler lives in the private ee/cloud tree, which fork CI
    # does not check out; this test runs wherever that tree exists.
    cloud_retention = pytest.importorskip(
        "ee.cloud.tasks.retention",
        reason="the Cloud retention scheduler ships in the private ee/cloud tree",
    )

    settings.RETENTION_SOFT_DELETE_TRACES_AND_EVAL_LOGS = traces_expire
    _, run, _ = report(observe_project, cutoff - timedelta(days=1))
    task, _, _ = instant(observe_project, timezone.now())
    old_task = None
    if not traces_expire:
        old_task, _, _ = instant(observe_project, cutoff - timedelta(days=1))
    monkeypatch.setattr(
        cloud_retention.Entitlements,
        "get_retention_days",
        lambda org, kind, **kwargs: 30 if kind == "traces" else -1,
    )
    monkeypatch.setattr(cloud_retention, "_get_model", lambda path: None)
    # Elsewhere the days of a plan that nobody chose delete nothing.
    monkeypatch.setattr("tfc.retention_switch.runs_cloud", lambda: True)
    from tfc.temporal.schedules.retention import soft_delete_expired_data_activity

    # A report stays until a person has turned the deletion on.
    for switch in (None, False):
        settings.RETENTION_DELETES_DATA = switch
        waiting = soft_delete_expired_data_activity()
        assert "analysis_insight_runs" not in waiting.get(
            str(observe_project.organization_id), {}
        )
        run.refresh_from_db()
        assert not run.deleted and run.result

    settings.RETENTION_DELETES_DATA = True
    # Exercise the live compatibility alias and activity's numeric aggregation.
    result = soft_delete_expired_data_activity()
    task.refresh_from_db()
    assert task.deleted is False
    if not traces_expire:
        # The job leaves traces in place, and Billing says so: what was made
        # from them stays too, with its content.
        assert sum(sum(counts.values()) for counts in result.values()) == 0
        old_task.refresh_from_db()
        run.refresh_from_db()
        assert old_task.deleted is False
        assert run.deleted is False
        assert run.result == {"summary": {"quote": "private source text"}}
        return
    assert result[str(observe_project.organization_id)]["analysis_insight_runs"] == 1
    assert sum(sum(counts.values()) for counts in result.values()) == 1
    expired(run)


def _cloud_job_leaves(monkeypatch, *data_types):
    """The Cloud retention job, which this checkout may not hold, with the data
    types whose window it applies to nothing."""
    names = ("ee.cloud", "ee.cloud.tasks", "ee.cloud.tasks.retention")
    for name in names:
        module = ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    sys.modules[names[-1]].unenforced_data_types = lambda: frozenset(data_types)


@pytest.mark.parametrize("kept", [True, False])
def test_a_run_over_old_traces_lasts_where_the_traces_do(
    observe_project, monkeypatch, cutoff, kept
):
    from tfc.capabilities import service
    from tfc.licensing.types import DeploymentLocation
    from tracer.services.instant_eval_rows import write_rows

    monkeypatch.setattr(
        service, "get_deployment_location", lambda: DeploymentLocation.CLOUD
    )
    _cloud_job_leaves(monkeypatch, *(["traces"] if kept else []))
    monkeypatch.setattr(
        "ee.usage.services.entitlements.Entitlements.get_retention_days",
        lambda *_a, **_kw: 30,
    )
    task, _, _ = instant(observe_project, timezone.now(), unit="traces")
    old = cutoff - timedelta(days=1)
    facets = {
        "old": {
            "time": old,
            "source_created_at": old,
            "end_user_id": None,
            "user_label": "",
            "model": "",
            "turns": 1,
            "duration_ms": 5,
            "error": False,
            "excerpt": "what the user asked",
        }
    }

    write_rows(task.id, "traces", [("old", 1)], facets)

    assert EvalTask._base_manager.get(pk=task.id).deleted is not kept
    stored = InstantEvalRow.objects.filter(task=task, row_id="old")
    assert stored.exists() is kept
    if kept:
        retention.require_retained_source(observe_project.organization_id, old)
    else:
        with pytest.raises(retention.AnalysisSourceExpired):
            retention.require_retained_source(observe_project.organization_id, old)


def test_policy_boundary_preserves_self_hosted_and_fails_closed_on_cloud_error(
    monkeypatch,
):
    from tfc.capabilities import service
    from tfc.ee_gates import trace_retention_cutoff
    from tfc.licensing.types import DeploymentLocation

    _cloud_job_leaves(monkeypatch, "eval_results")

    monkeypatch.setattr(
        service, "get_deployment_location", lambda: DeploymentLocation.SELF_HOSTED
    )
    with mock.patch(
        "ee.usage.services.entitlements.Entitlements.get_retention_days",
        side_effect=RuntimeError("policy unavailable"),
    ) as get:
        assert trace_retention_cutoff("org") is None
        get.assert_not_called()
        monkeypatch.setattr(
            service, "get_deployment_location", lambda: DeploymentLocation.CLOUD
        )
        with pytest.raises(RuntimeError, match="Data retention could not be checked"):
            trace_retention_cutoff("org")


@pytest.mark.parametrize("unit", ["traces", "sessions", "users"])
@pytest.mark.parametrize("read_steps", [True, False])
def test_child_arrival_precedes_root_even_when_v2_reads_no_steps(
    observe_project, monkeypatch, cutoff, unit, read_steps
):
    from ee.agenthub.insights import units
    from ee.agenthub.insights.tests import seeded_support as seed

    reader = seed.FakeReader({"session": seed.SESSIONS["sess_refund_failed"][1]})
    for root in reader.roots:
        root.created_at = cutoff + timedelta(days=1)
    for step in reader.steps:
        step["created_at"] = cutoff - timedelta(days=1)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    monkeypatch.setattr(units, "_user_labels", lambda ids: {})
    root = reader.roots[0]
    ids = {
        "traces": [root.trace_id],
        "sessions": ["session"],
        "users": [root.end_user_id],
    }[unit]
    loaded = units.load_units(unit, str(observe_project.id), ids, read_steps=read_steps)
    assert loaded
    assert all(
        text.source_created_at == cutoff - timedelta(days=1) for text in loaded.values()
    )
    if not read_steps:
        assert reader.asked == []


def test_arrival_clock_does_not_expire_recently_imported_old_events(
    observe_project, cutoff
):
    _, run, row = report(observe_project, cutoff + timedelta(days=1))
    task, _, instant_row = instant(observe_project, cutoff + timedelta(days=1))
    InsightUnit.objects.filter(pk=row.pk).update(time=cutoff - timedelta(days=400))
    InstantEvalRow.objects.filter(pk=instant_row.pk).update(
        time=cutoff - timedelta(days=400)
    )
    assert retention.expire_analysis_data(
        organization_id=run.organization_id, cutoff=cutoff
    ) == {"instant_eval_runs": 0, "insight_runs": 0, "why_explanations": 0}
    assert InstantEvalRow.objects.filter(task=task).exists()
    assert InsightRun.objects.filter(pk=run.pk).exists()


def test_stale_progress_cannot_restore_recent_summaries(observe_project, cutoff):
    from ee.agenthub.insights import pipeline

    _, run, _ = report(observe_project, cutoff, status="running")
    retention.retire_insight_runs([run.id], organization_id=run.organization_id)
    with pytest.raises(pipeline.InsightRunNotRunning):
        pipeline.set_progress(run, "summarising", 1, 1)
    expired(run)


def test_generation_fences_first_insight_write_under_outer_transaction(
    observe_project, monkeypatch, cutoff
):
    from django.db import transaction

    from ee.agenthub.insights import pipeline
    from ee.agenthub.insights.units import UnitText

    _, run, row = report(observe_project, cutoff + timedelta(days=1), status="pending")
    InsightUnit.objects.filter(pk=row.pk).update(
        content="", excerpt="", summary="", lens_answer=""
    )
    monkeypatch.setattr(pipeline, "check_setup", lambda: None)

    def load(*args, **kwargs):
        retention.retire_analysis_sources(
            project_id=run.project_id, trace_ids=[uuid.uuid4()]
        )
        return {
            row.unit_id: UnitText(
                unit_id=row.unit_id,
                content="late text",
                source_created_at=timezone.now(),
            )
        }

    monkeypatch.setattr(pipeline, "load_units", load)
    with transaction.atomic():
        with pytest.raises(pipeline.InsightRunNotRunning):
            pipeline.prepare(str(run.id))
    expired(run)


def test_deleted_pg_markers_filter_new_read_of_stale_ch_roots(observe_project):
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSessionOverlay

    trace = Trace.objects.create(project=observe_project, deleted=True)
    session_id = uuid.uuid4()
    TraceSessionOverlay._base_manager.create(
        project_id=observe_project.id, trace_session_id=session_id, deleted=True
    )
    gone_trace = SimpleNamespace(trace_id=trace.id.hex, trace_session_id=None)
    gone_session = SimpleNamespace(
        trace_id=uuid.uuid4(), trace_session_id=session_id.hex
    )
    alive = SimpleNamespace(trace_id=uuid.uuid4(), trace_session_id=uuid.uuid4())
    assert retention.retained_spans(
        observe_project.id, [gone_trace, gone_session, alive]
    ) == [alive]


def test_marker_lookup_skips_only_absent_legacy_tables(observe_project, monkeypatch):
    from tracer.models.trace_session import TraceSessionOverlay

    session_id = uuid.uuid4()
    TraceSessionOverlay._base_manager.create(
        project_id=observe_project.id, trace_session_id=session_id, deleted=True
    )
    real_cursor = retention.connection.cursor

    def cursor():
        actual = real_cursor()
        original, execute = actual.fetchone, actual.execute
        guarding = [False]

        def run(sql, params=None):
            guarding[0] = "to_regclass" in sql
            return execute(sql, params)

        def fetch():
            value = original()
            return (None, None, value[2]) if guarding[0] else value

        actual.execute, actual.fetchone = run, fetch
        return actual

    monkeypatch.setattr(retention.connection, "cursor", cursor)
    traces, sessions = retention.deleted_source_ids(
        observe_project.id, [uuid.uuid4()], [session_id]
    )
    assert traces == set() and str(session_id) in sessions


def test_ch_failed_delete_keeps_empty_marker_and_blocks_edit(
    observe_project, monkeypatch, cutoff
):
    from django.http import Http404

    from tracer.models.trace_session import TraceSessionOverlay
    from tracer.views import trace_session as view

    session_id = uuid.uuid4()
    marker = TraceSessionOverlay._base_manager.create(
        project_id=observe_project.id,
        trace_session_id=session_id,
        display_name="private rename",
        bookmarked=True,
    )
    _, run, row = report(observe_project, cutoff + timedelta(days=1))
    InsightUnit.objects.filter(pk=row.pk).update(unit_id=str(session_id))
    real_resolver = view._resolve_ch_session_fields
    monkeypatch.setattr(
        view,
        "_resolve_ch_session_fields",
        lambda *args: {"project_id": str(observe_project.id)},
    )
    fake = mock.Mock()
    fake.insert.side_effect = RuntimeError("synthetic CH outage")
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.curated_writer._get_client", lambda: fake
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.curated_writer._reset_client", lambda: None
    )
    target = view.TraceSessionView()
    target.kwargs = {"pk": str(session_id)}
    assert target._destroy_ch_only_session(SimpleNamespace()).status_code == 204
    marker.refresh_from_db()
    assert marker.deleted and marker.display_name is None and not marker.bookmarked
    expired(run)
    assert real_resolver(SimpleNamespace(), session_id) is None
    with pytest.raises(Http404):
        target._upsert_overlay(
            session_id,
            project_id=observe_project.id,
            bookmarked=True,
            display_name="late rename",
        )
    marker.refresh_from_db()
    assert marker.deleted and marker.display_name is None and not marker.bookmarked


def test_late_snapshot_put_is_deleted_after_retirement(
    observe_project, monkeypatch, settings, tmp_path, cutoff
):
    from ee.agenthub.insights import broker, evidence_store

    settings.INSIGHTS_EVIDENCE_STORE = "local"
    settings.INSIGHTS_EVIDENCE_CACHE_DIR = str(tmp_path / "snapshots")
    settings.INSIGHTS_EVIDENCE_CACHE_MAX_BYTES = 2 * 1024**3
    monkeypatch.setattr(evidence_store, "_arm_sweeper", lambda: None)
    _, run, row = report(observe_project, cutoff + timedelta(days=1), status="running")
    document = evidence_store.Cached(
        {"manifest": {}, "fields": {"private": "late raw source"}}, {}
    )
    monkeypatch.setattr(broker, "_build", lambda *args: document)
    store = evidence_store.current()
    put = store.put

    def late_put(*args, **kwargs):
        retention.retire_insight_runs([run.id], organization_id=run.organization_id)
        evidence_store.delete_run(run.id)
        return put(*args, **kwargs)

    monkeypatch.setattr(store, "put", late_put)
    with pytest.raises(broker.BrokerError) as refused:
        broker._build_and_store(run, row, store, wait_s=None, remember=True)
    assert refused.value.status == 404
    assert not store.path(run.id, str(row.pk)).exists()
    assert evidence_store.recall(run.id, str(row.pk)) is None
    with pytest.raises(broker.BrokerError):
        broker.snapshot(run, row)


def test_snapshot_build_does_not_publish_after_project_epoch_changes(
    observe_project, monkeypatch, cutoff
):
    from ee.agenthub.insights import broker, evidence_store

    _, run, row = report(observe_project, cutoff + timedelta(days=1), status="running")

    def build(*args):
        retention.retire_analysis_sources(
            project_id=run.project_id, trace_ids=[uuid.uuid4()]
        )
        return evidence_store.Cached({"manifest": {}, "fields": {}}, {})

    monkeypatch.setattr(broker, "_build", build)
    store = mock.Mock()
    with pytest.raises(broker.BrokerError):
        broker._build_and_store(run, row, store, wait_s=None, remember=False)
    store.put.assert_not_called()


def test_queued_worker_stops_from_database_when_redis_is_down(
    observe_project, monkeypatch, cutoff
):
    from ee.agenthub.insights import pipeline

    _, run, _ = report(observe_project, cutoff + timedelta(days=1), status="running")
    monkeypatch.setattr(
        "django.core.cache.cache.get",
        mock.Mock(side_effect=RuntimeError("redis unavailable")),
    )
    assert pipeline.stop_requested(str(run.id)) is False
    retention.retire_insight_runs([run.id], organization_id=run.organization_id)
    assert pipeline.stop_requested(str(run.id)) is True


@pytest.mark.parametrize("row_type", ["sessions", "traces", "spans"])
@pytest.mark.parametrize("delete_alias", [True, False])
def test_fresh_facets_refuse_deleted_owning_session_in_either_id_spelling(
    observe_project, monkeypatch, row_type, delete_alias
):
    from tracer.models.trace_session import TraceSessionOverlay
    from tracer.services import instant_eval_rows as rows

    alias, canonical, trace_id, span_id = (str(uuid.uuid4()) for _ in range(4))
    marker = alias if delete_alias else canonical
    TraceSessionOverlay._base_manager.create(
        project_id=observe_project.id, trace_session_id=marker, deleted=True
    )
    rid = {"sessions": alias, "traces": trace_id, "spans": span_id}[row_type]
    real_resolve = rows._resolve

    def resolve(kind, ids):
        if kind == "sessions":
            return {canonical: list(ids)}, {alias: canonical, canonical: canonical}
        return real_resolve(kind, ids)

    monkeypatch.setattr(rows, "_resolve", resolve)

    def ch(sql, params):
        assert "AS source_session_ids" in sql
        return [
            {
                "rid": rid,
                "tid": trace_id if row_type == "spans" else "",
                "source_session_ids": [alias],
                "traces": [trace_id],
            }
        ]

    monkeypatch.setattr(rows, "_ch", ch)
    assert rows.read_facets(str(observe_project.id), row_type, [rid]) == {}


@pytest.mark.parametrize("row_type", ["traces", "spans"])
def test_completed_copies_use_owning_session_lineage_and_preserve_proven_unrelated(
    observe_project, monkeypatch, cutoff, row_type
):
    alias, canonical, unrelated = (str(uuid.uuid4()) for _ in range(3))
    monkeypatch.setattr(
        retention,
        "_session_aliases",
        lambda ids: {alias: canonical, canonical: canonical},
    )
    affected, _, a = instant(observe_project, cutoff, unit=row_type)
    independent, _, b = instant(observe_project, cutoff, unit=row_type)
    legacy, _, _ = instant(observe_project, cutoff, unit=row_type)
    for task in (affected, independent, legacy):
        EvalTask._base_manager.filter(pk=task.id).update(
            status=EvalTaskStatus.COMPLETED
        )
    InstantEvalRow.objects.filter(pk=a.pk).update(source_session_ids=[alias, canonical])
    InstantEvalRow.objects.filter(pk=b.pk).update(source_session_ids=[unrelated])
    result = retention.retire_analysis_sources(
        project_id=observe_project.id, session_ids=[alias]
    )
    assert result["instant_eval_runs"] == 2
    # Soft delete only: affected and legacy tasks are marked deleted and keep
    # their rows.
    for retired in (affected, legacy):
        assert EvalTask._base_manager.get(pk=retired.id).deleted
    assert InstantEvalRow.objects.filter(task__in=[affected, legacy]).count() == 2
    assert InstantEvalRow.objects.filter(task=independent).exists()
    assert not EvalTask._base_manager.get(pk=independent.id).deleted


@pytest.mark.parametrize("delete_alias", [True, False])
def test_insights_source_guard_matches_both_sides_of_session_remap(
    observe_project, monkeypatch, delete_alias
):
    from tracer.models.trace_session import TraceSessionOverlay

    alias, canonical, independent = (str(uuid.uuid4()) for _ in range(3))
    marker, asked = (alias, canonical) if delete_alias else (canonical, alias)
    TraceSessionOverlay._base_manager.create(
        project_id=observe_project.id, trace_session_id=marker, deleted=True
    )
    monkeypatch.setattr(
        retention,
        "_session_aliases",
        lambda ids: {alias: canonical, canonical: canonical, independent: independent},
    )
    gone = SimpleNamespace(trace_id=uuid.uuid4(), trace_session_id=asked)
    safe = SimpleNamespace(trace_id=uuid.uuid4(), trace_session_id=independent)
    assert retention.retained_spans(observe_project.id, [gone, safe]) == [safe]


def test_remap_outage_refuses_new_copies(observe_project, monkeypatch):
    from tracer.models.trace_session import TraceSessionOverlay

    TraceSessionOverlay._base_manager.create(
        project_id=observe_project.id, trace_session_id=uuid.uuid4(), deleted=True
    )
    monkeypatch.setattr(
        retention,
        "_session_aliases",
        mock.Mock(side_effect=RuntimeError("synthetic remap outage")),
    )
    with pytest.raises(retention.AnalysisSourceExpired):
        retention.deleted_source_ids(observe_project.id, session_ids=[uuid.uuid4()])


def _delete_from_postgres(kind, project, session_id, monkeypatch):
    """Delete the session, or its one Postgres trace, as its view does."""
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession
    from tracer.views import trace_session as view
    from tracer.views.trace import _soft_delete_trace_tree

    if kind == "clickhouse-session":
        monkeypatch.setattr(
            view,
            "_resolve_ch_session_fields",
            lambda *args: {"project_id": str(project.id)},
        )
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.curated_writer._get_client", mock.Mock()
        )
        target = view.TraceSessionView()
        target.kwargs = {"pk": session_id}
        assert target._destroy_ch_only_session(SimpleNamespace()).status_code == 204
        return
    session = TraceSession.objects.create(id=uuid.UUID(session_id), project=project)
    trace = Trace.objects.create(project=project, session=session)
    if kind == "trace":
        _soft_delete_trace_tree([trace])
    else:
        view._soft_delete_trace_session_tree([session])


@pytest.mark.parametrize("kind", ["trace", "session", "clickhouse-session"])
def test_a_delete_in_a_remap_outage_retires_only_what_is_proven_and_retries_the_rest(
    observe_project, monkeypatch, cutoff, django_capture_on_commit_callbacks, kind
):
    """ClickHouse can't say which ids the session was merged with: what is
    stored under its own id goes with the delete, what is stored under another
    waits for the queued retry, and nothing else in the project is touched. An
    Ask run made since the delete read none of it, and is kept."""
    from tracer.tasks.trace_delete_cascade import retire_merged_session_copies_task

    task = retire_merged_session_copies_task
    session_id, merged, unrelated = (str(uuid.uuid4()) for _ in range(3))

    def copies(of, project=observe_project):
        _, run, unit = report(project, cutoff + timedelta(days=1))
        InsightUnit.objects.filter(pk=unit.pk).update(unit_id=of)
        asked, _, row = instant(project, timezone.now(), unit="sessions", row_id=of)
        EvalTask.objects.filter(pk=asked.pk).update(status=EvalTaskStatus.COMPLETED)
        InstantEvalRow.objects.filter(pk=row.pk).update(source_session_ids=[of])
        return [run, asked]

    def left(rows):
        return [not type(r)._base_manager.get(pk=r.pk).deleted for r in rows]

    own, other_id, apart = copies(session_id), copies(merged), copies(unrelated)
    elsewhere = Project.objects.create(
        name="Unaffected project",
        trace_type="observe",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=observe_project.model_type,
    )
    apart += copies(session_id, elsewhere) + copies(merged, elsewhere)
    queued = []
    monkeypatch.setattr(task, "delay", lambda *args: queued.append(args))
    monkeypatch.setattr(
        retention,
        "_session_aliases",
        mock.Mock(side_effect=RuntimeError("synthetic remap outage")),
    )
    with django_capture_on_commit_callbacks(execute=True):
        _delete_from_postgres(kind, observe_project, session_id, monkeypatch)
    assert left(own) == [False, False]
    assert all(left(other_id + apart))
    ((project_id, asked_for, since_when, whole),) = queued
    assert (project_id, asked_for) == (str(observe_project.id), [session_id])
    # What was read trace by trace goes later too only with the whole session.
    assert whole is (kind != "trace")

    since = copies(merged)
    monkeypatch.setattr(
        retention, "_session_aliases", lambda ids: {session_id: merged, merged: merged}
    )
    task._original_func(project_id, asked_for, since_when, whole)
    assert left(other_id) == [False, False]
    assert all(left(apart + since))


def test_a_retry_of_a_deleted_session_takes_what_was_read_of_its_traces(
    observe_project, monkeypatch, cutoff
):
    """Of a session deleted whole, the copies read trace by trace go too; of
    one that lost a trace, they stay with the traces it still has."""
    from tracer.tasks.trace_delete_cascade import retire_merged_session_copies_task

    session_id = str(uuid.uuid4())
    asked, _, row = instant(observe_project, cutoff, unit="traces")
    EvalTask.objects.filter(pk=asked.pk).update(status=EvalTaskStatus.COMPLETED)
    InstantEvalRow.objects.filter(pk=row.pk).update(source_session_ids=[session_id])
    _, run, unit = report(observe_project, cutoff, unit="traces")
    InsightUnit.objects.filter(pk=unit.pk).update(
        metrics={"source_session_ids": [session_id]}
    )
    now = timezone.now().isoformat()
    for whole in (False, True):
        retire_merged_session_copies_task._original_func(
            str(observe_project.id), [session_id], now, whole
        )
        assert EvalTask._base_manager.get(pk=asked.pk).deleted is whole
        assert InsightRun._base_manager.get(pk=run.pk).deleted is whole


def test_cached_get_cannot_remember_raw_content_after_retirement(
    observe_project, monkeypatch, settings, tmp_path, cutoff
):
    from ee.agenthub.insights import broker, evidence_store

    settings.INSIGHTS_EVIDENCE_STORE = "local"
    settings.INSIGHTS_EVIDENCE_CACHE_DIR = str(tmp_path / "snapshots")
    settings.INSIGHTS_EVIDENCE_CACHE_MAX_BYTES = 2 * 1024**3
    monkeypatch.setattr(evidence_store, "_arm_sweeper", lambda: None)
    _, run, row = report(observe_project, cutoff, status="running")
    raw = evidence_store.Cached(
        {"manifest": {}, "fields": {"private": "cached source"}}, {}
    )
    store = evidence_store.current()
    put = store.put

    def get(*args):
        retention.retire_insight_runs([run.id], organization_id=run.organization_id)
        evidence_store.delete_run(run.id)
        put(run.id, str(row.pk), raw, remember=True)
        return raw

    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(evidence_store, "current", lambda: store)
    with pytest.raises(broker.BrokerError):
        broker.snapshot(run, row)
    assert evidence_store.recall(run.id, str(row.pk)) is None
    assert not store.path(run.id, str(row.pk)).exists()


@pytest.mark.django_db(transaction=True)
def test_retirement_stops_queued_builtin_provider_calls_without_redis(
    observe_project, monkeypatch, cutoff
):
    from ee.agenthub.insights import pipeline
    from ee.agenthub.insights.llm import InsightModelError

    _, run, first = report(observe_project, cutoff, status="running")
    InsightUnit.objects.filter(pk=first.pk).update(status="pending")
    rest = [
        InsightUnit.objects.create(
            run=run, unit_id=str(uuid.uuid4()), content="queued private source"
        )
        for _ in range(4)
    ]
    monkeypatch.setattr(pipeline, "EXTRACT_WORKERS", 1)
    monkeypatch.setattr(
        "django.core.cache.cache.get",
        mock.Mock(side_effect=RuntimeError("redis unavailable")),
    )
    calls = []

    def provider(*args, **kwargs):
        calls.append(1)
        retention.retire_insight_runs([run.id], organization_id=run.organization_id)
        raise InsightModelError("synthetic in-flight provider failure")

    monkeypatch.setattr(pipeline, "extract", provider)
    with pytest.raises(pipeline.InsightRunNotRunning):
        pipeline.extract_batch(str(run.id), [first.pk, *(row.pk for row in rest)])
    assert len(calls) == 1
    expired(run)


@pytest.mark.django_db(transaction=True)
def test_retirement_stops_queued_v2_provider_calls_without_redis(
    observe_project, monkeypatch, cutoff
):
    from ee.agenthub.insights import broker, evidence_store, pipeline
    from ee.agenthub.insights.llm import InsightModelError
    from ee.agenthub.insights.tests.test_insights_v2 import V2

    _, run, first = report(observe_project, cutoff, status="running")
    rest = [
        InsightUnit.objects.create(
            run=run, unit_id=str(uuid.uuid4()), content="queued source"
        )
        for _ in range(4)
    ]
    monkeypatch.setattr(pipeline, "V2_PARALLEL_CALLS", 1)
    monkeypatch.setattr(pipeline, "V2_UNITS_PER_CALL", 1)
    monkeypatch.setattr(
        "django.core.cache.cache.get",
        mock.Mock(side_effect=RuntimeError("redis unavailable")),
    )
    monkeypatch.setattr(evidence_store, "sweep", lambda: None)
    monkeypatch.setattr(broker, "mint", lambda *args, **kwargs: "synthetic-capability")
    monkeypatch.setattr(
        broker,
        "prebuild",
        lambda run, rows, **kwargs: broker.Prebuilt([str(row.pk) for row in rows], {}),
    )
    calls = []

    def provider(*args, **kwargs):
        calls.append(1)
        retention.retire_insight_runs([run.id], organization_id=run.organization_id)
        raise InsightModelError("synthetic in-flight provider failure")

    monkeypatch.setattr(pipeline.insight_agent, "read_units_v2", provider)
    pipeline._read_with_agent_v2(
        run,
        [first, *rest],
        [],
        V2,
        lambda read, spend: pipeline._save_read(run.id, read, spend),
    )
    assert len(calls) == 1
    expired(run)


def _quoted(label, trace_id):
    """One run of an example pair, as a saved explanation keeps it."""
    turn = {"role": "assistant", "text": "private source text", "differs": True}
    return {"label": label, "trace_id": trace_id, "turns": [turn]}


def _pair(before, after):
    """An example pair quoting the runs of the traces ``before`` and
    ``after``."""
    return {
        "before": _quoted("Other versions · pass", before),
        "after": _quoted("Support v2 · fail", after),
    }


def explanation(project, pair=None, arrived=None):
    """A saved change explanation. With ``pair``, two trace ids, its
    behaviour part keeps an example pair quoting the runs of those traces;
    with ``arrived`` too, the pair records when their earliest span
    arrived."""
    from tracer.models.why import COMPLETED, WhyExplanation
    from tracer.services.why import explanations, pairs

    example = None if pair is None else _pair(*pair)
    if example is not None and arrived is not None:
        example[pairs.ARRIVED] = arrived.isoformat()
    now = timezone.now()
    asked = explanations.request_for(
        {"type": "system_metric", "id": "error_rate"},
        "error rate",
        now - timedelta(days=4),
        now,
        "hour",
    )
    summary = {"example_pair": example}
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        request=asked,
        status=COMPLETED,
        result={"behaviour": {"event_id": "v2", "summary": summary, "reason": None}},
        snapshot_at=now,
    )


def test_a_deleted_trace_retires_the_explanations_whose_example_pair_quotes_it(
    auth_client, observe_project
):
    from tracer.models.why import WhyExplanation

    path = "/tracer/why/explanations/"
    quoted = uuid.uuid4()
    # The pair keeps the id as the spans spell it, without dashes.
    quoting = explanation(observe_project, (str(uuid.uuid4()), quoted.hex))
    other = explanation(observe_project, (str(uuid.uuid4()), str(uuid.uuid4())))
    unpaired = explanation(observe_project)
    # The trace's session stays, so only the pair quoting the trace goes.
    result = retention.retire_analysis_sources(
        project_id=observe_project.id,
        trace_ids=[quoted],
        session_ids=[uuid.uuid4()],
    )
    assert result["why_explanations"] == 1
    retired = WhyExplanation._base_manager.get(pk=quoting.pk)
    assert retired.deleted and retired.deleted_at is not None
    listed = auth_client.get(path, {"project_id": str(observe_project.id)})
    assert listed.status_code == 200, listed.content
    shown = {row["id"] for row in listed.json()["result"]["explanations"]}
    assert shown == {str(other.id), str(unpaired.id)}
    assert auth_client.get(f"{path}{quoting.id}/").status_code == 404
    assert auth_client.get(f"{path}{other.id}/").status_code == 200


@pytest.mark.parametrize("storage", ["postgres", "clickhouse"])
def test_a_deleted_session_retires_every_explanation_holding_an_example_pair(
    observe_project, storage
):
    """A saved pair records its traces, not their sessions, so no pair can be
    shown to lie outside a deleted session."""
    from tracer.models.trace_session import TraceSession, TraceSessionOverlay
    from tracer.models.why import WhyExplanation

    if storage == "postgres":
        session = TraceSession.objects.create(project=observe_project)
        TraceSession._base_manager.filter(pk=session.pk).update(deleted=True)
        session_id = session.pk
    else:
        session_id = uuid.uuid4()
        TraceSessionOverlay._base_manager.create(
            project_id=observe_project.id, trace_session_id=session_id, deleted=True
        )
    paired = [
        explanation(observe_project, (str(uuid.uuid4()), str(uuid.uuid4())))
        for _ in range(2)
    ]
    unpaired = explanation(observe_project)
    result = retention.retire_analysis_sources(
        project_id=observe_project.id, session_ids=[session_id]
    )
    assert result["why_explanations"] == len(paired)
    live = WhyExplanation.no_workspace_objects.filter(project=observe_project)
    assert list(live.values_list("pk", flat=True)) == [unpaired.pk]


def test_a_deleted_session_selectively_retires_recorded_pairs_and_legacy_fallback(
    observe_project,
):
    from tracer.models.trace_session import TraceSession
    from tracer.models.why import WhyExplanation

    deleted_session = TraceSession.objects.create(project=observe_project)
    TraceSession._base_manager.filter(pk=deleted_session.pk).update(deleted=True)
    matching = explanation(observe_project, (str(uuid.uuid4()), str(uuid.uuid4())))
    other = explanation(observe_project, (str(uuid.uuid4()), str(uuid.uuid4())))
    legacy = explanation(observe_project, (str(uuid.uuid4()), str(uuid.uuid4())))
    for row, session_id in (
        (matching, str(deleted_session.id)),
        (other, str(uuid.uuid4())),
    ):
        result = row.result
        result["behaviour"]["summary"]["example_pair"]["before"]["session_ids"] = [
            session_id
        ]
        result["behaviour"]["summary"]["example_pair"]["after"]["session_ids"] = [
            session_id
        ]
        WhyExplanation._base_manager.filter(pk=row.pk).update(result=result)

    result = retention.retire_analysis_sources(
        project_id=observe_project.id, session_ids=[deleted_session.id]
    )
    assert result["why_explanations"] == 2
    assert WhyExplanation._base_manager.get(pk=matching.pk).deleted
    assert not WhyExplanation._base_manager.get(pk=other.pk).deleted
    assert WhyExplanation._base_manager.get(pk=legacy.pk).deleted


def recorded(project, *, before=None, after=None):
    """An explanation whose example pair records the session ids given for
    each side; a side without any is as an older pair keeps it."""
    from tracer.models.why import WhyExplanation

    row = explanation(project, (str(uuid.uuid4()), str(uuid.uuid4())))
    pair = row.result["behaviour"]["summary"]["example_pair"]
    for side, session_ids in (("before", before), ("after", after)):
        if session_ids is not None:
            pair[side]["session_ids"] = [str(value) for value in session_ids]
    WhyExplanation._base_manager.filter(pk=row.pk).update(result=row.result)
    return row


def live_explanations(project):
    from tracer.models.why import WhyExplanation

    live = WhyExplanation.no_workspace_objects.filter(project=project)
    return set(live.values_list("pk", flat=True))


def test_an_unchecked_session_retires_every_pair_even_with_both_sides_recorded(
    observe_project,
):
    """With the ids a session was merged with unknown, a recorded pair cannot
    be shown to lie outside it."""
    session_id = uuid.uuid4()
    recorded(observe_project, before=[uuid.uuid4()], after=[uuid.uuid4()])
    recorded(observe_project)
    unpaired = explanation(observe_project)
    before = live_explanations(observe_project)

    checked = retention.retire_analysis_sources(
        project_id=observe_project.id, session_ids=[session_id]
    )
    assert checked["why_explanations"] == 0
    assert live_explanations(observe_project) == before

    unchecked = retention.retire_analysis_sources(
        project_id=observe_project.id,
        session_ids=[session_id],
        unchecked=[str(session_id)],
    )
    assert unchecked["why_explanations"] == 2
    assert live_explanations(observe_project) == {unpaired.pk}


@pytest.mark.parametrize("side", ["before", "after"])
def test_a_deleted_session_retires_a_pair_with_sessions_on_only_one_side(
    observe_project, side
):
    """The side without session ids may be of the deleted session, though the
    other side records a different one."""
    from tracer.models.trace_session import TraceSession

    session = TraceSession.objects.create(project=observe_project)
    TraceSession._base_manager.filter(pk=session.pk).update(deleted=True)
    recorded(observe_project, **{side: [uuid.uuid4()]})
    elsewhere = recorded(observe_project, before=[uuid.uuid4()], after=[uuid.uuid4()])

    result = retention.retire_analysis_sources(
        project_id=observe_project.id, session_ids=[session.id]
    )
    assert result["why_explanations"] == 1
    assert live_explanations(observe_project) == {elsewhere.pk}


def test_a_deleted_session_retires_a_pair_recorded_under_a_merged_id(observe_project):
    from tracer.models.trace_session import TraceSession

    session = TraceSession.objects.create(project=observe_project)
    TraceSession._base_manager.filter(pk=session.pk).update(deleted=True)
    root, alias = str(session.id), str(uuid.uuid4())
    # Recorded in the other spelling, without dashes.
    recorded(observe_project, before=[uuid.UUID(alias).hex], after=[uuid.uuid4()])
    elsewhere = recorded(observe_project, before=[uuid.uuid4()], after=[uuid.uuid4()])

    merged, unchecked = retention.merged_ids([root], {root: root, alias: root})
    result = retention.retire_analysis_sources(
        project_id=observe_project.id, session_ids=merged, unchecked=unchecked
    )
    assert result["why_explanations"] == 1
    assert live_explanations(observe_project) == {elsewhere.pk}


def test_copied_text_is_scrubbed_from_every_shape_and_the_rest_is_kept():
    kept = {"label": "Support v2", "counts": [1, 2], "trace_ids": ["t"], "n": None}
    result = {
        **kept,
        "transcript": ["private"],
        "quote": {"value": "private"},
        "reply_text": "private",
        "content": None,
        "parts": [{"Evidence": ["private"], "turns": [{"text": "private"}], **kept}],
    }
    assert retention._without_turns(result) == {
        **kept,
        "transcript": [],
        "quote": {},
        "reply_text": "",
        "content": None,
        "parts": [{"Evidence": [], "turns": [], **kept}],
    }
    assert retention._without_turns(None) == {}


def test_retiring_why_rows_scrubs_all_copied_transcript_fields(observe_project):
    from tracer.models.why import WhyExplanation

    row = explanation(observe_project, (str(uuid.uuid4()), str(uuid.uuid4())))
    result = row.result
    result["behaviour"]["summary"].update(
        {
            "transcript": "private transcript",
            "snippet": "private snippet",
            "evidence": [{"quote": "private quote", "text": "private text"}],
        }
    )
    WhyExplanation._base_manager.filter(pk=row.pk).update(result=result)
    assert retention._retire_why_rows([row.pk]) == 1
    stored = WhyExplanation._base_manager.get(pk=row.pk)
    payload = stored.result["behaviour"]["summary"]
    assert payload["transcript"] == ""
    assert payload["snippet"] == ""
    assert payload["evidence"] == []
    assert "private" not in json.dumps(stored.result)


def test_session_tree_delete_retires_every_explanation_holding_an_example_pair(
    observe_project,
):
    """Deleting a Postgres session via _soft_delete_trace_session_tree must
    mark TraceSession deleted before retiring analysis sources so every
    explanation holding an example pair is retired."""
    from tracer.models.trace_session import TraceSession
    from tracer.models.why import WhyExplanation
    from tracer.views.trace_session import _soft_delete_trace_session_tree

    session = TraceSession.objects.create(project=observe_project)
    paired = [
        explanation(observe_project, (str(uuid.uuid4()), str(uuid.uuid4())))
        for _ in range(2)
    ]
    unpaired = explanation(observe_project)

    _soft_delete_trace_session_tree([session])

    assert TraceSession._base_manager.get(pk=session.pk).deleted is True
    for item in paired:
        assert WhyExplanation._base_manager.get(pk=item.pk).deleted is True
    live = WhyExplanation.no_workspace_objects.filter(project=observe_project)
    assert list(live.values_list("pk", flat=True)) == [unpaired.pk]


def test_a_deleted_trace_whose_session_cannot_be_checked_retires_only_its_explanations(
    observe_project, monkeypatch
):
    """A pair names its traces, so what the session was merged with decides
    nothing: with that unknown, only the pair quoting the deleted trace goes."""
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession
    from tracer.models.why import WhyExplanation
    from tracer.views.trace import _soft_delete_trace_tree

    monkeypatch.setattr(
        retention,
        "_session_aliases",
        mock.Mock(side_effect=RuntimeError("synthetic remap outage")),
    )
    session = TraceSession.objects.create(project=observe_project)
    trace = Trace.objects.create(project=observe_project, session=session)
    quoting = explanation(observe_project, (str(uuid.uuid4()), str(trace.id)))
    kept = [
        explanation(observe_project, (str(uuid.uuid4()), str(uuid.uuid4()))),
        explanation(observe_project),
    ]
    _soft_delete_trace_tree([trace])
    assert WhyExplanation._base_manager.get(pk=quoting.pk).deleted
    live = WhyExplanation.no_workspace_objects.filter(project=observe_project)
    assert set(live.values_list("pk", flat=True)) == {row.pk for row in kept}


def test_retirement_empties_the_quoted_turns_and_keeps_the_pairs_ids(
    observe_project,
):
    """A retired explanation keeps no quoted text: its pair's turns are
    emptied, as a retired report's copied payload is cleared. Each side's
    trace id and label, the explanation's status and its other parts stay;
    an explanation the deletion does not reach keeps its turns."""
    from tracer.models.why import COMPLETED, WhyExplanation

    quoted = uuid.uuid4()
    other = str(uuid.uuid4())
    retired = explanation(observe_project, (other, str(quoted)))
    untouched = explanation(observe_project, (str(uuid.uuid4()), str(uuid.uuid4())))
    result = retention.retire_analysis_sources(
        project_id=observe_project.id, trace_ids=[quoted]
    )
    assert result["why_explanations"] == 1
    stored = WhyExplanation._base_manager.get(pk=retired.pk)
    assert stored.deleted and stored.status == COMPLETED
    assert stored.request == retired.request
    behaviour = stored.result["behaviour"]
    assert (behaviour["event_id"], behaviour["reason"]) == ("v2", None)
    assert behaviour["summary"]["example_pair"] == {
        "before": {"label": "Other versions · pass", "trace_id": other, "turns": []},
        "after": {"label": "Support v2 · fail", "trace_id": str(quoted), "turns": []},
    }
    assert "private source text" not in json.dumps(stored.result)
    kept = WhyExplanation._base_manager.get(pk=untouched.pk)
    assert not kept.deleted and kept.result == untouched.result


def test_merged_session_ids_include_all_alias_spellings():
    root = str(uuid.uuid4())
    merged = str(uuid.uuid4())
    ids, unchecked = retention.merged_ids([root], {root: root, merged: root})
    assert set(ids) == {root, merged}
    assert unchecked == []


def test_why_shown_strips_internal_session_lineage():
    from tracer.services.why import pairs

    found = {
        "example_pair": {
            "before": {"trace_id": "t", "session_ids": ["s"], "turns": []},
            "after": {"trace_id": "u", "session_id": "x", "turns": []},
            pairs.ARRIVED: None,
        }
    }
    shown = pairs.shown(found)
    assert shown["example_pair"] == {
        "before": {"trace_id": "t", "turns": []},
        "after": {"trace_id": "u", "turns": []},
    }


@pytest.mark.parametrize("deletion", ["retired", "marked", "session"])
def test_a_pair_whose_source_goes_while_it_is_built_is_not_saved(
    auth_client, observe_project, services, monkeypatch, deletion
):
    """A source deleted after an explanation read its example pair and before
    the pair is saved keeps the pair out of the saved explanation: the
    pair's trace with its retirement pass landing in between, the trace's
    deletion marker alone, or a session's retirement pass, which the pair
    cannot be shown to lie outside since it records its traces only. The
    pair's counts stay, as when a deleted run gives no example. An
    explanation built after the deletion saves its pair."""
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession
    from tracer.models.why import COMPLETED, WhyExplanation
    from tracer.services.why import explanations
    from tracer.tests.test_why_explanations import RUNS, _explanation
    from tracer.views.trace import _soft_delete_trace_tree

    path = "/tracer/why/explanations/"
    flips = {"worse": 1, "better": 0, "same": 19, "matched_on": "same day"}
    trace = Trace.objects.create(project=observe_project)
    module = explanations._behaviour()
    read = module.summarise

    def delete():
        if deletion == "retired":
            _soft_delete_trace_tree([trace])
        elif deletion == "marked":
            Trace._base_manager.filter(pk=trace.pk).update(deleted=True)
        else:
            # The pair's own traces stay live.
            session = TraceSession.objects.create(project=observe_project)
            TraceSession._base_manager.filter(pk=session.pk).update(deleted=True)
            retention.retire_analysis_sources(
                project_id=observe_project.id, session_ids=[session.pk]
            )

    def reading(pair, then=None):
        def summarise(project, start, end, candidate, run=None, *, outcome=None):
            found = read(project, start, end, candidate, run, outcome=outcome)
            # The pair has been read; anything ``then`` does lands before
            # the pair is saved.
            if then is not None:
                then()
            return {
                **found,
                "flips": flips,
                "example_pair": pair,
                "pairs_reason": None,
            }

        return summarise

    built = _explanation(observe_project)
    quoting = _pair(str(uuid.uuid4()), trace.id.hex)
    monkeypatch.setattr(module, "summarise", reading(quoting, delete))
    for stage in RUNS:
        stage(str(built.id))
    stored = WhyExplanation._base_manager.get(pk=built.pk)
    assert (stored.deleted, stored.status) == (False, COMPLETED)
    summary = stored.result["behaviour"]["summary"]
    assert (summary["example_pair"], summary["flips"]) == (None, flips)
    assert "private source text" not in json.dumps(stored.result)
    shown = auth_client.get(f"{path}{built.pk}/")
    assert shown.status_code == 200, shown.content
    assert "private source text" not in shown.content.decode()

    later = _explanation(observe_project)
    kept = _pair(str(uuid.uuid4()), uuid.uuid4().hex)
    monkeypatch.setattr(module, "summarise", reading(kept))
    for stage in RUNS:
        stage(str(later.id))
    saved = WhyExplanation._base_manager.get(pk=later.pk)
    assert (saved.deleted, saved.status) == (False, COMPLETED)
    assert saved.result["behaviour"]["summary"]["example_pair"] == kept


@pytest.mark.parametrize("finite", [True, False])
def test_a_pair_that_arrived_before_the_cutoff_is_not_saved(
    observe_project, services, monkeypatch, cutoff, finite
):
    """Under a finite trace retention an explanation saves its example pair
    only when the pair's runs arrived at the cutoff the retention sweep
    reads or later: a pair whose earliest stored copy arrived before it, or
    whose arrival it does not record, is left out and the counts stay, as
    when a deleted run gives no example; one that arrived at it or after it
    is saved with its arrival. With no finite policy each pair is saved."""
    from tracer.models.why import COMPLETED, WhyExplanation
    from tracer.services.why import explanations, pairs
    from tracer.tests.test_why_explanations import RUNS, _explanation

    flips = {"worse": 1, "better": 0, "same": 19, "matched_on": "same day"}
    module = explanations._behaviour()
    read = module.summarise
    asked: list[str] = []

    def policy(organization_id, **kwargs):
        asked.append(str(organization_id))
        return cutoff if finite else None

    monkeypatch.setattr("tfc.ee_gates.trace_retention_cutoff", policy)

    def built_with(arrived):
        """The pair an explanation reads, its runs arriving at ``arrived``
        (not recorded when None), and the pair it saves."""
        pair = _pair(str(uuid.uuid4()), uuid.uuid4().hex)
        if arrived is not None:
            pair[pairs.ARRIVED] = arrived

        def summarise(project, start, end, candidate, run=None, *, outcome=None):
            found = read(project, start, end, candidate, run, outcome=outcome)
            return {
                **found,
                "flips": flips,
                "example_pair": pair,
                "pairs_reason": None,
            }

        monkeypatch.setattr(module, "summarise", summarise)
        built = _explanation(observe_project)
        for stage in RUNS:
            stage(str(built.id))
        stored = WhyExplanation._base_manager.get(pk=built.pk)
        assert (stored.deleted, stored.status) == (False, COMPLETED)
        summary = stored.result["behaviour"]["summary"]
        assert summary["flips"] == flips
        return pair, summary["example_pair"]

    for arrived in (cutoff - timedelta(days=1), None):
        pair, saved = built_with(arrived)
        if finite:
            assert saved is None, arrived
        else:
            assert saved["after"] == pair["after"], arrived
    # At the cutoff or after it, as the sweep keeps it.
    for arrived in (cutoff, cutoff + timedelta(days=1)):
        pair, saved = built_with(arrived)
        assert {side: saved[side] for side in ("before", "after")} == {
            side: pair[side] for side in ("before", "after")
        }
        assert retention.source_time(saved[pairs.ARRIVED]) == arrived
    assert set(asked) == {str(observe_project.organization_id)}


def test_the_cutoff_sweep_leaves_explanations_as_they_are_by_default(
    observe_project, cutoff
):
    """A window nobody chose must not empty a saved explanation: one whose
    pair arrived before the cutoff, or at an unknown time, stays live with
    its quoted turns."""
    from tracer.models.why import WhyExplanation

    traces = (str(uuid.uuid4()), uuid.uuid4().hex)
    old = explanation(observe_project, traces, cutoff - timedelta(days=1))
    unknown = explanation(observe_project, traces)

    result = retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )

    assert result["why_explanations"] == 0
    for kept in (old, unknown):
        stored = WhyExplanation._base_manager.get(pk=kept.pk)
        assert not stored.deleted and stored.result == kept.result
        assert "private source text" in json.dumps(stored.result)


def test_the_cutoff_sweep_retires_explanations_whose_pair_arrived_before_it(
    observe_project, cutoff, monkeypatch
):
    """While plan windows are enforced, the retention sweep retires a change
    explanation whose example pair quotes runs that arrived before the
    cutoff, or runs whose arrival the pair does not record, as it retires
    Instant eval rows and Insights reports: soft-deleted, its quoted turns
    emptied. One deleted earlier that still holds quoted turns has them
    emptied and keeps its deletion time. A pair that arrived at the cutoff
    or later, an explanation with no pair and another organization's
    explanation stay, and a second sweep finds nothing left."""
    from tracer.models.why import WhyExplanation

    monkeypatch.setattr(retention, "_plan_windows_enforced", lambda: True)

    def paired(arrived=None, project=observe_project):
        return explanation(project, (str(uuid.uuid4()), uuid.uuid4().hex), arrived)

    old = paired(cutoff - timedelta(seconds=1))
    unknown = paired()
    earlier = paired(cutoff - timedelta(days=3))
    deleted_at = timezone.now() - timedelta(days=1)
    WhyExplanation._base_manager.filter(pk=earlier.pk).update(
        deleted=True, deleted_at=deleted_at
    )
    at_cutoff = paired(cutoff)
    after = paired(cutoff + timedelta(days=1))
    unpaired = explanation(observe_project)
    org = Organization.objects.create(name="Other retention org")
    project = Project.objects.create(
        name="Other project",
        organization=org,
        trace_type="observe",
        model_type=observe_project.model_type,
    )
    elsewhere = paired(cutoff - timedelta(days=10), project=project)

    result = retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )
    assert result["why_explanations"] == 3
    for gone in (old, unknown, earlier):
        stored = WhyExplanation._base_manager.get(pk=gone.pk)
        assert stored.deleted, gone
        pair = stored.result["behaviour"]["summary"]["example_pair"]
        assert [pair[side]["turns"] for side in ("before", "after")] == [[], []]
        assert "private source text" not in json.dumps(stored.result)
    assert WhyExplanation._base_manager.get(pk=earlier.pk).deleted_at == deleted_at
    for kept in (at_cutoff, after, unpaired, elsewhere):
        stored = WhyExplanation._base_manager.get(pk=kept.pk)
        assert not stored.deleted and stored.result == kept.result, kept
    again = retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=cutoff
    )
    assert again["why_explanations"] == 0


def test_when_a_pair_arrived_is_kept_but_never_served(auth_client, observe_project):
    """A saved pair keeps when its runs arrived for the retention sweep
    alone: neither the explanation nor the list serves it, and the pair's
    runs and turns are served as before."""
    from tracer.models.why import WhyExplanation
    from tracer.services.why import pairs

    path = "/tracer/why/explanations/"
    arrived = timezone.now() - timedelta(days=2)
    saved = explanation(
        observe_project, (str(uuid.uuid4()), uuid.uuid4().hex), arrived=arrived
    )
    stored = WhyExplanation._base_manager.get(pk=saved.pk)
    pair = stored.result["behaviour"]["summary"]["example_pair"]
    assert pair[pairs.ARRIVED] == arrived.isoformat()

    shown = auth_client.get(f"{path}{saved.pk}/")
    assert shown.status_code == 200, shown.content
    served = shown.json()["result"]["result"]["behaviour"]["summary"]["example_pair"]
    assert served == {side: pair[side] for side in ("before", "after")}
    listed = auth_client.get(path, {"project_id": str(observe_project.id)})
    assert listed.status_code == 200, listed.content
    for response in (shown, listed):
        body = response.content.decode()
        assert pairs.ARRIVED not in body
        assert arrived.isoformat() not in body
