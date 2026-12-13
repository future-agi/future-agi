"""Findings that hold whatever the certificate says: the environment version's
contract, the agent's preflight, and the agent version's own tools against the
contract's."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from simulate.models import HarnessAgentVersionRuntime
from simulate.services.harness_readiness.catalogue import Reading, Target, targets
from simulate.services.harness_tool_reach import (
    PRODUCTION_ONLY_FIX,
    production_only,
    production_only_reason,
)


@dataclass(frozen=True)
class StructuralFinding:
    reason_code: Literal["production_only", "tool_unreachable"]
    reason: str
    targets: list[Target]


def _watched_tools(tools: Iterable[Any] | None) -> frozenset[str]:
    """Tool names from certification rows that are positively certified as watched in the run."""
    names: set[str] = set()
    for tool in tools or ():
        if (
            isinstance(tool, Mapping)
            and tool.get("availability") == "runtime_only"
            and tool.get("entrypoint_mode") == "unreachable"
            and tool.get("probe_mode") in (None, "runtime_only")
            and tool.get("tool")
        ):
            names.add(str(tool["tool"]))
    return frozenset(names)


def _tool_certification_lists(
    documents: Mapping[str, Any] | None,
) -> Iterable[Iterable[Any]]:
    for output in (documents or {}).get("stage_outputs") or []:
        if (
            not isinstance(output, Mapping)
            or output.get("kind") != "tool_certification"
        ):
            continue
        data = output.get("data")
        tools = data.get("tools") if isinstance(data, Mapping) else None
        if isinstance(tools, Iterable) and not isinstance(tools, (str, bytes, Mapping)):
            yield tools


def has_tool_certification(documents: Mapping[str, Any] | None) -> bool:
    """Whether ``documents`` records a ``tool_certification`` stage output."""
    return any(True for _ in _tool_certification_lists(documents))


def watched_in_run(documents: Mapping[str, Any] | None) -> frozenset[str]:
    """Tools the build certified as running inside the agent, with their calls watched in the run.

    The build's tool certification marks an ``unreachable`` entry ``runtime_only`` only when the
    submitted source defines the callable the entry names; the run then watches that callable, so
    the tool needs no route to the test world.
    """
    names: set[str] = set()
    for tools in _tool_certification_lists(documents):
        names.update(_watched_tools(tools))
    return frozenset(names)


def structural_findings(
    contract: Mapping[str, Any] | None,
    watched: Collection[str] = (),
) -> StructuralFinding | None:
    """What the environment version's contract alone shows tool routing cannot do.

    A tool the build recorded as unreachable, or a service-backed tool naming neither
    a service nor an endpoint, cannot be routed to the test world, unless the build
    certified it as watched inside the agent (``watched``, from ``watched_in_run``). A
    tool calling an API someone else runs is production-only, by the rule the Tools
    card reads.
    """
    contract = contract or {}
    unroutable = sorted(
        str(entry.get("tool") or "")
        for entry in contract.get("tool_entrypoints") or []
        if isinstance(entry, Mapping)
        and (
            (entry.get("mode") == "unreachable" and entry.get("tool") not in watched)
            or (
                entry.get("mode") == "service"
                and not entry.get("service")
                and not entry.get("endpoint")
            )
        )
    )
    if unroutable:
        return StructuralFinding(
            "tool_unreachable",
            "No reachable implementation for: " + ", ".join(unroutable),
            targets("tool", unroutable, "failed"),
        )
    # The Tools card's rule (``tool_status``), so a tool reads production-only in readiness exactly when it reads
    # Unsupported there.
    live = production_only(contract)
    if live:
        reason = (
            production_only_reason(live[0])
            if len(live) == 1
            else f"{', '.join(live)} reach production and are blocked in this controlled test: {PRODUCTION_ONLY_FIX}."
        )
        return StructuralFinding(
            "production_only", reason, targets("tool", live, "failed")
        )
    return None


def preflight_findings(
    runtime: HarnessAgentVersionRuntime | None,
) -> Reading | None:
    """A failed or unfinished agent preflight: the agent cannot start, whatever the
    certificate says. The reason names the checks that failed and what they miss."""
    if runtime is None:
        return None
    status = runtime.preflight_status
    if status == HarnessAgentVersionRuntime.PreflightStatus.PENDING:
        return Reading(
            "failed", "preflight_pending", "The agent's start-up check has not finished"
        )
    if status != HarnessAgentVersionRuntime.PreflightStatus.FAILED:
        return None
    report = runtime.preflight_report or {}
    failed = [
        check
        for check in report.get("checks") or []
        if isinstance(check, Mapping) and check.get("status") == "failed"
    ]
    missing = sorted(
        {str(name) for check in failed for name in check.get("missing") or []}
    )
    names = ", ".join(str(check.get("label") or check.get("id")) for check in failed)
    return Reading(
        "failed",
        "preflight_failed",
        f"Agent start-up check failed: {names or 'agent start-up'}"
        + (f" (missing {', '.join(missing)})" if missing else ""),
        targets("check", [str(check.get("id")) for check in failed], "failed"),
    )


def _arguments(tool: Mapping[str, Any], field: str) -> frozenset[str] | None:
    """A tool's argument names: an agent document's ``parameters.properties``, a
    contract's ``args``; ``None`` when the document does not say."""
    value = tool.get(field)
    if field == "parameters":
        value = value.get("properties") if isinstance(value, Mapping) else None
        return (
            frozenset(str(name) for name in value)
            if isinstance(value, Mapping)
            else None
        )
    return frozenset(str(name) for name in value) if isinstance(value, list) else None


