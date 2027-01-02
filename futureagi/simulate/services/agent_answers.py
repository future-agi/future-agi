"""Short answers of the simulation tools for an agent, over MCP or in the app.

The web app draws these answers whole. An agent polls a build, opens an environment or
explains one call: what another tool pages through, and what an answer holds twice, costs
it tokens and pushes the rest past the MCP size limit. Views use this module only when
``request.mcp_response`` is true, so the web app and the SDKs keep their answers. Every
function only leaves fields out or shortens a text; none adds data the view did not
already serve.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# The newest events and builder messages say where a build is; older ones are its history.
BUILD_EVENTS = 10
BUILD_MESSAGES = 3

_BUILD_FIELDS = (
    "status",
    "platform",
    "parallelism",
    "consumption",
    "cost",
    "usage_limit",
)
# What the design review tools take from a build. Other nested metadata is bookkeeping.
_BUILD_METADATA = (
    "source_review",
    "review_sources",
    "design_review",
    "observability_refusal",
    "version_pins",
)
_CONVERSATION_FIELDS = ("state", "stage", "blocking_input")

# The contract keeps each of these lists twice: as plain text, and with its details.
_CONTRACT_TWICE = {
    "real_use_case_details": ("real_use_cases",),
    "hard_constraint_details": ("hard_constraints",),
    "amendment_details": ("amendments",),
    "data_schema_tables": ("data_schema", "data_schema_columns"),
}

# An agent opens one agent for its prompt; a list only has to tell the agents apart.
AGENT_ROW_TEXT = 300
# get_agent shows the newest versions; list_agent_versions lists them all, and its tool
# takes no page, so one answer holds as many as fit.
AGENT_VERSIONS = 10
AGENT_VERSIONS_PAGE = 50
# A version's row: the prompt is read with get_agent_version, and the others say again
# what version_number, status and in_production say.
_VERSION_ROW_LEFT_OUT = frozenset(
    {"description", "version_name_display", "status_display", "is_active"}
)
# Masked keys: get_agent_version_values says which keys a version holds, and a masked
# value sent back would be refused or saved.
_VERSION_LEFT_OUT = frozenset({"api_key", "version_name_display", "status_display"})
_SNAPSHOT_KEYS = frozenset({"api_key", "livekit_api_key", "livekit_api_secret"})

# Earlier attempts with their transcripts and raw provider data (`earlier_attempts` keeps
# the index of them), and the drawing of the scenario.
# `evaluations` and `sub_goal_results` hold the same scores and checks as the last three,
# once _whole_reasons has taken over what only `eval_metrics` has.
_CALL_LEFT_OUT = frozenset(
    {
        "rerun_snapshots",
        "scenario_graph",
        "scenario_graph_id",
        "eval_outputs",
        "eval_metrics",
        "sub_goals",
    }
)
_LOCALIZED = ("error_analysis", "error_localizer_status", "error_localizer_message")
_TURN_LEFT_OUT = frozenset({"id", "confidence_score", "created_at"})


def _without(value: Mapping[str, Any], names: Any) -> dict[str, Any]:
    return {name: item for name, item in value.items() if name not in names}


def compact_build(read: Mapping[str, Any]) -> dict[str, Any]:
    """A build's progress: status, ids, cost, the newest events and builder messages.

    The scenarios, stage documents and receipts stay out: the answer is polled, they grow
    with the suite, and list_harness_scenarios, get_harness_environment and list_run_calls
    serve them.
    """
    job = dict(read.get("job") or {})
    metadata = job.get("metadata") or {}
    job["metadata"] = {
        name: value
        for name, value in metadata.items()
        if name in _BUILD_METADATA or not isinstance(value, dict | list)
    }
    answer: dict[str, Any] = {
        "job": job,
        **{name: read[name] for name in _BUILD_FIELDS if name in read},
        "events": list(read.get("events") or [])[-BUILD_EVENTS:],
    }
    conversation = read.get("conversation")
    if isinstance(conversation, Mapping):
        answer["conversation"] = {
            **{
                name: conversation[name]
                for name in _CONVERSATION_FIELDS
                if name in conversation
            },
            "messages": list(conversation.get("messages") or [])[-BUILD_MESSAGES:],
        }
    return answer


def compact_environment(detail: Mapping[str, Any]) -> dict[str, Any]:
    """An environment without its scenarios, which list_harness_scenarios pages through,
    without each scenario's last result, which list_run_calls serves, and without what the
    detail holds twice. A tool's source keeps its path and lines, not its code.
    ``overview.scenario_count`` keeps the count."""
    answer = _without(detail, {"scenarios"})
    contract = detail.get("contract")
    if isinstance(contract, Mapping):
        twice = {
            plain
            for detailed, plains in _CONTRACT_TWICE.items()
            if contract.get(detailed)
            for plain in plains
        }
        answer["contract"] = _without(contract, twice)
        entrypoints = contract.get("tool_entrypoints")
        if isinstance(entrypoints, list):
            answer["contract"]["tool_entrypoints"] = [
                {**one, "source": _without(source, {"code"})}
                if isinstance(one, Mapping)
                and isinstance(source := one.get("source"), Mapping)
                else one
                for one in entrypoints
            ]
        described = {
            (tool.get("name"), tool.get("description"))
            for tool in contract.get("tools") or []
            if isinstance(tool, Mapping)
        }
        statuses = contract.get("tool_status")
        if isinstance(statuses, list):
            answer["contract"]["tool_status"] = [
                _without(one, {"description"})
                if isinstance(one, Mapping)
                and (one.get("tool"), one.get("description")) in described
                else one
                for one in statuses
            ]
    world = detail.get("world")
    if isinstance(world, Mapping):
        # `tables` lists the tables of `stores` with their fields and row counts;
        # `personas` groups the scenarios by the person in them.
        answer["world"] = _without(
            world, {"personas", "stores"} if world.get("tables") else {"personas"}
        )
    evaluations = detail.get("evaluations")
    if isinstance(evaluations, Mapping):
        answer["evaluations"] = _without(evaluations, {"results"})
    return answer


def compact_environment_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A listed environment whose last run is given once. ``last_completed_run`` stays
    when it is another run than ``last_run``."""
    last, completed = row.get("last_run"), row.get("last_completed_run")
    if (
        isinstance(last, Mapping)
        and isinstance(completed, Mapping)
        and last.get("test_execution_id") == completed.get("test_execution_id")
    ):
        return _without(row, {"last_completed_run"})
    return dict(row)


