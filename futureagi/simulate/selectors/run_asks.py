"""A run's asks, read for its page: the asks whose selection names the run, each
with requested and the six counts per question, and one row per call and question
naming the call the way the run's table does."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from django.db.models import Q, QuerySet

from simulate.models.ask import SimulateAsk
from simulate.models.eval_result_store import SimulateEvalResult
from simulate.models.test_execution import TestExecution
from simulate.services import ask_engine
from simulate.services.ask_selection import (
    UNTITLED_SCENARIO as UNTITLED_SCENARIO,
)
from simulate.services.ask_selection import (
    format_call_label,
)


def asks_of_run(
    execution: TestExecution, *, organization: Any, workspace_id: Any
) -> QuerySet[SimulateAsk]:
    """The asks kept in this organisation and workspace whose selection names the run.

    A run's asks are found by a match inside the ask's stored selection (its
    ``description.run_ids``, a JSON containment test), not by a column: there is
    no run key on ``simulate_ask``. That is acceptable at today's sizes (an
    organisation and workspace filter first); if this list gets slow, a run column
    with an index is the fix."""
    return SimulateAsk._base_manager.filter(
        organization=organization,
        workspace_id=workspace_id,
        selection__description__run_ids__contains=[str(execution.id)],
    ).select_related("asked_by")


def ask_summaries(asks: Sequence[SimulateAsk]) -> list[dict[str, Any]]:
    """Each ask's summary, its counts read for all of them in one query."""
    counts = ask_engine.results_counts(asks)
    return [ask_summary(ask, counts=counts[ask.id]) for ask in asks]


def ask_summary(
    ask: SimulateAsk, *, counts: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    if counts is None:
        counts = ask_engine.result_counts(ask)
    selection = ask.selection or {}
    description = selection.get("description") or {}
    asked_by = ask.asked_by
    return {
        "id": ask.id,
        "status": ask.status,
        "stop_cause": ask.stop_cause,
        "created_at": ask.created_at,
        "asked_by": (getattr(asked_by, "name", "") or asked_by.email)
        if asked_by is not None
        else None,
        "selection_kind": selection.get("kind") or "",
        "note": description.get("note") or "",
        "requested": len(selection.get("call_ids") or []),
        # Rows not yet closed, over every question. A stopped ask's claimed rows
        # still land, so the page reads until this is 0, not until the status
        # leaves running.
        "pending": sum(one["pending"] for one in counts.values()),
        "credits_estimate": ask.credits_estimate,
        "questions": [
            {
                "key": question["key"],
                "name": question["name"],
                "answer_type": question["answer_type"],
                "labels": question.get("labels") or [],
                "kinds": [kind for _, kind in question.get("inputs") or []],
                "configured_eval": _configured_eval(question),
                "counts": counts[question["key"]],
            }
            for question in ask.questions
        ],
    }


def _configured_eval(question: Mapping[str, Any]) -> dict[str, Any] | None:
    """The eval a configured question ran, what each input read by kind, and the run
    config settings that were applied; None for a typed question."""
    if not question.get("configured"):
        return None
    has_applied_config = "runtime_config" in question
    return {
        "name": question["name"],
        "eval_config_id": (
            question.get("eval_config_id") if has_applied_config else None
        ),
        "mapping": dict(question.get("inputs") or []),
        "applied_settings": (
            question.get("applied_settings") if has_applied_config else None
        ),
    }


def ask_rows(ask: SimulateAsk) -> list[dict[str, Any]]:
    """The ask's own rows, in the order the calls were picked and the questions
    asked. A row whose call or run is deleted is left out."""
    rows = SimulateEvalResult._base_manager.filter(
        # An ask kept with no workspace matches rows kept with none.
        Q(workspace_id=ask.workspace_id),
        ask=ask,
        origin=SimulateEvalResult.Origin.ASK,
        organization_id=ask.organization_id,
        call_execution__deleted=False,
        call_execution__test_execution__deleted=False,
        call_execution__test_execution__run_test__deleted=False,
    ).values(
        "call_execution_id",
        "call_execution__test_execution_id",
        "call_execution__scenario__name",
        "call_execution__call_metadata__harness_scenario_key",
        "call_execution__call_metadata__harness_trial_index",
        "question_key",
        "state",
        "cause",
        "label",
        "score",
        "confidence",
        "reason",
        "finished_at",
    )
    call_order = {
        call_id: index
        for index, call_id in enumerate((ask.selection or {}).get("call_ids") or [])
    }
    question_order = {
        question["key"]: index for index, question in enumerate(ask.questions)
    }
    ordered = sorted(
        rows,
        key=lambda row: (
            call_order.get(str(row["call_execution_id"]), len(call_order)),
            question_order.get(row["question_key"], len(question_order)),
        ),
    )
    return [
        {
            **{
                key: value
                for key, value in row.items()
                if not key.startswith("call_execution__")
            },
            "reason": ask_engine.format_ask_reason(row["reason"], label=row["label"]),
            "test_execution_id": row["call_execution__test_execution_id"],
            "call_name": _call_name(row),
        }
        for row in ordered
    ]


def _call_name(row: Mapping[str, Any]) -> str:
    """The call as the run's table names it: its scenario, and its trial."""
    return format_call_label(
        harness_scenario_key=row["call_execution__call_metadata__harness_scenario_key"],
        scenario_name=row["call_execution__scenario__name"],
        trial_index=row["call_execution__call_metadata__harness_trial_index"],
    )
