"""The conditions an ask over a run's saved calls ships under that need neither
the database nor ``ee/``, so they run in the open build's lane too.

The answer table holds only what the ask code writes or reads; its migration is
new and needs no ``ee`` app; a run's asks are found inside the stored selection.
An ask is bounded by its gradings, calls, questions and categories, and its job's
time limit and settle delay are worked out from those limits. The behaviour
under those limits (stop, time-out, settle, the run left alone) is in
``test_run_ask_stop``.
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

from simulate.models import SimulateAsk, SimulateEvalResult
from simulate.selectors import run_asks as selectors
from simulate.services import ask_engine as engine
from simulate.services import ask_selection
from simulate.services.ask_selection import (
    LaunchRefused,
    Question,
    SelectionRefused,
)
from simulate.services.call_evidence import Kind

SIMULATE = Path(engine.__file__).resolve().parents[1]

# --- 1a: the answer table's columns ----------------------------------------------------

BASE_COLUMNS = {"created_at", "updated_at", "deleted", "deleted_at"}
# Each column, the ask code that writes it and the code that reads it.
ANSWER_COLUMNS = {
    "id": ("ask_engine.launch_ask", "everything"),
    "organization": ("ask_engine.launch_ask", "ask_engine._claim, selectors.ask_rows"),
    "workspace": ("ask_engine.launch_ask", "selectors.ask_rows"),
    "origin": ("ask_engine.launch_ask", "ask_engine._claim, selectors.ask_rows"),
    "call_execution": ("ask_engine.launch_ask", "ask_engine, selectors.ask_rows"),
    "question_key": ("ask_engine.launch_ask", "ask_engine.results_counts"),
    "question_definition": ("ask_engine.launch_ask", "ask_engine._grade, _close_dead"),
    "state": ("ask_engine (every close)", "ask_engine, selectors"),
    "cause": ("ask_engine (every close)", "selectors.ask_rows"),
    "label": ("ask_engine._grade", "ask_engine.results_counts, selectors"),
    "score": ("ask_engine._grade", "selectors.ask_rows"),
    "reason": ("ask_engine._grade", "selectors.ask_rows"),
    "ask": ("ask_engine.launch_ask", "ask_engine, selectors"),
    "confidence": ("ask_engine._grade", "selectors.ask_rows"),
    "evidence": ("ask_engine._grade", "none"),
    "evaluator_log_id": ("ask_engine._grade, _close_dead", "ask_engine._write"),
    "claimed_at": ("ask_engine._claim", "ask_engine (claims and closes)"),
    "finished_at": ("ask_engine (every close)", "selectors.ask_rows"),
}


# The other origin's own columns: a run's verdict that grading again replaced.
# Each column, the code that writes it and the code that reads it.
REPLACED_VERDICT_COLUMNS = {
    "replacement_id": (
        "eval_result_store.replaced_verdict_rows",
        "a person: the rows one request kept",
    ),
    "replaced_verdict": ("eval_result_store.replaced_verdict_rows", "person"),
    "replaced_at": ("eval_result_store.replaced_verdict_rows", "person"),
    "replaced_by": ("eval_result_store.replaced_verdict_rows", "person"),
}


def test_the_answer_table_has_only_the_columns_its_two_origins_write_or_read():
    columns = {field.name for field in SimulateEvalResult._meta.concrete_fields}

    assert columns - BASE_COLUMNS == set(ANSWER_COLUMNS) | set(REPLACED_VERDICT_COLUMNS)


def test_every_replaced_verdict_column_is_named_by_its_code():
    source = (SIMULATE / "services/eval_result_store.py").read_text()
    for column in REPLACED_VERDICT_COLUMNS:
        assert column in source, column


# The ask table: each column, the code that writes it and what reads it. A column
# no code reads stays only where it cannot be worked out later and a person reads
# it when an answer or a charge is questioned.
ASK_COLUMNS = {
    "id": ("ask_engine.launch_ask", "everything"),
    "organization": ("ask_engine.launch_ask", "selectors, views"),
    "workspace": ("ask_engine.launch_ask", "selectors, views"),
    "selection": ("ask_engine.launch_ask", "ask_engine, selectors.asks_of_run"),
    "questions": ("ask_engine.launch_ask", "ask_engine, serializers"),
    "shown": (
        "ask_engine.launch_ask, _job_started (the job's first start)",
        "person: the check behind a charge; ask_engine.settle_ask",
    ),
    "credits_estimate": ("ask_engine.launch_ask", "serializers"),
    "asked_by": ("ask_engine.launch_ask", "serializers"),
    "status": ("ask_engine._finish, _stop_ask", "ask_engine, selectors"),
    "stop_cause": ("ask_engine._stop_ask", "serializers"),
    "engine_run_id": (
        "ask_engine._queue, _queue_again",
        "person: the ask's link to its job",
    ),
    "launch_key": ("ask_engine.launch_ask", "views (a repeated launch)"),
}


def test_the_ask_table_has_only_the_columns_the_ask_code_writes_or_a_person_reads():
    columns = {field.name for field in SimulateAsk._meta.concrete_fields}

    assert columns - BASE_COLUMNS == set(ASK_COLUMNS)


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

MIGRATION = "simulate.migrations.0140_simulate_ask_and_eval_result"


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


TYPED = Question("Typed", (Kind.TRANSCRIPT,), "jev-latest")
CONFIGURED = Question(
    "Configured", (Kind.TRANSCRIPT,), "turing_large", priced_by_use=True
)


def _agent_deadline(seconds):
    return patch(
        "simulate.ee_boundary.agent_run_deadline_seconds", return_value=seconds
    )


def test_each_question_has_its_own_deadline_read_in_one_place():
    with _agent_deadline(600.0):
        assert ask_selection.grading_deadline_seconds(TYPED) == (
            ask_selection.TYPED_GRADING_DEADLINE_SECONDS
        )
        assert ask_selection.grading_deadline_seconds(CONFIGURED) == 600.0
    with _agent_deadline(None):
        # Where the agent evaluator is absent nothing configured runs: it is refused,
        # never held to the typed time.
        with pytest.raises(LaunchRefused) as refused:
            ask_selection.grading_deadline_seconds(CONFIGURED)
        assert refused.value.code == ask_selection.AGENT_EVALUATOR_UNAVAILABLE


@pytest.mark.parametrize(
    ("calls_", "questions", "refused"),
    [
        (150, [CONFIGURED], False),
        (151, [CONFIGURED], True),
        # A mix is summed: 600 + the typed question's own deadline, for each call.
        (130, [TYPED, CONFIGURED], False),
        (131, [TYPED, CONFIGURED], True),
        # Typed questions alone fit exactly as many gradings as before.
        (200, [TYPED] * 5, False),
    ],
)
def test_gradings_that_cannot_fit_the_jobs_time_at_their_own_deadlines_are_refused(
    calls_, questions, refused
):
    with _agent_deadline(600.0):
        if not refused:
            ask_selection._refuse_too_long(calls_, questions)
            return
        with pytest.raises(LaunchRefused) as raised:
            ask_selection._refuse_too_long(calls_, questions)
    assert raised.value.code == "too_long"
    assert "most" in raised.value.message


def test_the_selection_allows_the_grading_time_the_job_is_given():
    places = engine.MAX_GRADING_AT_ONCE_PER_ORG
    job_grading_time = engine.RUN_TIME_LIMIT_SECONDS - engine.JOB_CLOSE_SECONDS
    assert job_grading_time * places == ask_selection.MAX_GRADING_SECONDS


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