def compact_agent_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A listed agent with the start of its prompt; get_agent has it whole."""
    text = row.get("description")
    if not isinstance(text, str) or len(text) <= AGENT_ROW_TEXT:
        return dict(row)
    return {
        **row,
        "description": f"{text[:AGENT_ROW_TEXT]}… [shortened; get_agent has all of it]",
    }


def compact_version_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A listed agent version without its prompt."""
    return _without(row, _VERSION_ROW_LEFT_OUT)


def compact_agent(detail: Mapping[str, Any]) -> dict[str, Any]:
    """An agent with its newest versions, and its prompt once: the production version
    keeps its own only when it differs from the agent's."""
    active = detail.get("active_version")
    if isinstance(active, Mapping):
        own = active.get("description")
        active = compact_version_row(active)
        if own and own != detail.get("description"):
            active["description"] = own
    versions = list(detail.get("versions") or [])[:AGENT_VERSIONS]
    return {
        **detail,
        "versions": [compact_version_row(one) for one in versions],
        "active_version": active,
    }


def compact_version(detail: Mapping[str, Any]) -> dict[str, Any]:
    """An agent version with its prompt once and without its masked keys."""
    answer = _without(detail, _VERSION_LEFT_OUT)
    snapshot = detail.get("configuration_snapshot")
    if isinstance(snapshot, Mapping):
        twice = (
            {"description"}
            if snapshot.get("description") == detail.get("description")
            else set()
        )
        answer["configuration_snapshot"] = _without(snapshot, _SNAPSHOT_KEYS | twice)
    return answer


def _whole_reasons(detail: Mapping[str, Any]) -> dict[str, Any]:
    """The evaluations and checks of a call with what only ``eval_metrics`` has: the whole
    reason of a check, which its row holds shortened, and what the error localizer found."""
    metrics = detail.get("eval_metrics") or {}
    reasons: dict[tuple[Any, Any], str] = {}
    evaluations = []
    for row in detail.get("evaluations") or []:
        metric = metrics.get(str(row.get("id"))) or {}
        reason = metric.get("reason")
        if not row.get("reason") and isinstance(reason, str):
            reasons[(row.get("name"), row.get("worker_id"))] = reason
        evaluations.append(
            {**row, **{name: metric[name] for name in _LOCALIZED if metric.get(name)}}
        )
    checks = []
    for check in detail.get("sub_goal_results") or []:
        whole = reasons.get((check.get("name"), check.get("worker_id")), "")
        longer = len(whole) > len(check.get("reason") or "")
        checks.append({**check, "reason": whole} if longer else check)
    return {
        name: rows
        for name, rows in (("evaluations", evaluations), ("sub_goal_results", checks))
        if name in detail
    }


def compact_call(detail: Mapping[str, Any]) -> dict[str, Any]:
    """One call without its earlier attempts' full records, the scenario's graph and what
    the detail holds twice. A turn keeps its times in seconds of the recording."""
    answer = {**_without(detail, _CALL_LEFT_OUT), **_whole_reasons(detail)}
    if isinstance(detail.get("transcript"), list):
        answer["transcript"] = [
            _without(
                turn,
                _TURN_LEFT_OUT
                if turn.get("start_time_seconds") is None
                else _TURN_LEFT_OUT | {"start_time_ms", "end_time_ms"},
            )
            for turn in detail["transcript"]
        ]
    return answer
