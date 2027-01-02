"""An ask's selection, frozen at asking, and the check before it launches.

Four ways to select (runs, chosen calls, a scenario group, a filter) become one
thing: an ordered list of call ids with the user's own description, who asked
and when. It is never worked out again. ``FrozenSelection.as_json()`` is what the
ask stores.

Before launch, every call is read for the kinds each question lists, and the
counts by kind and cause are shown. The launch then passes Instant Eval's gate
or is refused with the reason: every ask needs the Instant Eval capability; a
typed question also needs the organisation's key for its decision model and
credits, and a configured eval needs the agent evaluator's code in the build, agent
evals and usage left. Nothing here
calls an evaluator or spends anything.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import structlog
from django.db.models import Q

from simulate.constants.hosted_harness import SCENARIO_KEY
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services.call_evidence import (
    CallDeleted,
    CallNotInWorkspace,
    Cause,
    Kind,
    State,
    in_workspace,
    read_call_evidence,
)
from tfc.utils.evaluation_denials import record_usage_limit_denial

logger = structlog.get_logger(__name__)

# An ask over more calls is refused with the count.
MAX_CALLS = 500
# The number of questions Instant Eval takes in one run.
MAX_QUESTIONS = 5
# An ask grades at most this many answers (calls times questions): 500 calls take
# up to 2 questions, 200 calls take 5. The ask's job time limit is worked out from
# it (``ask_engine.RUN_TIME_LIMIT_SECONDS``). Raising it needs measured grading
# times from real asks.
MAX_GRADINGS = 1000
# One grading of a typed question, at its longest: the decision model's client caps
# its total time, retries included, at min(JEV_TOTAL_DEADLINE, 90) seconds
# (ee/jev/client.py). Reading the call's evidence comes on top, so this is an
# estimate, not a measurement.
TYPED_GRADING_DEADLINE_SECONDS = 90
# The grading time an ask has, summed over its gradings: MAX_GRADINGS gradings of a
# typed question, each at its deadline. The job's time limit
# (``ask_engine.RUN_TIME_LIMIT_SECONDS``) is this over the organisation's places at
# once, plus the time kept back to close. An ask whose questions would need more is
# refused (``_refuse_too_long``), so the job's time does not grow with the questions.
MAX_GRADING_SECONDS = MAX_GRADINGS * TYPED_GRADING_DEADLINE_SECONDS


def _limits() -> str:
    """Both limits, said together in each refusal over either."""
    return (
        f"An ask takes at most {MAX_CALLS} calls and grades at most "
        f"{MAX_GRADINGS:,} answers (calls times questions)"
    )


# A call may be selected once it has finished, whatever its outcome.
FINISHED_CALL_STATUSES = frozenset(
    {
        CallExecution.CallStatus.COMPLETED,
        CallExecution.CallStatus.FAILED,
        CallExecution.CallStatus.CANCELLED,
    }
)
NOT_FOUND = "Some of the selected runs or calls can't be found in this workspace."
AI_PROVIDERS_SETTINGS_PATH = "/dashboard/settings/ai-providers"


class SelectionKind(StrEnum):
    RUNS = "runs"
    CALLS = "calls"
    SCENARIOS = "scenarios"
    FILTER = "filter"


class SelectionRefused(Exception):
    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


class LaunchRefused(SelectionRefused):
    """The ask cannot launch; nothing has been spent."""


@dataclass(frozen=True)
class Question:
    name: str
    kinds: tuple[Kind, ...]
    decision_model: str
    # Billed on the tokens it uses (a platform eval), so it has no price per answer
    # before it runs, and no decision model's key to check.
    priced_by_use: bool = False


@dataclass(frozen=True)
class FrozenSelection:
    kind: SelectionKind
    call_ids: tuple[str, ...]
    description: dict[str, Any]
    agent_definition_id: str
    organization_id: str
    workspace_id: str | None
    asked_by_id: str | None = None
    asked_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def as_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "call_ids": list(self.call_ids),
            "description": self.description,
            "agent_definition_id": self.agent_definition_id,
            "organization_id": self.organization_id,
            "workspace_id": self.workspace_id,
            "asked_by_id": self.asked_by_id,
            "asked_at": self.asked_at,
        }


# --- freezing -----------------------------------------------------------------------


def freeze_selection(
    *,
    kind: SelectionKind,
    organization_id: Any,
    workspace_id: Any,
    run_ids: Sequence[Any],
    note: str = "",
    call_ids: Sequence[Any] = (),
    scenario_ids: Sequence[Any] = (),
    filters: dict[str, Any] | None = None,
    asked_by_id: Any = None,
) -> FrozenSelection:
    """The calls a person picked, as an ordered list, or a refusal saying why."""
    try:
        kind = SelectionKind(kind)
    except ValueError:
        raise SelectionRefused(
            "bad_kind",
            "Calls can be selected by run, by call, by scenario or by filter.",
        ) from None
    # What a person sends is bounded before any of it is read or kept.
    if len(dict.fromkeys(str(one) for one in run_ids)) > MAX_CALLS:
        raise SelectionRefused(
            "too_many_runs",
            f"An ask can take calls from at most {MAX_CALLS} runs.",
            count=len(run_ids),
        )
    if kind == SelectionKind.CALLS:
        _refuse_too_many(len(call_ids))
    if len(scenarios := dict.fromkeys(str(one) for one in scenario_ids)) > MAX_CALLS:
        raise SelectionRefused(
            "too_many_scenarios",
            f"An ask can take calls of at most {MAX_CALLS} scenarios.",
            count=len(scenarios),
        )
    runs = _runs(run_ids, organization_id, workspace_id)
    description: dict[str, Any] = {
        "kind": kind.value,
        "run_ids": [str(run.id) for run in runs],
        "note": note,
    }
    if kind == SelectionKind.RUNS:
        _refuse_too_many(_calls_where(runs, Q()).count())
        calls = _calls_of(runs, Q())
    elif kind == SelectionKind.CALLS:
        description["call_ids"] = [str(one) for one in call_ids]
        calls = _chosen_calls(runs, call_ids)
    elif kind == SelectionKind.SCENARIOS:
        description["scenario_ids"] = [str(one) for one in scenario_ids]
        calls = _scenario_calls(runs, scenario_ids)
    else:
        description["filters"], calls = _filtered_calls(runs, filters or {})

    if not calls:
        raise SelectionRefused("empty", "No calls match this selection.")
    unfinished = [call for call in calls if call.status not in FINISHED_CALL_STATUSES]
    if unfinished:
        raise SelectionRefused(
            "not_finished",
            f"{len(unfinished)} of the {len(calls)} selected calls "
            f"{'hasn' if len(unfinished) == 1 else 'haven'}'t finished yet. "
            "Try again in a moment.",
            unfinished=len(unfinished),
        )
    _refuse_too_many(len(calls))
    return FrozenSelection(
        kind=kind,
        call_ids=tuple(str(call.id) for call in calls),
        description=description,
        agent_definition_id=_one_agent(runs),
        organization_id=str(organization_id),
        workspace_id=None if workspace_id is None else str(workspace_id),
        asked_by_id=None if asked_by_id is None else str(asked_by_id),
    )


def _refuse_too_many(count: int) -> None:
    if count > MAX_CALLS:
        raise SelectionRefused(
            "too_many_calls",
            f"{_limits()}; this selection has {count} calls.",
            count=count,
        )


def _refuse_too_many_gradings(calls: int, questions: int) -> None:
    """Refused before anything is read: the gradings are the selection's calls
    times its questions, whatever each call holds."""
    if calls * questions > MAX_GRADINGS:
        raise LaunchRefused(
            "too_many_gradings",
            f"{_limits()}; this one is {calls} calls times {questions} "
            f"questions, {calls * questions:,} answers.",
            calls=calls,
            questions=questions,
            gradings=calls * questions,
        )


AGENT_EVALUATOR_UNAVAILABLE = "AGENT_EVALUATOR_UNAVAILABLE"


def refuse_without_agent_evaluator() -> None:
    """Refuses where the agent evaluator's code is not in the build: a configured
    eval is graded by it, and without it each row would fail on a stub. Asked first,
    before the plan or usage, as the decision model's code is for a typed question.
    Raised before any row is written."""
    from simulate.ee_boundary import agent_evaluator_present

    if not agent_evaluator_present():
        raise LaunchRefused(
            AGENT_EVALUATOR_UNAVAILABLE,
            "A configured evaluation needs the enterprise folder, which isn't in "
            "this build. Typed questions don't.",
        )


def grading_deadline_seconds(question: Question) -> float:
    """The longest one grading of ``question`` can take: the one place its deadline
    is read from. A typed question runs on the decision model. A configured one runs
    on the agent evaluator, whose own deadline is read from it through the boundary,
    not copied."""
    if question.priced_by_use:
        from simulate.ee_boundary import agent_run_deadline_seconds

        seconds = agent_run_deadline_seconds()
        if not seconds or seconds <= 0:
            # No deadline to hold the ask to: the evaluator is absent (a configured
            # eval is not offered then) or reports none. A shorter typed one would
            # let the ask over-run, so there is no fallback: the ask is refused.
            refuse_without_agent_evaluator()
            raise LaunchRefused(
                AGENT_EVALUATOR_UNAVAILABLE,
                "The agent evaluator reports no time limit, so a configured "
                "evaluation can't be held to the ask's time.",
            )
        return seconds
    return TYPED_GRADING_DEADLINE_SECONDS


def _refuse_too_long(calls: int, questions: Sequence[Question]) -> None:
    """Refused before anything is read: with every grading at its own question's
    deadline, the ask must fit the grading time a job has."""
    per_call = sum(grading_deadline_seconds(question) for question in questions)
    if calls * per_call > MAX_GRADING_SECONDS:
        fits = int(MAX_GRADING_SECONDS // per_call) if per_call else 0
        raise LaunchRefused(
            "too_long",
            f"These questions can take up to {per_call:,.0f} seconds a call to grade, "
            f"and an ask has {MAX_GRADING_SECONDS:,} seconds of grading in all; at "
            f"most {fits:,} calls fit them, and this selection has {calls:,}.",
            calls=calls,
            questions=len(questions),
            fits=fits,
        )


def _runs(run_ids: Sequence[Any], organization_id: Any, workspace_id: Any) -> list:
    ids = _uuids(run_ids)
    # Read by id alone and checked against the asker's tenant below, so the
    # request's workspace context neither widens nor narrows the selection.
    found = {
        str(run.id): run
        for run in TestExecution._base_manager.filter(
            id__in=ids, deleted=False, run_test__deleted=False
        ).select_related("run_test")
    }
    asked = [found.get(str(one)) for one in dict.fromkeys(ids)]
    runs = [run for run in asked if run is not None]
    if (
        not runs
        or len(runs) != len(asked)
        or not all(
            in_workspace(run.run_test, organization_id, workspace_id) for run in runs
        )
    ):
        raise SelectionRefused("not_found", NOT_FOUND)
    return runs


def _uuids(values: Iterable[Any]) -> list[uuid.UUID]:
    ids = []
    for value in values:
        try:
            ids.append(uuid.UUID(str(value)))
        except ValueError:
            raise SelectionRefused("not_found", NOT_FOUND) from None
    return ids


def _calls_where(runs: list, where: Q) -> Any:
    return CallExecution._base_manager.filter(
        where, test_execution_id__in=[run.id for run in runs], deleted=False
    )


def _calls_of(runs: list, where: Q) -> list[CallExecution]:
    """The runs' calls matching ``where``, run by run in the order picked."""
    rows = (
        _calls_where(runs, where)
        .only("id", "status", "test_execution_id")
        .order_by("created_at", "id")
    )
    by_run: dict[Any, list[CallExecution]] = {run.id: [] for run in runs}
    for call in rows:
        by_run[call.test_execution_id].append(call)
    return [call for run in runs for call in by_run[run.id]]


