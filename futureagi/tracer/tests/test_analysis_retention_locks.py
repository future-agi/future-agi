"""Real PostgreSQL lock compatibility and primary-only privacy decisions."""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest import mock

import pytest
from django.db import OperationalError, connection, connections, transaction
from django.db.models import F
from django.utils import timezone

from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.why import COMPLETED, WhyExplanation
from tracer.services import analysis_retention as retention
from tracer.services.why import explanations
from tracer.tests.test_analysis_retention import _pair, instant, report
from tracer.tests.test_source_deletion_fence import blocked_query, worker
from tracer.tests.test_why_explanations import RUNS, _explanation
from tracer.tests.test_why_explanations import licensed as licensed
from tracer.tests.test_why_explanations import services as services
from tracer.views.trace import _soft_delete_trace_tree

EXPLANATIONS = "/tracer/why/explanations/"
# What every example pair here quotes (``_pair``).
QUOTED = "private source text"
FLIPS = {"worse": 1, "better": 0, "same": 19, "matched_on": "same day"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("edge", ["prepare", "instant", "project_delete"])
def test_project_fence_permits_fk_insert_but_serializes_epoch_and_delete(
    observe_project, monkeypatch, edge
):
    from ee.agenthub.insights import pipeline
    from ee.agenthub.insights.units import UnitText
    from tracer.services import instant_eval_rows, project_deletion

    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", lambda run_id: None)
    monkeypatch.setattr(
        project_deletion, "_pause_eval_task_workflows", lambda ids: None
    )
    monkeypatch.setattr(
        project_deletion, "publish_project_invalidation", lambda ids, **_kw: None
    )
    now = timezone.now()
    _, run, unit = report(observe_project, now, status="pending")
    task, _, _ = instant(observe_project, now)
    monkeypatch.setattr(pipeline, "check_setup", lambda: None)
    monkeypatch.setattr(
        pipeline,
        "load_units",
        lambda *args, **kwargs: {
            unit.unit_id: UnitText(
                unit_id=unit.unit_id, content="retained source", source_created_at=now
            )
        },
    )
    seen = []

    def fk_and_mutations():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '750ms'")
                # Deferred FK validation occurs on commit, while the other
                # connection still holds the actual production project fence.
                child = InsightConfig.objects.create(
                    project_id=observe_project.id,
                    organization_id=observe_project.organization_id,
                    workspace_id=observe_project.workspace_id,
                    name="Concurrent FK insert",
                )
            for change in (
                {"analysis_source_generation": F("analysis_source_generation") + 1},
                {"deleted": True},
            ):
                with pytest.raises(OperationalError):
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL lock_timeout = '250ms'")
                        Project._base_manager.filter(pk=observe_project.id).update(
                            **change
                        )
            return child.pk
        finally:
            connections["default"].close()

    table = connection.ops.quote_name(Project._meta.db_table)

    def probe(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if (
            not seen
            and f"FROM {table}" in sql
            and ("FOR UPDATE" in sql or "FOR NO KEY UPDATE" in sql)
        ):
            seen.append(sql)
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(fk_and_mutations).result(timeout=5)
        return result

    with connection.execute_wrapper(probe):
        if edge == "prepare":
            pipeline.prepare(str(run.id))
        elif edge == "instant":
            instant_eval_rows.write_rows(
                task.id, "traces", [], instant_eval_rows.FacetRows(source_generation=0)
            )
        else:
            project_deletion.soft_delete_projects(
                Project._base_manager.filter(pk=observe_project.id), "observe"
            )
    assert len(seen) == 1 and "FOR NO KEY UPDATE" in seen[0]
    # After release the same non-key updates can commit normally.
    assert (
        Project._base_manager.filter(pk=observe_project.id).update(
            analysis_source_generation=F("analysis_source_generation") + 1, deleted=True
        )
        == 1
    )
    observe_project.refresh_from_db()
    assert observe_project.analysis_source_generation == 1 and observe_project.deleted


@pytest.mark.django_db
def test_privacy_checks_bypass_replica_routing(observe_project, monkeypatch):
    from ee.agenthub.insights import billing, pipeline
    from ee.usage.services import entitlements, metering
    from tfc import routers

    now = timezone.now()
    _, running, _ = report(observe_project, now, status="running")
    _, retired, _ = report(observe_project, now)
    InsightRun._base_manager.filter(pk=retired.pk).update(deleted=True)
    _, old, _ = report(observe_project, now - timedelta(days=40))
    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", lambda run_id: None)
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", lambda ids: None
    )
    monkeypatch.setattr(routers, "_replica_configured", lambda: True)
    monkeypatch.setattr(
        routers, "_opt_in_keys", lambda: {"ALL_MODELS_USE_READ_REPLICA"}
    )
    # No replica alias exists in this test DB; an accidental routed read fails.
    assert routers.ReadReplicaRouter().db_for_read(InsightRun) == "replica"
    monkeypatch.setattr(
        "django.core.cache.cache.get",
        mock.Mock(side_effect=RuntimeError("cache unavailable")),
    )
    assert pipeline.stop_requested(str(running.id)) is False
    monkeypatch.setattr(
        entitlements,
        "get_request_redis",
        mock.Mock(side_effect=AssertionError("privacy Redis access")),
    )
    monkeypatch.setattr(
        metering,
        "get_request_redis",
        mock.Mock(side_effect=AssertionError("privacy plan Redis access")),
    )
    monkeypatch.setattr(
        entitlements.BillingConfig,
        "get",
        lambda: mock.Mock(get_entitlement_default=lambda *args: 30),
    )
    assert (
        entitlements.Entitlements.get_retention_days(
            str(observe_project.organization_id), "traces", use_cache=False
        )
        == 30
    )
    charge = mock.Mock(side_effect=AssertionError("retired report must not be billed"))
    monkeypatch.setattr(billing, "charge_run", charge)
    pipeline._settle_written(retired, {"tops": [], "subs": []})
    charge.assert_not_called()
    assert (
        retention.expire_analysis_data(
            organization_id=observe_project.organization_id,
            cutoff=now - timedelta(days=30),
        )["insight_runs"]
        == 1
    )
    assert InsightRun._base_manager.using("default").get(pk=old.pk).deleted


@pytest.mark.django_db
@pytest.mark.parametrize("edge", ["prepare", "instant"])
def test_late_live_child_cannot_materialize_under_deleted_project(
    observe_project, monkeypatch, edge
):
    from ee.agenthub.insights import pipeline
    from ee.agenthub.insights.units import UnitText
    from tracer.models.eval_task import EvalTask
    from tracer.models.insights import InsightUnit
    from tracer.models.instant_eval import InstantEvalRow
    from tracer.services import instant_eval_rows

    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", lambda run_id: None)
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", lambda ids: None
    )
    Project._base_manager.filter(pk=observe_project.id).update(deleted=True)
    # These new children are FK-valid despite the already-soft-deleted project.
    # Their captured epoch still matches: full-project deletion need not bump it.
    if edge == "prepare":
        _, run, row = report(observe_project, timezone.now(), status="pending")
        InsightUnit.objects.filter(pk=row.pk).update(
            content="", excerpt="", summary="", lens_answer=""
        )
        monkeypatch.setattr(pipeline, "check_setup", lambda: None)
        monkeypatch.setattr(
            pipeline,
            "load_units",
            lambda *args, **kwargs: {
                row.unit_id: UnitText(
                    unit_id=row.unit_id,
                    content="late private text",
                    source_created_at=timezone.now(),
                )
            },
        )
        with pytest.raises(pipeline.InsightRunNotRunning):
            pipeline.prepare(str(run.id))
        # Soft delete only: the run is marked deleted and its pre-existing unit
        # stays, but the late text never materializes into it.
        assert not InsightUnit.objects.filter(
            run_id=run.id, content="late private text"
        ).exists()
        assert InsightRun._base_manager.get(pk=run.id).deleted
    else:
        task, _, row = instant(observe_project, timezone.now())
        InstantEvalRow.objects.filter(task=task).delete()
        facets = instant_eval_rows.FacetRows(source_generation=0)
        facets[row.row_id] = {
            "time": timezone.now(),
            "source_created_at": timezone.now(),
            "source_session_ids": [],
            "end_user_id": None,
            "user_label": "",
            "model": "",
            "turns": 1,
            "duration_ms": 0,
            "error": False,
            "excerpt": "late private text",
            "trace_id": None,
        }
        assert (
            instant_eval_rows.write_rows(task.id, "traces", [(row.row_id, 0)], facets)
            == 0
        )
        assert not InstantEvalRow.objects.filter(task=task).exists()
        assert EvalTask._base_manager.get(pk=task.id).deleted


