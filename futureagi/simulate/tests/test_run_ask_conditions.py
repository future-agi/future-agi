"""The conditions an ask over a run's saved calls ships under.

The answer table holds only what the ask code writes or reads; its migration is
new and needs no ``ee`` app; a run's asks are found inside the stored selection.
A stop cancels what nobody claimed, lets claimed rows land, keeps the first cause
and charges nothing it cancelled. An ask is bounded by its gradings, calls,
questions and categories, and its job's time limit and settle delay are worked
out from those limits. Nothing an ask does, or a stop, changes the run's own
results.

Only the decision model's network call is faked, as in ``test_ask_engine``.
"""

from __future__ import annotations

import importlib
import inspect
import math
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.apps import apps
from django.utils import timezone

from simulate.models import SimulateAsk, SimulateEvalResult
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.selectors import run_asks as selectors
from simulate.services import ask_engine as engine
from simulate.services import ask_selection
from simulate.services.ask_engine import grade_row, result_counts, stop_ask
from simulate.services.ask_selection import LaunchRefused, SelectionRefused
from simulate.services.call_evidence import Kind

# Importing the typed question's tests skips this module where ee/ is absent: the
# grading runs the real decision-model evaluator and its billing, which ship there.
from simulate.tests import test_ask_engine as typed

STATE = SimulateEvalResult.State
SIMULATE = Path(engine.__file__).resolve().parents[1]

# Fixtures and helpers of the typed question's tests, shared rather than copied.
_launch = typed._launch
_rows = typed._rows
_run_ask = typed._run_ask
_grade_on_one_thread = typed._grade_on_one_thread
_settle_not_queued = typed._settle_not_queued
agent_definition = typed.agent_definition
agent_version = typed.agent_version
simulator_agent = typed.simulator_agent
scenario = typed.scenario
run = typed.run
calls = typed.calls
selection = typed.selection
decision_model = typed.decision_model
gate_passes = typed.gate_passes
queued = typed.queued


# --- 1a: the answer table's columns ----------------------------------------------------

BASE_COLUMNS = {"created_at", "updated_at", "deleted", "deleted_at"}
# Each column, the ask code that writes it and the code that reads it.
ANSWER_COLUMNS = {
    "id": ("ask_engine.launch_ask", "everything"),
    "organization": ("ask_engine.launch_ask", "ask_engine._claim, _logged_call"),
    "workspace": ("ask_engine.launch_ask", "none (tenant of the row)"),
    "origin": ("ask_engine.launch_ask", "ask_engine._claim"),
    "call_execution": ("ask_engine.launch_ask", "ask_engine._grade, selectors"),
    "question_key": ("ask_engine.launch_ask", "ask_engine.results_counts"),
    "question_definition": ("ask_engine.launch_ask", "ask_engine._grade"),
    "state": ("ask_engine (every close)", "ask_engine, selectors"),
    "cause": ("ask_engine (every close)", "selectors.ask_rows"),
    "label": ("ask_engine._grade", "ask_engine.results_counts, selectors"),
    "score": ("ask_engine._grade", "selectors.ask_rows"),
    "reason": ("ask_engine._grade", "selectors.ask_rows"),
    "ask": ("ask_engine.launch_ask", "ask_engine, selectors"),
    "question_version": ("ask_engine.launch_ask", "none"),
    "confidence": ("ask_engine._grade", "selectors.ask_rows"),
    "evidence": ("ask_engine._grade", "none"),
    "evaluator_log_id": ("ask_engine._grade, _close_dead", "ask_engine._write"),
    "claimed_at": ("ask_engine._claim", "ask_engine (claims and closes)"),
    "finished_at": ("ask_engine (every close)", "none"),
}


def test_the_answer_table_has_only_the_columns_the_ask_code_writes_or_reads():
    columns = {field.name for field in SimulateEvalResult._meta.concrete_fields}

    assert columns - BASE_COLUMNS == set(ANSWER_COLUMNS)