def _chosen_calls(runs: list, call_ids: Sequence[Any]) -> list[CallExecution]:
    ids = list(dict.fromkeys(_uuids(call_ids)))
    found = {call.id: call for call in _calls_of(runs, Q(id__in=ids))}
    if len(found) != len(ids):
        raise SelectionRefused("not_found", NOT_FOUND)
    return [found[one] for one in ids]


def _scenario_calls(runs: list, scenario_ids: Sequence[Any]) -> list[CallExecution]:
    ids = _uuids(scenario_ids)
    # A hosted trial names its scenario; its call's own scenario row may be shared.
    where = Q(hosted_harness_execution__source_scenario__scenario_id__in=ids) | Q(
        hosted_harness_execution__isnull=True, scenario_id__in=ids
    )
    _refuse_too_many(_calls_where(runs, where).count())
    return _calls_of(runs, where)


def _filtered_calls(
    runs: list, filters: Any
) -> tuple[dict[str, Any], list[CallExecution]]:
    """The filter as validated, and the calls it matches now, in the page's order."""
    from simulate.services.run_results_v3_queries import (
        apply_run_call_query,
        run_calls_queryset,
    )

    # The run page's own filter serializer, imported where it lives, not copied.
    from simulate.views.run_results_v3 import RunCallFiltersSerializer

    query = RunCallFiltersSerializer(data={"filters": filters})
    if not query.is_valid():
        raise SelectionRefused(
            "bad_filter",
            "This filter can't be used to select calls.",
            errors=query.errors,
        )
    ids: list[Any] = []
    for run in runs:
        matched = apply_run_call_query(run_calls_queryset(run), query.validated_data)
        # One past what an ask can take is enough to refuse; the rest is not read.
        ids.extend(matched.values_list("id", flat=True)[: MAX_CALLS + 1 - len(ids)])
        if len(ids) > MAX_CALLS:
            break
    _refuse_too_many(len(ids))
    found = {call.id: call for call in _calls_of(runs, Q(id__in=ids))}
    return query.validated_data.get("filters") or {}, [
        found[one] for one in ids if one in found
    ]


