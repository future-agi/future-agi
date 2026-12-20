"""The time a grading may start, the time it can take, and the give-up time.

The job's time is worked out from a typed grading (90 seconds): a typed row starts
only before the job's deadline and ends within 90 seconds after it. A configured
eval's grading can take longer (the agent evaluator's own deadline, read from it),
so it starts only while it would still end by the same moment:
``now + its longest time < deadline + 90``. The test is made before each try at the
claim; a row that does not fit is not claimed, not sent to the evaluator, not
charged, and ends as a row past the deadline does.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest

from simulate import ee_boundary
from simulate.models import SimulateEvalResult
from simulate.services import ask_engine as engine
from simulate.services import ask_selection
from simulate.services.ask_engine import configured_eval
from simulate.services.ask_selection import LaunchRefused, Question
from simulate.tests import test_ask_configured_eval as configured
from simulate.tests import test_ask_engine as typed

pytest.importorskip("ee.evals.llm.agent_evaluator.evaluator")

# Fixtures shared with the other ask tests, bound here by name.
_launch = typed._launch
_rows = typed._rows
_grade_on_one_thread = typed._grade_on_one_thread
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
_settle_not_queued = typed._settle_not_queued
agent_model = configured.agent_model
_agent_template = configured._agent_template

STATE = SimulateEvalResult.State
TYPED = engine.GRADING_DEADLINE_SECONDS
JOB_DEADLINE = 10_000.0


class Clock:
    """``time.monotonic`` and ``time.sleep`` of the engine, held by the test."""

    def __init__(self, now):
        self.now = now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    held = Clock(JOB_DEADLINE - 1000)
    monkeypatch.setattr(engine.time, "monotonic", held.monotonic)
    monkeypatch.setattr(engine.time, "sleep", held.sleep)
    return held


@pytest.fixture
def graded(monkeypatch):
    """Every claim the engine makes: a stand-in for grade_row that records its try."""
    tries = []
    outcomes = []

    def grade_row(row_id):
        tries.append(row_id)
        return outcomes.pop(0) if outcomes else "done"

    monkeypatch.setattr(engine, "grade_row", grade_row)
    return type("Tries", (), {"rows": tries, "outcomes": outcomes})()


# --- the late-start rule --------------------------------------------------------------

LONG = 661.0  # only a fixture's number: the engine reads the real one


@pytest.mark.parametrize(
    ("now_from_deadline", "starts"),
    [
        # A configured row starts only while now + longest < deadline + typed time.
        (TYPED - LONG - 1, True),
        (TYPED - LONG - 0.001, True),
        (TYPED - LONG, False),
        (TYPED - LONG + 0.001, False),
        (1, False),
    ],
)
def test_a_longer_row_starts_only_while_it_would_end_with_the_last_typed_one(
    clock, graded, now_from_deadline, starts
):
    clock.now = JOB_DEADLINE + now_from_deadline

    outcome = engine._grade_when_free("row", JOB_DEADLINE, longest=LONG)

    assert outcome == ("done" if starts else "not_run")
    assert graded.rows == (["row"] if starts else [])


@pytest.mark.parametrize(
    ("now_from_deadline", "starts"),
    [(-1, True), (-0.001, True), (0, False), (1, False)],
)
def test_a_typed_row_starts_before_the_deadline_as_it_always_did(
    clock, graded, now_from_deadline, starts
):
    clock.now = JOB_DEADLINE + now_from_deadline

    # No time given is the typed row's: the same rule, the same instant.
    assert engine._grade_when_free("row", JOB_DEADLINE) == (
        "done" if starts else "not_run"
    )
    assert graded.rows == (["row"] if starts else [])
    clock.now = JOB_DEADLINE + now_from_deadline
    assert engine._grade_when_free("row", JOB_DEADLINE, longest=TYPED) == (
        "done" if starts else "not_run"
    )


def test_the_rule_is_tested_again_each_time_round_the_wait_for_a_place(clock, graded):
    """The row fits when it first asks, then waits for a place across re-queued
    deliveries; by the time a place is free it would end too late, and it is not
    claimed."""
    graded.outcomes[:] = ["busy", "busy", "busy", "busy", "busy", "busy", "done"]
    latest_start = JOB_DEADLINE + TYPED - LONG
    clock.now = latest_start - 5

    delay = engine.BUSY_WAIT_SECONDS
    outcome = engine._grade_when_free("row", JOB_DEADLINE, longest=LONG)
    while outcome == "busy":
        clock.now += delay
        delay = min(delay * 2, engine.MAX_BUSY_WAIT_SECONDS)
        outcome = engine._grade_when_free("row", JOB_DEADLINE, longest=LONG)

    assert outcome == "not_run"
    # Tried while it still fit (2 s, 4 s: the third wait is past the latest start).
    assert 1 <= len(graded.rows) < 7
    assert clock.now >= latest_start


@pytest.mark.django_db
def test_a_configured_row_that_does_not_fit_is_not_claimed_sent_or_charged(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    agent_model,
    clock,
):
    from ee.usage.models.usage import APICallLog

    template = _agent_template(organization, workspace, user)
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        configured_eval("c1", template, modality="voice"),
    )
    row = _rows(ask)[0]
    longest = ee_boundary.agent_run_deadline_seconds()
    assert longest > TYPED
    clock.now = JOB_DEADLINE + TYPED - longest  # not before the latest start

    outcome = engine._grade_one(str(row.id), JOB_DEADLINE)

    assert outcome == "not_run"
    row.refresh_from_db()
    assert (row.state, row.claimed_at) == (STATE.PENDING, None)
    assert agent_model.requests == []
    assert APICallLog.objects.filter(organization=organization).count() == 0


@pytest.mark.django_db
def test_a_configured_row_that_just_fits_is_claimed_and_graded(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    agent_model,
    clock,
):
    template = _agent_template(organization, workspace, user)
    ask = _launch(
        selection,
        organization,
        workspace,
        user,
        configured_eval("c1", template, modality="voice"),
    )
    row = _rows(ask)[0]
    longest = ee_boundary.agent_run_deadline_seconds()
    clock.now = JOB_DEADLINE + TYPED - longest - 0.5

    outcome = engine._grade_one(str(row.id), JOB_DEADLINE)

    assert outcome == "done"
    row.refresh_from_db()
    assert row.state == STATE.ANSWERED, row.reason
    assert len(agent_model.requests) == 1


@pytest.mark.django_db
def test_a_typed_row_just_before_the_deadline_is_graded_as_before(
    organization, workspace, user, selection, gate_passes, queued, decision_model, clock
):
    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]
    clock.now = JOB_DEADLINE - 0.5

    assert engine._grade_one(str(row.id), JOB_DEADLINE) == "done"

    row.refresh_from_db()
    assert row.state == STATE.ANSWERED
    assert len(decision_model.requests) == 1


@pytest.mark.django_db
def test_a_typed_row_at_the_deadline_is_not_graded_as_before(
    organization, workspace, user, selection, gate_passes, queued, decision_model, clock
):
    ask = _launch(selection, organization, workspace, user)
    row = _rows(ask)[0]
    clock.now = JOB_DEADLINE

    assert engine._grade_one(str(row.id), JOB_DEADLINE) == "not_run"

    row.refresh_from_db()
    assert (row.state, row.claimed_at) == (STATE.PENDING, None)
    assert decision_model.requests == []


@pytest.mark.django_db
def test_the_longest_time_of_a_row_is_read_from_the_gates_own_function(
    organization,
    workspace,
    user,
    selection,
    agent_version,
    gate_passes,
    queued,
    decision_model,
):
    """A configured row's time is the boundary's answer, whatever it is, and a typed
    row's is the typed deadline: nothing is written into the engine."""
    template = _agent_template(organization, workspace, user)
    configured_ask = _launch(
        selection,
        organization,
        workspace,
        user,
        configured_eval("c1", template, modality="voice"),
    )
    typed_ask = _launch(selection, organization, workspace, user)

    with patch("simulate.ee_boundary.agent_run_deadline_seconds", return_value=1234.5):
        assert (
            engine._longest_grading_seconds(str(_rows(configured_ask)[0].id)) == 1234.5
        )
        assert engine._longest_grading_seconds(str(_rows(typed_ask)[0].id)) == TYPED
    assert engine._longest_grading_seconds(str(_rows(configured_ask)[0].id)) == (
        ee_boundary.agent_run_deadline_seconds()
    )