def test_every_answer_column_is_named_by_the_ask_code():
    """No column is kept for a later feature: each is named where the ask code
    writes or reads it."""
    source = "\n".join(
        (SIMULATE / path).read_text()
        for path in (
            "services/ask_engine.py",
            "selectors/run_asks.py",
            "services/run_asks.py",
        )
    )
    for column in set(ANSWER_COLUMNS) - {"id", "organization", "workspace"}:
        assert column in source, column


# --- 1b: a new migration, with no ee app ------------------------------------------------

MIGRATION = "simulate.migrations.0138_simulate_ask_and_eval_result"


def test_the_ask_tables_come_in_one_new_migration_that_needs_no_ee_app():
    migration = importlib.import_module(MIGRATION).Migration
    ee_apps = {
        config.label
        for config in apps.get_app_configs()
        if config.name == "ee" or config.name.startswith("ee.")
    }

    depends_on = {app for app, _ in migration.dependencies}
    assert not depends_on & ee_apps, depends_on & ee_apps
    source = Path(inspect.getfile(migration)).read_text()
    assert not re.search(r"^\s*(from|import)\s+ee\b", source, re.MULTILINE)
    # It creates the two new tables and touches no existing one.
    touched = {
        getattr(op, "name", None) or getattr(op, "model_name", None)
        for op in migration.operations
    }
    assert {name.lower() for name in touched} == {"simulateask", "simulateevalresult"}


# --- 1e: a run's asks are found inside the stored selection -------------------------------


def test_a_runs_asks_are_found_by_a_match_inside_the_stored_selection():
    doc = selectors.asks_of_run.__doc__ or ""
    assert "inside the ask's stored selection" in doc
    assert "not by a column" in doc


@pytest.mark.django_db
def test_an_ask_naming_the_run_among_others_is_one_of_the_runs_asks(
    organization, workspace, user, run, selection, gate_passes, queued
):
    ask = _launch(selection, organization, workspace, user)
    other = SimulateAsk.objects.create(
        organization=organization,
        workspace=workspace,
        selection={"call_ids": [], "description": {"run_ids": ["someone-else"]}},
        questions=[],
        shown={},
        engine=engine.ENGINE,
    )

    found = selectors.asks_of_run(
        run, organization=organization, workspace_id=workspace.id
    )

    assert list(found) == [ask]
    assert other not in found


# --- 3: stop ------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_stop_while_a_row_grades_lets_it_land_and_the_counts_add_up(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    first, second = _rows(ask)
    # The person presses Stop while the first row's grading is with the model.
    decision_model.before = lambda: stop_ask(ask.id)

    grade_row(str(first.id))
    decision_model.before = None
    assert grade_row(str(second.id)) == "taken"

    first.refresh_from_db()
    second.refresh_from_db()
    assert first.state == STATE.ANSWERED
    assert (second.state, second.cause) == (STATE.CANCELLED, "person")
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "person")
    [counts] = result_counts(ask).values()
    assert counts["pending"] == 0
    assert (
        sum(counts[state.value] for state in engine.COUNTED_STATES)
        == counts["requested"]
        == 2
    )
    assert len(decision_model.requests) == 1


@pytest.mark.django_db
def test_a_cancelled_row_is_never_graded_or_charged(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    from ee.usage.models.usage import APICallLog

    ask = _launch(selection, organization, workspace, user)
    logs_before = APICallLog.objects.count()

    assert stop_ask(ask.id) is True
    _run_ask(ask)

    assert decision_model.requests == []
    assert APICallLog.objects.count() == logs_before
    for row in _rows(ask):
        assert (row.state, row.cause) == (STATE.CANCELLED, "person")
        assert row.evaluator_log_id is None
        assert not APICallLog.objects.filter(config__icontains=str(row.id)).exists()
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "person")