def _before_behaviour(project):
    """A change explanation run, on the stubbed reads, through every stage
    before the behaviour stage."""
    built = _explanation(project)
    behaviour = explanations.STAGES.index(explanations.BEHAVIOUR)
    for stage in RUNS[:behaviour]:
        stage(str(built.id))
    return built


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first", ["deletion", "save"])
def test_a_pair_whose_trace_is_deleted_while_it_is_saved_is_never_served(
    auth_client, observe_project, services, licensed, monkeypatch, first
):
    """The behaviour stage saves its example pair under the project row's
    lock, the lock a trace's deletion holds while it retires copies. When
    the deletion holds the row first, it commits while the save waits, and
    the save then sees the new source generation and leaves the pair out.
    When the save holds it first, the deletion waits, then finds the saved
    pair and retires the explanation, its quoted turns emptied. Either way
    no read serves the deleted trace's turns, and while the row is held an
    explanation in another project saves its pair."""
    monkeypatch.setattr("tfc.ee_gates.forget_analysis_evidence", lambda run_id: None)
    monkeypatch.setattr(
        "tracer.services.project_deletion._pause_eval_task_workflows", lambda ids: None
    )
    monkeypatch.setattr(
        "tfc.ee_gates.trace_retention_cutoff", lambda organization_id, **kwargs: None
    )
    elsewhere = Project.objects.create(
        name="Unrelated project",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=observe_project.model_type,
        trace_type=observe_project.trace_type,
    )
    trace = Trace.objects.create(project=observe_project)
    quoting = _pair(str(uuid.uuid4()), trace.id.hex)
    unquoted = _pair(str(uuid.uuid4()), uuid.uuid4().hex)
    built = _before_behaviour(observe_project)
    unrelated = _before_behaviour(elsewhere)
    pair_read, proceed = Event(), Event()
    module = explanations._behaviour()
    read = module.summarise

    def summarise(project, start, end, candidate, run=None, *, outcome=None):
        found = read(project, start, end, candidate, run, outcome=outcome)
        pair = unquoted
        if project.id == observe_project.id:
            pair = quoting
            if first == "deletion":
                # The pair is read; the deletion takes the row before it is
                # saved.
                pair_read.set()
                assert proceed.wait(10)
        return {**found, "flips": FLIPS, "example_pair": pair, "pairs_reason": None}

    def behaviour(explanation):
        """The behaviour stage of ``explanation``, as a worker runs it."""
        return lambda: explanations.summarise_behaviour(str(explanation.id))

    def delete():
        return _soft_delete_trace_tree([trace])

    monkeypatch.setattr(module, "summarise", summarise)
    ready, pid = Event(), []
    with ThreadPoolExecutor(max_workers=2) as pool:

        def while_held(waiting):
            """One side holds the project row and ``waiting`` waits for it."""
            sql = blocked_query(waiting)
            assert Project._meta.db_table in sql and "FOR NO KEY UPDATE" in sql
            # No other project's row is held: its explanation saves meanwhile.
            other = pool.submit(worker, behaviour(unrelated), Event(), [])
            other.result(timeout=10)

        if first == "deletion":
            saving = pool.submit(worker, behaviour(built), ready, pid)
            try:
                assert ready.wait(5) and pair_read.wait(5)
                with transaction.atomic():
                    # The deletion holds the row until this block commits.
                    delete()
                    proceed.set()
                    while_held(pid[0])
            finally:
                proceed.set()
            saving.result(timeout=10)
        else:
            keep = explanations._keep
            deleting = []

            def keep_while_the_deletion_waits(explanation, stage, **parts):
                if explanation.id == built.id:
                    # The save holds the row; the deletion starts and waits.
                    deleting.append(pool.submit(worker, delete, ready, pid))
                    assert ready.wait(5)
                    while_held(pid[0])
                keep(explanation, stage, **parts)

            monkeypatch.setattr(explanations, "_keep", keep_while_the_deletion_waits)
            explanations.summarise_behaviour(str(built.id))
            (deleted,) = deleting
            deleted.result(timeout=10)

    stored = WhyExplanation._base_manager.get(pk=built.pk)
    summary = stored.result["behaviour"]["summary"]
    # The counts stay either way, as when a deleted run gives no example.
    assert summary["flips"] == FLIPS
    if stored.deleted:
        # Saved first, then retired: its quoted turns are emptied and the run
        # cannot finish.
        pair = summary["example_pair"]
        assert [pair[side]["turns"] for side in ("before", "after")] == [[], []]
        with pytest.raises(explanations.Stopped):
            explanations.save(str(built.id))
    else:
        # The save saw the new generation and left the pair out.
        assert summary["example_pair"] is None
        explanations.save(str(built.id))
    # Which side held the row first decides which of the two it is.
    assert stored.deleted is (first == "save")
    listed = auth_client.get(EXPLANATIONS, {"project_id": str(observe_project.id)})
    shown = auth_client.get(f"{EXPLANATIONS}{built.id}/")
    assert listed.status_code == 200, listed.content
    assert (str(built.id) in listed.content.decode()) is not stored.deleted
    assert shown.status_code == (404 if stored.deleted else 200), shown.content
    for response in (listed, shown):
        assert QUOTED not in response.content.decode()
    final = WhyExplanation._base_manager.get(pk=built.pk)
    assert QUOTED not in json.dumps(final.result)
    assert Trace._base_manager.get(pk=trace.pk).deleted

    # The explanation in another project kept its pair and serves it.
    explanations.save(str(unrelated.id))
    kept = WhyExplanation._base_manager.get(pk=unrelated.pk)
    assert (kept.deleted, kept.status) == (False, COMPLETED)
    assert kept.result["behaviour"]["summary"]["example_pair"] == unquoted
    served = auth_client.get(f"{EXPLANATIONS}{unrelated.id}/")
    assert served.status_code == 200, served.content
    example = served.json()["result"]["result"]["behaviour"]["summary"]["example_pair"]
    assert example == unquoted
    observe_project.refresh_from_db()
    elsewhere.refresh_from_db()
    generations = (
        observe_project.analysis_source_generation,
        elsewhere.analysis_source_generation,
    )
    assert generations == (1, 0)
