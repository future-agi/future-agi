"""What the Debug failures drawer tells a user about one simulation run.

The run's evals decide which goals broke on which calls; Omega explains how.
Every count here comes from those verdicts and cluster sizes, never from a
model, so a card's number always matches the calls its View link opens.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from simulate.models.agent_definition import AgentDefinition
from simulate.models.test_execution import CallExecution
from simulate.services.harness_environment import (
    environment_has_tools,
    sub_goal_catalogue,
)
from simulate.services.hosted_harness_ingestion import (
    SUB_GOAL_PASSED,
    graded_call_receipt,
    sub_goal_result,
)
from simulate.services.regrade_snapshot import estimate_regrade_credits
from simulate.services.run_results_v3 import call_outcome

# A finding about our own test caller is our bug, not the user's agent.
_CALLER_FAULT = re.compile(
    r"\b(caller|user) simulator\b|\bsimulat(ed|or) (caller|user)\b|\btest caller\b"
    r"|\b(caller|user) (repeatedly|kept) (stat|say|said|repeat|echo)"
    r"|\bun(tested|triggered)\b",
    re.IGNORECASE,
)
_SUBJECT = re.compile(r"^(the )?(voice )?(assistant|agent)('s)?\s+", re.IGNORECASE)
_RECOVERED = {"recovered", "self_corrected"}


def _phrase(title: str) -> str:
    """A cluster title as the verb phrase a sentence can carry ("prepends a notice…").

    Titles arrive in Title Case; acronyms such as PIN keep their capitals.
    """
    text = _SUBJECT.sub("", str(title or "").strip()).rstrip(".")
    return " ".join(
        word if len(word) > 1 and word.isupper() else word.lower()
        for word in text.split()
    )


def _is_caller_fault(finding) -> bool:
    # The finding's own claim, not its attributions: an agent mistake made while our
    # caller misbehaved (a PIN read back wrong) is still the agent's.
    kind = str(finding.kind or "").replace("_", " ")
    return bool(_CALLER_FAULT.search(f"{kind}. {finding.statement or ''}"))


def _tool_evaluation_supported(execution) -> bool:
    """Only text/chat hosted environments can grade tool calls from stored chat
    messages on re-grade; voice hosted environments do not store provider call
    IDs for tool-call re-grading."""
    run_test = getattr(execution, "run_test", None)
    if run_test is None:
        return False
    agent_def = getattr(run_test, "agent_definition", None)
    return (
        agent_def is not None
        and getattr(agent_def, "agent_type", None)
        == AgentDefinition.AgentTypeChoices.TEXT
    )


def _build_scoring_warning(
    execution,
    calls: list,
    passed_but_flagged_calls: set,
    passed_but_flagged_goals: set[str],
    in_call_order,
) -> dict[str, Any] | None:
    """Honest heuristic warning when Omega flags unrecovered issues on calls
    whose checks passed while tool-call evaluation is off on an environment
    with declared tools."""
    if not passed_but_flagged_calls:
        return None
    run_test = getattr(execution, "run_test", None)
    if run_test is None or getattr(run_test, "enable_tool_evaluation", False):
        return None
    if not _tool_evaluation_supported(execution):
        return None
    if not environment_has_tools(execution.run_test_id, test_execution_id=execution.id):
        return None
    ordered_call_ids = in_call_order(passed_but_flagged_calls)
    completed_call_count = sum(
        1 for call in calls if call.status == CallExecution.CallStatus.COMPLETED
    )
    affected_count = len(ordered_call_ids)
    call_noun = "call" if affected_count == 1 else "calls"
    return {
        "kind": "tool_evaluation_disabled",
        "affected_call_ids": ordered_call_ids,
        "affected_call_count": affected_count,
        "affected_goals": sorted(passed_but_flagged_goals),
        "message": (
            f"{affected_count} {call_noun} passed their checks, "
            "but may not have done the work."
        ),
        "estimated_regrade_credits": estimate_regrade_credits(
            [], completed_call_count, include_tool_evaluation=True
        ),
        "regrade_call_count": completed_call_count,
    }


def build_diagnosis(
    execution,
    findings: list,
    finding_goal: dict,
    clusters: dict,
    unanalyzed: frozenset = frozenset(),
    hidden_calls: frozenset = frozenset(),
) -> dict[str, Any]:
    """Goals the evals say broke, how they broke, one-off agent issues, and issues
    Omega saw on goals the evals passed; none of ``hidden_calls`` counts or is
    named."""
    calls = [
        call
        for call in CallExecution.no_workspace_objects.filter(
            test_execution=execution, deleted=False
        ).order_by("created_at", "id")
        if call.id not in hidden_calls
    ]
    order = {call.id: index for index, call in enumerate(calls)}
    # The run page's own reading of an errored call (the harness verdict, else the
    # call status), so the drawer and the page count the same calls. Eval ids only
    # matter past that point, so none are needed here.
    infra: set = set()
    verdicts: dict = {}
    for call in calls:
        outcome = call_outcome(call, {})
        if outcome == "error":
            infra.add(call.id)
            continue
        # A cancelled call is never graded, so it is not measured. It did not
        # error either, so it is not excluded as one.
        if outcome == "cancelled":
            continue
        receipt = graded_call_receipt(call.call_metadata) or {}
        # As ingestion reads it: `judged` is only the kind; undecided, not applicable or inconclusive was not tested.
        verdicts[call.id] = [
            (str(goal["name"]), SUB_GOAL_PASSED[result])
            for goal in receipt.get("sub_goals") or []
            if isinstance(goal, dict)
            and goal.get("name")
            and (result := sub_goal_result(goal)) in SUB_GOAL_PASSED
        ]
    broken: dict[str, list] = defaultdict(list)
    passed: dict = defaultdict(set)
    tested: dict[str, int] = defaultdict(int)
    for call_id, goals in verdicts.items():
        for name, held in goals:
            tested[name] += 1
            if held is False:
                broken[name].append(call_id)
            else:
                passed[call_id].add(name)
    broken_calls = {call_id for call_ids in broken.values() for call_id in call_ids}

    by_goal: dict[str, list] = defaultdict(list)
    one_offs: list = []
    # Findings on a goal the run's eval passed. The eval still decides what broke,
    # so these never count as broken goals or one-offs; they are listed apart as
    # places where Omega disagrees with a passing eval.
    eval_disagreements: list = []
    passed_but_flagged_calls: set = set()
    passed_but_flagged_goals: set[str] = set()
    for finding in findings:
        call_id = finding.report.job.call_execution_id
        # A finding about our own caller is never the agent's; an agent mistake on
        # a call our caller derailed still is.
        if call_id in infra or _is_caller_fault(finding):
            continue
        goal = finding_goal.get(finding.id)
        if goal and call_id in broken.get(goal, []):
            by_goal[goal].append(finding)
        elif goal and goal in passed[call_id]:
            # The eval is the verdict on what broke, but a passing eval is not a
            # veto on what Omega saw: an unrecovered disagreement is listed in its
            # own group, and feeds the heuristic warning when tool-call evaluation
            # is disabled on a tool-using environment.
            if finding.recovery not in _RECOVERED:
                eval_disagreements.append(finding)
                passed_but_flagged_calls.add(call_id)
                passed_but_flagged_goals.add(str(goal))
            continue
        elif finding.recovery not in _RECOVERED:
            one_offs.append(finding)

    def ways(members: list, by_kind: bool = False) -> list[dict[str, Any]]:
        grouped: dict = {}
        for finding in members:
            cluster = clusters.get(finding.cluster_id)
            kind = str(finding.kind or "").strip()
            if cluster:
                key = cluster.id
            elif by_kind and kind:
                # Under one goal, unclustered findings of one kind read as the same
                # way; listing each would print the same line twice.
                key = f"kind:{kind}"
            else:
                key = finding.id
            title = cluster.title if cluster else ""
            way = grouped.setdefault(
                key,
                {
                    "id": str(key),
                    "title": title or finding.statement,
                    "phrase": _phrase(title) or kind.replace("_", " "),
                    "call_ids": [],
                },
            )
            call_id = finding.report.job.call_execution_id
            if call_id not in way["call_ids"]:
                way["call_ids"].append(call_id)
        result = sorted(grouped.values(), key=lambda way: -len(way["call_ids"]))
        for way in result:
            way["call_ids"] = [
                str(call_id)
                for call_id in sorted(
                    way["call_ids"], key=lambda call_id: order.get(call_id, len(order))
                )
            ]
        return result

    catalogue = sub_goal_catalogue(
        execution.run_test_id, test_execution_id=execution.id
    )
    goals = []
    for name, call_ids in broken.items():
        goal_ways = ways(by_goal.get(name, []), by_kind=True)
        explained = {call_id for way in goal_ways for call_id in way["call_ids"]}
        entry = catalogue.get(name, {})
        goals.append(
            {
                "goal": name,
                "label": entry.get("what") or name.replace("_", " ").capitalize(),
                "criteria": entry.get("claim") or None,
                "broken_call_ids": [str(call_id) for call_id in call_ids],
                "tested_call_count": tested[name],
                "ways": goal_ways,
                "unexplained_call_ids": [
                    str(call_id)
                    for call_id in call_ids
                    if str(call_id) not in explained
                ],
            }
        )
    goals.sort(key=lambda goal: -len(goal["broken_call_ids"]))
    one_off_ways = ways(one_offs)

    def in_call_order(call_ids) -> list[str]:
        # A job can outlive its call's soft delete; sort it last, never 500.
        return [
            str(call_id)
            for call_id in sorted(call_ids, key=lambda c: order.get(c, len(order)))
        ]

    scoring_warning = _build_scoring_warning(
        execution,
        calls,
        passed_but_flagged_calls,
        passed_but_flagged_goals,
        in_call_order,
    )

    return {
        "summary": {
            "measured_call_count": len(verdicts),
            "broken_goal_count": len(goals),
            "broken_call_count": len(broken_calls),
            "one_off_count": len(one_off_ways),
            # Calls that errored before they could be measured; never counted.
            "excluded_call_ids": in_call_order(infra),
            # Calls whose own analysis failed: unread, not issue-free. One we
            # couldn't measure is already excluded.
            "unanalyzed_call_ids": in_call_order(set(unanalyzed) - infra),
        },
        "goals": goals,
        "one_offs": one_off_ways,
        "eval_disagreements": ways(eval_disagreements),
        "scoring_warning": scoring_warning,
    }