def _one_agent(runs: list) -> str:
    agents = {
        run.agent_definition_id or run.run_test.agent_definition_id for run in runs
    }
    if None in agents:
        raise SelectionRefused("no_agent", "A selected run has no agent.")
    if len(agents) > 1:
        raise SelectionRefused(
            "more_than_one_agent", "An ask's calls must all be of one agent."
        )
    return str(agents.pop())


# --- the check before launch ---------------------------------------------------------


def check_before_launch(
    selection: FrozenSelection,
    questions: Sequence[Question],
    *,
    organization: Any,
    workspace_id: Any,
) -> dict[str, Any]:
    """For each question, how many calls are ready, unmeasured or not applicable,
    by kind and cause, and the credits the ready ones would cost.

    Each kind's state is read without fetching what is kept elsewhere (world files,
    agent traces), and what every call of a run shares is read once. So "ready"
    means present when checked: the ask's own read may still find an end-of-trial
    world file gone from storage, not JSON, of another schema or over the cap, or
    no traces for the call. Such a call ends unmeasured with that cause, and is not
    charged."""
    questions = _checked_questions(questions)
    if (str(organization.id), None if workspace_id is None else str(workspace_id)) != (
        selection.organization_id,
        selection.workspace_id,
    ):
        # Checked only where it was made, with the same answer as a selection
        # that does not exist.
        raise LaunchRefused("not_found", NOT_FOUND)
    _refuse_too_many_gradings(len(selection.call_ids), len(questions))
    _refuse_too_long(len(selection.call_ids), questions)
    kinds = list(
        dict.fromkeys(kind for question in questions for kind in question.kinds)
    )
    calls = {
        str(call.id): call
        for call in CallExecution._base_manager.filter(
            id__in=list(selection.call_ids),
            deleted=False,
            test_execution__deleted=False,
            test_execution__run_test__deleted=False,
        ).select_related(
            "test_execution__run_test",
            "test_execution__agent_version",
            "agent_version",
            "scenario",
        )
    }
    if gone := len(selection.call_ids) - len(calls):
        raise LaunchRefused(
            "calls_gone",
            f"{gone} of the {len(selection.call_ids)} selected calls "
            f"{'has' if gone == 1 else 'have'} been deleted since the ask was made.",
            gone=gone,
        )
    shared: dict[Any, Any] = {}
    try:
        states = [
            {
                kind: (evidence.state, evidence.cause)
                for kind, evidence in read_call_evidence(
                    calls[call_id],
                    kinds,
                    organization_id=organization.id,
                    workspace_id=workspace_id,
                    shared=shared,
                    states_only=True,
                ).items()
            }
            for call_id in selection.call_ids
        ]
    except CallNotInWorkspace:
        # A run moved to another workspace since the ask was made.
        raise LaunchRefused("not_found", NOT_FOUND) from None
    except CallDeleted:
        raise LaunchRefused(
            "calls_gone",
            "A selected call has been deleted since the ask was made.",
        ) from None
    if unreadable := sum(
        any(cause == Cause.UNREADABLE for _, cause in call.values()) for call in states
    ):
        raise LaunchRefused(
            "evidence_unavailable",
            "Some calls can't be read right now. Please retry in a moment.",
            calls=unreadable,
        )
    labels = _trial_labels(selection.call_ids, calls)
    counted = [_count(question, states, labels) for question in questions]
    priced = [
        one["ready"]
        for question, one in zip(questions, counted, strict=True)
        if not question.priced_by_use
    ]
    return {
        "requested": len(selection.call_ids),
        "questions": counted,
        "answers": sum(one["ready"] for one in counted),
        # The answers with a price per answer; None where they are not billed.
        "credits_estimate": _credits(sum(priced), organization) if priced else None,
        # Questions billed on what they use, with no price before they run.
        "priced_by_use": [q.name for q in questions if q.priced_by_use],
    }