@pytest.mark.django_db
def test_credits_running_out_after_a_persons_stop_keep_the_persons_cause(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    from ee.usage.exceptions import UsageLimitExceeded

    ask = _launch(selection, organization, workspace, user)
    first, second = _rows(ask)

    def stopped_then_refused(*args, **kwargs):
        stop_ask(ask.id)
        raise UsageLimitExceeded.__new__(UsageLimitExceeded)

    with patch(
        "simulate.services.ask_engine.run_eval_func", side_effect=stopped_then_refused
    ):
        grade_row(str(first.id))

    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "person")
    first.refresh_from_db()
    second.refresh_from_db()
    # The grading that ran out says its own cause; the ask keeps the first.
    assert (first.state, first.cause) == (STATE.CANCELLED, "credits")
    assert (second.state, second.cause) == (STATE.CANCELLED, "person")


@pytest.mark.django_db
def test_a_system_close_after_a_stop_keeps_the_first_cause(
    organization, workspace, user, selection, gate_passes, queued
):
    ask = _launch(selection, organization, workspace, user)
    SimulateAsk.objects.filter(id=ask.id).update(
        status=SimulateAsk.Status.STOPPED, stop_cause="credits"
    )

    closed = engine._close_unrun(ask.id, "not_run")

    assert closed == 2
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.STOPPED, "credits")
    assert {(r.state, r.cause) for r in _rows(ask)} == {
        (STATE.INFRASTRUCTURE_ERROR, "not_run")
    }


@pytest.mark.django_db
def test_a_stop_of_a_finished_or_emptied_ask_raises_and_changes_nothing(
    organization, workspace, user, selection, gate_passes, queued
):
    ask = _launch(selection, organization, workspace, user)
    SimulateEvalResult.objects.filter(ask=ask).update(state=STATE.ANSWERED)

    # Nothing left to grade: the stop closes the ask as finished and refuses.
    with pytest.raises(engine.AskAlreadyFinished):
        stop_ask(ask.id)
    ask.refresh_from_db()
    assert (ask.status, ask.stop_cause) == (SimulateAsk.Status.FINISHED, "")
    with pytest.raises(engine.AskAlreadyFinished):
        stop_ask(ask.id)


# --- 4: limits ----------------------------------------------------------------------------


def test_the_limits_are_1000_gradings_500_calls_5_questions_and_8_categories():
    assert ask_selection.MAX_GRADINGS == 1000
    assert ask_selection.MAX_CALLS == 500
    assert ask_selection.MAX_QUESTIONS == 5
    assert engine.MAX_CATEGORIES == 8


@pytest.mark.parametrize(
    ("calls_", "questions", "refused"),
    [(200, 5, False), (500, 2, False), (201, 5, True), (334, 3, True)],
)
def test_gradings_over_1000_are_refused_with_their_own_code(calls_, questions, refused):
    if not refused:
        ask_selection._refuse_too_many_gradings(calls_, questions)
        return
    with pytest.raises(LaunchRefused) as raised:
        ask_selection._refuse_too_many_gradings(calls_, questions)
    assert raised.value.code == "too_many_gradings"
    assert "1,000" in raised.value.message


def test_calls_over_500_are_refused_with_their_own_code():
    ask_selection._refuse_too_many(500)
    with pytest.raises(SelectionRefused) as raised:
        ask_selection._refuse_too_many(501)
    assert raised.value.code == "too_many_calls"


@pytest.mark.parametrize(("count", "refused"), [(8, False), (9, True)])
def test_a_question_takes_at_most_8_categories(count, refused):
    def ask():
        return engine.typed_question(
            "q1",
            "Which kind of refund was it?",
            kinds=[Kind.AGENT_INSTRUCTIONS],
            answer_type=engine.AnswerType.CATEGORY,
            labels=[f"Label {n}" for n in range(count)],
        )

    if not refused:
        ask()
        return
    with pytest.raises(LaunchRefused) as raised:
        ask()
    assert raised.value.code == "question_invalid"


