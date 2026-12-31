"""Short answers of a run's reads for an agent, over MCP or in the app.

The run page draws every check of every call, with the values of each filter menu. An
agent asks what failed and why, so a page of calls holds what decides that and the IDs
to read on. Views use this module only when ``request.mcp_response`` is true, so the web
app and the SDKs keep their answers. Every function only leaves out or shortens; none
adds data the view did not already serve.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# A failed call with its reasons takes about 2 KB, so this many fit in one answer.
RUN_CALLS_PAGE_SIZE = 20
# get_call_execution gives a reason whole.
REASON_CHARS = 200

# The filter menus (group_by counts by the same fields) and the columns of the table.
_PAGE_LEFT_OUT = frozenset({"facets", "level_labels", "evaluation_columns"})
# Lists that grow with the suite: the readiness report and the keys of every scenario.
_EXECUTION_LEFT_OUT = frozenset(
    {"capability_snapshot", "readiness_selection", "selected_scenario_keys"}
)
_CALL_LEFT_OUT = frozenset(
    {
        "sub_goals",
        "persona_details",
        "cost_breakdown_cents",
        "background_noise",
        "background_noise_label",
        "completed_at",
        "harness_outcome_status",
        "provider",
    }
)
# ``success_rate`` counts the calls that ended, failed ones too, so an agent reads a run
# that failed as 100%; the pass rates are the scenarios' and the trials'. The names and
# keys of the scenarios repeat on every row.
_RUN_LEFT_OUT = frozenset(
    {
        "success_rate",
        "scenario_keys",
        "scenarios",
        "calls",
        "calls_connected_percentage",
        "graded_passed",
        "graded_measured",
        "graded_pass_rate",
        "total_chats",
        "total_number_of_fagi_agent_turns",
        "source_type",
    }
)
# The verdict over graded calls. A run without them counts every completed call as passed.
_RUN_VERDICT = frozenset({"outcome_status", "pass_rate", "scored"})
# The points of the charts, and the tiles that repeat the summary beside them.
_DASHBOARD_LEFT_OUT = frozenset(
    {
        "series",
        "series_limit",
        "series_mode",
        "latency_percentiles",
        "agent_latency_percentiles",
        "use_case_risk",
        "breakdowns",
        "distributions",
        "metrics",
        "unavailable_features",
        "goal_count",
    }
)
_RISK_LEFT_OUT = frozenset({"duration", "latency", "tokens", "cost_cents", "measured"})
_CHECK_KEPT = ("display_name", "verdict", "result", "reason", "cited_turn")
_EVALUATION_LEFT_OUT = frozenset(
    {
        "id",
        "type",
        "optional",
        "pass_threshold",
        "subject",
        "subject_kind",
        "worker_id",
    }
)
_SCENARIO_EVALUATION_LEFT_OUT = _EVALUATION_LEFT_OUT | {"status", "total"}


def _filled(value: Any) -> Any:
    """``value`` without the fields nothing was measured or recorded for."""
    if isinstance(value, Mapping):
        return {
            name: _filled(item)
            for name, item in value.items()
            if item is not None and item != "" and item != [] and item != {}
        }
    if isinstance(value, list | tuple):
        return [_filled(item) for item in value]
    return value


def _short(text: Any) -> Any:
    if isinstance(text, str) and len(text) > REASON_CHARS:
        return text[:REASON_CHARS].rstrip() + "…"
    return text


def _without(value: Mapping[str, Any], names: Any) -> dict[str, Any]:
    return {name: item for name, item in value.items() if name not in names}


def _check(check: Mapping[str, Any]) -> dict[str, Any]:
    kept = {name: check[name] for name in _CHECK_KEPT if name in check}
    return {**kept, "reason": _short(check.get("reason"))}


def _evaluation(
    evaluation: Mapping[str, Any], left_out: frozenset[str], passed: bool
) -> dict[str, Any]:
    kept = _without(evaluation, left_out)
    kept["reason"] = None if passed else _short(evaluation.get("reason"))
    if kept.get("value") == kept.get("score"):
        kept.pop("value", None)
    return kept


def _call(call: Mapping[str, Any]) -> dict[str, Any]:
    """A call with the reasons of the checks and evaluations it did not pass.

    ``error_message`` keeps its text: response_limits shortens a long one.
    """
    return {
        **_without(call, _CALL_LEFT_OUT),
        "scenario_details": _short(call.get("scenario_details")),
        "ideal_outcome": _short(call.get("ideal_outcome")),
        "outcome_reason": _short(call.get("outcome_reason")),
        "sub_goal_results": [
            _check(check)
            for check in call.get("sub_goal_results") or []
            if check.get("verdict") != "passed"
        ],
        "evaluations": [
            _evaluation(one, _EVALUATION_LEFT_OUT, one.get("passed") is True)
            for one in call.get("evaluations") or []
        ],
    }


def _scenario(scenario: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **scenario,
        "cause": _short(scenario.get("cause")),
        "evaluations": [
            _evaluation(one, _SCENARIO_EVALUATION_LEFT_OUT, not one.get("failed"))
            for one in scenario.get("evaluations") or []
        ],
    }


def _named_scores(
    entry: Mapping[str, Any], names: Mapping[str, str]
) -> dict[str, Any]:
    """A group whose scores name their evaluation. The columns that map its ID to a name
    are left out, and a check's results are in the calls."""
    aggregates = entry.get("aggregates") or {}
    scores = aggregates.get("evaluations") or {}
    return {
        **entry,
        "aggregates": {
            **aggregates,
            "evaluations": [
                {"name": names[column], **score}
                for column, score in scores.items()
                if column in names and score.get("scored")
            ],
        },
    }