def _checked_questions(questions: Sequence[Question]) -> list[Question]:
    """1 to ``MAX_QUESTIONS`` questions, each reading known kinds, each kind once."""
    refused = LaunchRefused(
        "questions",
        f"An ask takes 1 to {MAX_QUESTIONS} questions, each reading at least one kind.",
    )
    if not 1 <= len(questions) <= MAX_QUESTIONS:
        raise refused
    checked = []
    for question in questions:
        try:
            kinds = tuple(dict.fromkeys(Kind(kind) for kind in question.kinds))
        except ValueError:
            raise refused from None
        if not kinds:
            raise refused
        # Every other field kept as given (a question priced by use stays so).
        checked.append(replace(question, kinds=kinds))
    return checked


UNTITLED_SCENARIO = "Untitled scenario"


def format_call_label(
    *,
    harness_scenario_key: Any = None,
    scenario_name: Any = None,
    trial_index: Any = None,
) -> str:
    """The call as the run's table and ask results name it: its scenario, and its trial."""
    name = harness_scenario_key or scenario_name or UNTITLED_SCENARIO
    return f"{name} · Trial {trial_index}" if trial_index else str(name)


def _trial_labels(
    call_ids: Sequence[str], calls: Mapping[str, CallExecution]
) -> list[str]:
    labels: list[str] = []
    for cid in call_ids:
        call = calls[cid]
        metadata = call.call_metadata if isinstance(call.call_metadata, dict) else {}
        scenario = getattr(call, "scenario", None)
        labels.append(
            format_call_label(
                harness_scenario_key=metadata.get(SCENARIO_KEY),
                scenario_name=getattr(scenario, "name", None),
                trial_index=metadata.get("harness_trial_index"),
            )
        )
    return labels