def test_the_jobs_time_limit_and_settle_delay_are_worked_out_from_the_limits():
    waves = math.ceil(ask_selection.MAX_GRADINGS / engine.MAX_GRADING_AT_ONCE_PER_ORG)
    assert engine.RUN_TIME_LIMIT_SECONDS == (
        waves * engine.GRADING_DEADLINE_SECONDS + engine.JOB_CLOSE_SECONDS
    )
    assert engine.RUN_TIME_LIMIT_SECONDS == 22_800
    assert (
        engine.SETTLE_AFTER
        == timedelta(seconds=engine.RUN_TIME_LIMIT_SECONDS) + engine.GRADING_GIVE_UP
    )
    assert engine.GRADING_GIVE_UP > timedelta(seconds=engine.GRADING_DEADLINE_SECONDS)
    # The queued job is given that limit.
    source = inspect.getsource(engine)
    assert "time_limit=RUN_TIME_LIMIT_SECONDS" in source


@pytest.mark.django_db
def test_a_job_out_of_time_closes_its_rows_charges_nothing_and_reads_interrupted(
    organization,
    workspace,
    user,
    selection,
    gate_passes,
    queued,
    decision_model,
    monkeypatch,
):
    from ee.usage.models.usage import APICallLog

    ask = _launch(selection, organization, workspace, user)
    logs_before = APICallLog.objects.count()
    # The job's time is up before its first grading.
    monkeypatch.setattr(engine, "RUN_TIME_LIMIT_SECONDS", engine.JOB_CLOSE_SECONDS)

    _run_ask(ask)

    assert {(r.state, r.cause) for r in _rows(ask)} == {
        (STATE.INFRASTRUCTURE_ERROR, "not_run")
    }
    assert decision_model.requests == []
    assert APICallLog.objects.count() == logs_before
    ask.refresh_from_db()
    summary = selectors.ask_summary(ask)
    # A system cause: the page reads it as Interrupted, not as the person's stop.
    assert (summary["status"], summary["stop_cause"]) == ("stopped", "not_run")
    assert summary["stop_cause"] != engine.STOPPED_BY_PERSON
    assert summary["pending"] == 0


@pytest.mark.django_db
def test_a_row_the_settle_closed_is_not_graded_afterwards(
    organization, workspace, user, selection, gate_passes, queued, decision_model
):
    ask = _launch(selection, organization, workspace, user)
    SimulateEvalResult.objects.filter(ask=ask).update(
        created_at=timezone.now() - engine.SETTLE_AFTER - timedelta(seconds=1)
    )
    engine.settle_ask(ask.id)
    assert {(r.state, r.cause) for r in _rows(ask)} == {
        (STATE.INFRASTRUCTURE_ERROR, "job_ended")
    }

    # A late delivery of the job reaches the rows after the settle.
    outcomes = [grade_row(str(row.id)) for row in _rows(ask)]

    assert outcomes == ["taken", "taken"]
    assert decision_model.requests == []
    assert {(r.state, r.cause, r.claimed_at) for r in _rows(ask)} == {
        (STATE.INFRASTRUCTURE_ERROR, "job_ended", None)
    }


# --- 5: the run's own results -------------------------------------------------------------


def _runs_own_results(run):
    return (
        list(TestExecution._base_manager.filter(id=run.id).values()),
        list(RunTest._base_manager.filter(id=run.run_test_id).values()),
        list(
            CallExecution._base_manager.filter(test_execution=run)
            .order_by("id")
            .values()
        ),
    )


@pytest.mark.django_db
def test_an_ask_graded_to_the_end_leaves_the_runs_own_results_as_they_were(
    organization, workspace, user, run, selection, gate_passes, queued, decision_model
):
    before = _runs_own_results(run)

    ask = _launch(selection, organization, workspace, user)
    _run_ask(ask)

    assert {r.state for r in _rows(ask)} == {STATE.ANSWERED}
    assert _runs_own_results(run) == before


@pytest.mark.django_db
def test_a_stopped_ask_leaves_the_runs_own_results_as_they_were(
    organization, workspace, user, run, selection, gate_passes, queued, decision_model
):
    before = _runs_own_results(run)

    ask = _launch(selection, organization, workspace, user)
    first, _ = _rows(ask)
    decision_model.before = lambda: stop_ask(ask.id)
    grade_row(str(first.id))
    decision_model.before = None
    _run_ask(ask)

    assert {r.state for r in _rows(ask)} == {STATE.ANSWERED, STATE.CANCELLED}
    assert _runs_own_results(run) == before