def _evaluation_names(page: Mapping[str, Any]) -> dict[str, str]:
    return {
        str(column["id"]): column["name"]
        for column in page.get("evaluation_columns") or []
        if column.get("kind") == "evaluation"
    }


def compact_run_calls(page: Mapping[str, Any]) -> dict[str, Any]:
    """A page of a run's calls: every call, but only the checks it did not pass.

    A page of scenarios keeps the scenarios, whose ``trials`` name every call, and leaves
    the calls themselves out.
    """
    answer = _without(page, _PAGE_LEFT_OUT)
    answer["execution"] = _without(page["execution"], _EXECUTION_LEFT_OUT)
    if page.get("groups"):
        names = _evaluation_names(page)
        answer["groups"] = [_named_scores(one, names) for one in page["groups"]]
    if "scenarios" in page:
        answer.pop("results")
        answer["scenarios"] = [_scenario(one) for one in page["scenarios"]]
        rows = "scenarios"
    else:
        answer["results"] = [_call(call) for call in page["results"]]
        rows = "results"
    # An empty page still says that it is one.
    return {**_filled(answer), rows: _filled(answer[rows])}


def compact_reliability(reliability: Mapping[str, Any]) -> dict[str, Any]:
    """A run's reliability whose scenarios list only the trials that did not pass.

    The counts of a row say how many passed; an outcome that no trial had is left out.
    """
    rows = []
    for row in reliability.get("rows") or []:
        kept = {
            name: item
            for name, item in row.items()
            if not (type(item) is int and item == 0) and item is not False
        }
        kept["trials"] = [
            trial for trial in row.get("trials") or [] if trial["outcome"] != "passed"
        ]
        context = row.get("failure_context")
        if context:
            kept["failure_context"] = {
                **_without(context, {"primary_failure_name", "primary_failure_reason"}),
                "failed_checks": [
                    {**check, "reason": _short(check.get("reason"))}
                    for check in context.get("failed_checks") or []
                ],
                "quote": _short(context.get("quote")),
            }
        rows.append(_filled(kept))
    return {**reliability, "rows": rows}


def _not_passed(calls: Any) -> list[dict[str, Any]]:
    return [
        {"id": call["id"], "outcome": call["outcome"]}
        for call in calls
        if call["outcome"] != "passed"
    ]


def _compared_row(row: Mapping[str, Any]) -> dict[str, Any]:
    kept = _without(row, {"persona_details", "situation", "ideal_outcome"})
    kept["results"] = {
        run_id: {**result, "cause": _short(result.get("cause"))}
        for run_id, result in (row.get("results") or {}).items()
    }
    kept["trials"] = []
    for trial in row.get("trials") or []:
        calls = {run_id: _not_passed(ones) for run_id, ones in trial["calls"].items()}
        if any(calls.values()):
            kept["trials"].append(
                {"trial_index": trial.get("trial_index"), "calls": calls}
            )
    return kept


def compact_comparison(page: Mapping[str, Any]) -> dict[str, Any]:
    """Runs side by side: each scenario's movement and its result in every run.

    ``trials`` holds only the calls that did not pass, by ID, for get_call_execution.
    """
    answer = _without(page, _PAGE_LEFT_OUT)
    answer["runs"] = [
        {
            **_without(run, {"histograms", "summary"}),
            "execution": _without(run["execution"], _EXECUTION_LEFT_OUT | {"resume"}),
        }
        for run in page["runs"]
    ]
    if page.get("groups"):
        names = _evaluation_names(page)
        answer["groups"] = [
            {
                **group,
                "runs": {
                    run_id: _named_scores(one, names)
                    for run_id, one in group["runs"].items()
                },
            }
            for group in page["groups"]
        ]
    rows = _filled([_compared_row(row) for row in page["rows"]])
    return {**_filled(answer), "rows": rows}


def compact_run(run: Mapping[str, Any]) -> dict[str, Any]:
    """One row of an environment's runs. ``list_run_calls`` serves the scenarios."""
    graded = run.get("outcome_passed") is not None and run.get("scored")
    answer: dict[str, Any] = _filled(
        _without(run, _RUN_LEFT_OUT if graded else _RUN_LEFT_OUT | _RUN_VERDICT)
    )
    return answer


def compact_analytics(analytics: Mapping[str, Any]) -> dict[str, Any]:
    """A run's totals without the points its charts draw and without the scenarios'
    trials, which get_run_reliability serves."""
    dashboard = _without(analytics.get("dashboard") or {}, _DASHBOARD_LEFT_OUT)
    for name in ("csat", "agent_response_time"):
        if isinstance(dashboard.get(name), Mapping):
            dashboard[name] = _without(dashboard[name], {"bins"})
    answer: dict[str, Any] = _filled(
        {
            **analytics,
            "dashboard": dashboard,
            "reliability": _without(analytics.get("reliability") or {}, {"rows"}),
            "scenario_risk": [
                {
                    **_without(risk, _RISK_LEFT_OUT),
                    "outcomes": {
                        name: count
                        for name, count in (risk.get("outcomes") or {}).items()
                        if count
                    },
                }
                for risk in analytics.get("scenario_risk") or []
            ],
        }
    )
    return answer


def compact_workers(record: Mapping[str, Any]) -> dict[str, Any]:
    """A call's workers without the events its steps already hold: each hand-off, return and
    tool call is served in both, with its whole input and output."""
    placed = {
        event["seq"]
        for step in record["steps"]
        for name in ("handoff", "returned", "call")
        if (event := step.get(name))
    }
    return {
        **record,
        "events": [one for one in record["events"] if one["seq"] not in placed],
    }