def _count(
    question: Question,
    states: list[dict],
    labels: Sequence[str] | None = None,
) -> dict[str, Any]:
    by_kind: dict[str, dict[str, Any]] = {
        kind.value: {
            "present": 0,
            "not_applicable": 0,
            "not_captured": Counter(),
            "trials_by_cause": {},
            "not_applicable_trials": [],
        }
        for kind in question.kinds
    }
    ready = unmeasured = not_applicable = 0
    paired = (
        zip(states, labels, strict=True)
        if labels is not None
        else ((call, None) for call in states)
    )
    for call, label in paired:
        seen = [call[kind] for kind in question.kinds]
        for kind, (state, cause) in zip(question.kinds, seen, strict=True):
            row = by_kind[kind.value]
            if state == State.NOT_CAPTURED:
                row["not_captured"][cause.value] += 1
                if label is not None:
                    row["trials_by_cause"].setdefault(cause.value, []).append(label)
            else:
                row[state.value] += 1
                if state == State.NOT_APPLICABLE and label is not None:
                    row["not_applicable_trials"].append(label)
        if any(state == State.NOT_CAPTURED for state, _ in seen):
            unmeasured += 1
        elif any(state == State.NOT_APPLICABLE for state, _ in seen):
            not_applicable += 1
        else:
            ready += 1
    for row in by_kind.values():
        row["not_captured"] = dict(row["not_captured"])
    return {
        "name": question.name,
        "kinds": [kind.value for kind in question.kinds],
        "ready": ready,
        "unmeasured": unmeasured,
        "not_applicable": not_applicable,
        "by_kind": by_kind,
    }