# --- no fallback to the typed time ----------------------------------------------------


@pytest.mark.parametrize("reported", [None, 0, 0.0, -1])
def test_a_configured_question_is_refused_not_held_to_the_typed_time(reported):
    configured_question = Question(
        name="q", kinds=(), decision_model="", priced_by_use=True
    )

    with patch(
        "simulate.ee_boundary.agent_run_deadline_seconds", return_value=reported
    ):
        with pytest.raises(LaunchRefused) as refused:
            ask_selection.grading_deadline_seconds(configured_question)

    assert refused.value.code == ask_selection.AGENT_EVALUATOR_UNAVAILABLE


def test_a_configured_question_is_held_to_the_evaluators_own_time_and_a_typed_one_to_its_own():
    configured_question = Question(
        name="q", kinds=(), decision_model="", priced_by_use=True
    )
    typed_question = Question(name="q", kinds=(), decision_model="m")

    with patch("simulate.ee_boundary.agent_run_deadline_seconds", return_value=300.0):
        assert ask_selection.grading_deadline_seconds(configured_question) == 300.0
        assert (
            ask_selection.grading_deadline_seconds(typed_question)
            == ask_selection.TYPED_GRADING_DEADLINE_SECONDS
        )


def test_no_typed_time_is_a_default_for_a_question_that_is_not_typed():
    import inspect

    assert "or TYPED_GRADING_DEADLINE_SECONDS" not in inspect.getsource(
        ask_selection.grading_deadline_seconds
    )


# --- the give-up time -----------------------------------------------------------------


@pytest.mark.parametrize("priced_by_use", [True, False])
def test_the_give_up_for_a_claimed_row_outlasts_the_longest_deadline_and_the_margin(
    priced_by_use,
):
    """A claim is called dead only after its longest possible grading and
    ``SETTLE_MARGIN``, for either kind of question."""
    question = Question(
        name="q", kinds=(), decision_model="m", priced_by_use=priced_by_use
    )
    longest = ask_selection.grading_deadline_seconds(question)

    assert engine.GRADING_GIVE_UP > timedelta(seconds=longest) + engine.SETTLE_MARGIN


def test_the_give_up_is_above_the_longest_deadline_of_any_question():
    longest = max(
        ask_selection.grading_deadline_seconds(
            Question(name="q", kinds=(), decision_model="m", priced_by_use=by_use)
        )
        for by_use in (True, False)
    )

    assert engine.GRADING_GIVE_UP - timedelta(seconds=longest) > engine.SETTLE_MARGIN
