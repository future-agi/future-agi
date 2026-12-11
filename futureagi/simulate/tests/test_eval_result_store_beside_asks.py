"""A kept verdict shares the results table with an ask's answers and changes none of them.

The ask engine finds its rows by the ask alone. A replaced verdict carries no ask,
so on the same call and under the same question key it is never one of an ask's
rows, counts or claims, and the ask's summary counts no state of its own.

Only the decision model's network call is faked, as in ``test_ask_engine``.
"""

from __future__ import annotations

import uuid

import pytest
from django.utils import timezone

from simulate.models import SimulateEvalResult
from simulate.services import ask_engine as engine
from simulate.services.ask_engine import grade_row, result_counts

# Importing the typed question's tests skips this module where ee/ is absent: the
# grading runs the real decision-model evaluator and its billing, which ship there.
from simulate.tests import test_ask_engine as typed

STATE = SimulateEvalResult.State

_launch = typed._launch
_rows = typed._rows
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


def _kept_beside(ask, call, organization, workspace):
    return SimulateEvalResult.objects.create(
        origin=SimulateEvalResult.Origin.REPLACED_OWN_SCORE,
        replacement_id=uuid.uuid4(),
        call_execution=call,
        question_key=ask.questions[0]["key"],
        state=STATE.ANSWERED,
        label="Failed",
        replaced_verdict={"output": "Failed", "status": "completed"},
        replaced_at=timezone.now(),
        organization=organization,
        workspace=workspace,
    )


@pytest.mark.django_db
def test_a_kept_verdict_on_the_same_call_changes_no_ask_row_count_or_claim(
    organization,
    workspace,
    user,
    calls,
    selection,
    gate_passes,
    queued,
    decision_model,
):
    ask = _launch(selection, organization, workspace, user)
    rows = [row.id for row in _rows(ask)]
    counts = result_counts(ask)

    kept = _kept_beside(ask, calls[0], organization, workspace)

    assert [row.id for row in _rows(ask)] == rows
    assert result_counts(ask) == counts

    for row_id in rows:
        grade_row(str(row_id))
    [graded] = result_counts(ask).values()
    assert (
        sum(graded[state.value] for state in engine.COUNTED_STATES)
        == graded["requested"]
        == 2
    )
    kept.refresh_from_db()
    assert (kept.state, kept.label, kept.claimed_at, kept.ask_id) == (
        STATE.ANSWERED,
        "Failed",
        None,
        None,
    )


@pytest.mark.django_db
def test_the_ask_summary_counts_no_state_only_a_kept_verdict_has(
    organization, workspace, user, selection, gate_passes, queued
):
    ask = _launch(selection, organization, workspace, user)

    [counts] = result_counts(ask).values()

    assert set(counts) == {
        "requested",
        *(state.value for state in engine.COUNTED_STATES),
        "pending",
        "calls_gone",
        "rate",
    }
    assert STATE.UNMAPPED.value not in counts