def _credits(answers: int, organization: Any = None) -> float | None:
    """What the answers cost on Instant Eval's price, or None where it is not billed."""
    from tracer.services import instant_eval_run

    try:
        rate = (
            instant_eval_run.credits_per_answer_for_org(organization)
            if organization is not None
            else instant_eval_run.credits_per_answer()
        )
    except instant_eval_run.CreditCheckUnavailable:
        return None
    return None if rate is None else round(answers * rate, 2)


# --- the gate ---------------------------------------------------------------------------


def launch_gate(
    *,
    organization: Any,
    workspace_id: Any,
    questions: Sequence[Question],
    answers: int,
    priced_answers: int | None = None,
) -> None:
    """The checks before a launch: refuses with the reason, else None.
    ``priced_answers`` are the answers with a price per answer (all of them when not
    given); a question priced by use gets the shared evaluator's checks instead of a
    key and credits. Nothing is spent or kept here; a key that is read is dropped at
    once."""
    questions = _checked_questions(questions)
    if any(question.priced_by_use for question in questions):
        refuse_without_agent_evaluator()
    if answers < 1:
        raise LaunchRefused(
            "nothing_ready", "No selected call has the evidence these questions read."
        )
    by_use = [question for question in questions if question.priced_by_use]
    priced = [question for question in questions if not question.priced_by_use]
    for model in dict.fromkeys(question.decision_model for question in by_use):
        _check_by_use(organization, model)
    if not priced:
        return
    for model in dict.fromkeys(question.decision_model for question in priced):
        _check_grader(model, organization)
    modes = [
        _check_key(model, organization, workspace_id)
        for model in dict.fromkeys(question.decision_model for question in priced)
    ]
    _check_credits(
        organization,
        priced_answers if priced_answers is not None else answers,
        uses_managed="managed" in modes,
    )


def _check_by_use(organization: Any, model: str) -> None:
    """The shared evaluator's own checks for a platform eval, before anything runs:
    agent evals allowed for the organisation, and usage left for the model's type."""
    if not _agent_evals_allowed(organization):
        raise LaunchRefused(
            "ENTITLEMENT_DENIED", "Agent evaluations aren't available for your plan."
        )
    check = _usage_check(organization, model)
    if check is not None and not getattr(check, "allowed", True):
        record_usage_limit_denial(organization.id, check)
        raise LaunchRefused(
            "usage_limit",
            "Your organization has reached its usage limit for this eval's model.",
        )


def _agent_evals_allowed(organization: Any) -> bool:
    # As run_eval_func decides it, failing closed.
    try:
        from tfc.capabilities import service as capability_service

        if capability_service.is_configured():
            return bool(
                capability_service.check(
                    "agentic_eval", org_id=str(organization.id)
                ).allowed
            )
        from tfc.ee_loader import has_ee

        return bool(has_ee("ee.evals"))
    except Exception:
        logger.exception("ask_agent_eval_capability_check_failed")
        return False