def _required(tool: Mapping[str, Any]) -> frozenset[str]:
    """The argument names an agent document's ``parameters`` marks required."""
    parameters = tool.get("parameters")
    value = parameters.get("required") if isinstance(parameters, Mapping) else None
    return (
        frozenset(str(name) for name in value)
        if isinstance(value, list)
        else frozenset()
    )


def _changed(ours: Mapping[str, Any], theirs: Mapping[str, Any]) -> bool:
    """Whether the agent calls a tool in a way the world's tool does not take: an
    argument the world takes is gone from the agent (removed or renamed), or the agent
    requires one the world does not take. An extra optional argument is no change; a
    side that does not say is no change."""
    agent, world = _arguments(ours, "parameters"), _arguments(theirs, "args")
    if agent is None or world is None:
        return False
    return bool(world - agent) or bool(_required(ours) - world)


def _named(tools: Any) -> dict[str, Mapping[str, Any]]:
    return {
        str(tool["name"]): tool
        for tool in tools or []
        if isinstance(tool, Mapping) and tool.get("name")
    }


def agent_findings(
    agent_tools: list[Mapping[str, Any]] | None,
    contract: Mapping[str, Any] | None,
) -> dict[str, Reading]:
    """The agent version's tools against the environment version's, by row.

    ``agent_tools`` ``None`` means the version's tools were never read. A tool the
    agent has and the world lacks blocks every case (targets of kind ``agent_tool``);
    a world tool the agent lacks, or one it calls with other argument names, blocks
    the cases that use it. An empty list was read: the agent has none of the world's
    tools.
    """
    if agent_tools is None:
        return {
            "tool_discovery": Reading(
                "not_run",
                "agent_tools_unread",
                "This agent version's tools have not been read yet",
            )
        }
    agent = _named(agent_tools)
    world = _named((contract or {}).get("tools"))
    found: dict[str, Reading] = {}
    outside = sorted(set(agent) - set(world))
    missing = sorted(set(world) - set(agent))
    if outside or missing:
        parts = []
        if outside:
            parts.append("Not in this environment: " + ", ".join(outside))
        if missing:
            parts.append("Not in this agent version: " + ", ".join(missing))
        found["tool_discovery"] = Reading(
            "failed",
            "tool_not_in_world" if outside else "tool_not_in_agent",
            "; ".join(parts),
            targets("agent_tool", outside, "failed")
            + targets("tool", missing, "failed"),
        )
    changed = sorted(
        name for name in set(agent) & set(world) if _changed(agent[name], world[name])
    )
    if changed:
        found["tool_routing"] = Reading(
            "failed",
            "tool_signature_changed",
            "Takes other arguments in this environment: " + ", ".join(changed),
            targets("tool", changed, "failed"),
        )
    return found