def _usage_check(organization: Any, model: str) -> Any:
    """Billing's usage check for the model's evaluator type, or None without ee."""
    from sdk.utils.helpers import _get_api_call_type
    from simulate.ee_boundary import eval_usage_check

    try:
        return eval_usage_check(organization.id, _get_api_call_type(model))
    except Exception:
        # Billing is a call out; one that can't answer refuses the launch.
        logger.exception("ask_usage_check_failed")
        raise LaunchRefused(
            "credit_check_unavailable",
            "Usage can't be checked right now, so the ask wasn't started. "
            "Please retry in a moment.",
        ) from None


def _check_grader(model: str, organization: Any) -> None:
    """The rules the engine applies when it grades with this model, asked now so
    the check never says yes to what grading would refuse on every row."""
    from simulate.ee_boundary import decision_model_refusal

    refusal = decision_model_refusal(model, organization.id)
    if refusal is not None:
        raise LaunchRefused(*refusal)


def _check_key(model: str, organization: Any, workspace_id: Any) -> str:
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
        missing_provider_key_message,
    )
    from evaluations.decision_models import get_decision_model
    from evaluations.engine import instance
    from simulate.ee_boundary import resolve_jev_route
    from tfc.ee_gates import describe_jev_error, is_jev_model
    from tfc.middleware.workspace_context import (
        get_current_workspace,
        set_workspace_context,
    )

    if not is_jev_model(model) and get_decision_model(model) is None:
        raise LaunchRefused(
            "unknown_decision_model", f"'{model}' isn't a decision model."
        )
    org_id = str(organization.id)
    workspace = None if workspace_id is None else str(workspace_id)
    # Read as the eval runner reads it, outside any request's workspace scope;
    # the key itself is dropped at once.
    scope = get_current_workspace()
    set_workspace_context(workspace=None)
    try:
        if is_jev_model(model):
            route = resolve_jev_route(model, org_id, workspace)
            return str(getattr(route, "mode", "byok"))
        instance._get_decision_api_key(model, org_id, workspace)
        return "byok"
    except MissingProviderKeyError as missing:
        raise LaunchRefused(
            "JEV_KEY_MISSING", str(missing), settings_path=AI_PROVIDERS_SETTINGS_PATH
        ) from None
    except Exception as failed:
        # Another decision model's missing key comes wrapped as a gateway error;
        # the key read raises no other.
        described = describe_jev_error(failed)
        if described is None or described.get("code") != "DECISION_KEY_MISSING":
            raise
        raise LaunchRefused(
            "DECISION_KEY_MISSING",
            missing_provider_key_message(getattr(failed, "provider", None)),
            settings_path=AI_PROVIDERS_SETTINGS_PATH,
        ) from None
    finally:
        set_workspace_context(workspace=scope)


def _check_credits(
    organization: Any, answers: int, *, uses_managed: bool = False
) -> None:
    from simulate.ee_boundary import check_managed_jev_wallet
    from tracer.services import instant_eval_run

    try:
        rate = instant_eval_run.credits_per_answer_for_org(organization)
        credits = None if rate is None else round(answers * rate, 2)
        refused = instant_eval_run.check_credits(organization, credits)
        if refused is None and uses_managed:
            refused = check_managed_jev_wallet(organization.id)
    except instant_eval_run.CreditCheckUnavailable:
        raise LaunchRefused(
            "credit_check_unavailable",
            "Credits can't be checked right now, so the ask wasn't started. "
            "Please retry in a moment.",
        ) from None
    if refused is not None:
        from tracer.views.instant_eval_scale import CREDIT_MESSAGES

        code = getattr(refused, "error_code", None) or "INSTANT_EVAL_CREDITS"
        if code == "JEV_CREDITS_EXHAUSTED":
            raise LaunchRefused(
                code,
                getattr(refused, "reason", None) or CREDIT_MESSAGES[code],
                credits_estimate=credits,
            )
        # In the $1 credits the run page shows; ``credits`` are cents.
        needed = (
            "more credits"
            if credits is None
            else f"about {credits / 100:g} credits, more"
        )
        raise LaunchRefused(
            code,
            CREDIT_MESSAGES.get(code)
            # The free tier's own reason names cents as credits.
            or (code != "FREE_TIER_LIMIT" and getattr(refused, "reason", None))
            or f"This ask needs {needed} than your organization has left this month.",
            credits_estimate=credits,
        )
