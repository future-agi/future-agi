"""Run readiness, per declared worker: which of its tools the world's door holds it to, read from what ALK sealed
(the bundle root's `door.json` and `worker-limits.json`, the tool proxy's `actions.json` and `permissions.json`) and
the agent's own runs. The best a worker reads is Partial: a call made through another worker's address is not held,
only flagged. Which cases a worker holds back is ALK's own per-scenario answer in `worker-limits.json`, read here."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from simulate.models import CallExecution, HostedHarnessJob
from simulate.services.harness_readiness.catalogue import (
    Fix,
    Pairing,
    Status,
    WorkerBoundaryView,
    WorkerBypass,
    WorkerToolView,
)
from simulate.services.harness_readiness.evidence import Evidence, contract_of
from simulate.services.harness_starting_records import scenario_token
from simulate.services.hosted_harness_ingestion import TRIAL_STATE_KEY

BYPASS_CODE = "worker_channel_bypassed"
_BYPASSES_SHOWN = 5
# How many flagged calls are read per report: enough to count every bypass of the recent runs.
BYPASS_CALLS_READ = 500

# Where the test's tool gateway can stand in front of an agent's tools: what ALK looks for when it builds.
_TOOL_SERVICE = (
    "a tool service the agent calls over HTTP, run in its source as a service named"
    " tools-api or declared as its runtime's tool service"
)
_THEN = "then save an agent version and rebuild the environment"
_FRONT = (
    "run it in the agent's source as a service named tools-api, or declare it as its"
    f" runtime's tool service, {_THEN}"
)
_SERVE = f"serve the agent's tools from {_TOOL_SERVICE}, {_THEN}"
_SERVE_APART = (
    f"serve the agent's tools from {_TOOL_SERVICE}, give each worker its own address"
    f" for it, {_THEN}"
)

# Why ALK's run holds a case back (`worker-limits.json` `scenarios.<key>.cause`), as the reason a person reads, with
# what would change it. Read in the run dialog and inside a refused run's message, so lower case and no full stop.
_CAUSE_REASONS = {
    "in_process": (
        "the test's tool gateway inside the agent cannot tell the workers' calls apart;"
        f" {_SERVE_APART}"
    ),
    "shared_worker": (
        "a worker wired as shared cannot be told apart by the world; give it its own"
        f" address for its tools and record it as separate in the contract, {_THEN}"
    ),
    "tool_service_not_fronted": (
        f"the agent's tool service does not run behind the test's tool gateway; {_FRONT}"
    ),
    "sealed_before_worker_limits": "the environment was built before worker limits; rebuild it to hold them",
    "no_tool_proxy": (
        "the agent's tools are not reached through the test's tool gateway; serve them"
        f" from {_TOOL_SERVICE}, {_THEN}"
    ),
}
# A seal with no cause was built before ALK recorded one, and a rebuild records it. A cause this version does not
# know comes from a newer ALK: none of the fixes above is known to be its own, so none is offered.
_CAUSE_NOT_RECORDED = (
    "the world cannot hold the limits this case relies on, and its build did not record"
    " why; rebuild the environment so the build records it"
)


def _cause_reason(cause: object) -> str:
    if cause is None or cause == "":
        return _CAUSE_NOT_RECORDED
    return _CAUSE_REASONS.get(
        str(cause),
        f"the environment's build gave a cause this version does not know ({_word(cause)})",
    )


def _word(value: object) -> str:
    """A word ALK sealed that this version does not know, shown as it came, cut to a length a sentence can hold."""
    return str(value)[:80]


# The status word a worker row shows, by status; a row whose code has its own word reads that instead.
_STATUS_LABELS: dict[Status, str] = {
    "supported": "Supported",
    "partial": "Partial",
    "blocked": "Blocked",
    "unavailable": "Unavailable",
    "untested": "Untested",
    "stale": "Stale",
}
_CODE_LABELS = {
    "held_at_world_cooperative": "Checked through the world's tools",
    "in_process_door": "Time limits kept, tool limits not checked",
}


@dataclass(frozen=True)
class CaseHold:
    """ALK's sealed answer for one scenario: held back (`held`), clear, or not known (`held` None); the workers it
    names and whether it relies on their limits."""

    held: bool | None
    workers: tuple[str, ...] = ()
    reason: str | None = None
    relies: bool = False
    # The workers whose limits the case relies on and the build cannot hold; None on a seal from before ALK named them.
    unheld: tuple[str, ...] | None = None


_NOT_KNOWN = CaseHold(held=None)
NO_HOLD = CaseHold(held=False)


def bypassed_workers(workers: list[WorkerBoundaryView]) -> dict[str, str]:
    """Each worker a recent run saw reach the world without its own channel, with its row's reason: a case relying on
    its limits is held until it is rebound."""
    return {
        one["worker_id"]: one["reason"]
        for one in workers
        if one["reason_code"] == BYPASS_CODE
    }


def _declared(pairing: Pairing) -> list[Mapping[str, Any]]:
    return [
        one
        for one in contract_of(pairing).get("workers") or []
        if isinstance(one, Mapping) and one.get("id")
    ]


def case_holds(pairing: Pairing, evidence: Evidence) -> Mapping[str, CaseHold] | None:
    """Each scenario's sealed hold by scenario token; None when the contract declares no workers, so no case relies
    on one. A bundle with no `worker-limits.json`, or one that could not be read, holds no entry: every case reads
    not known."""
    if not _declared(pairing):
        return None
    sealed = (evidence.worker_limits or {}).get("scenarios")
    if (
        evidence.unreadable
        or evidence.door_unreadable
        or not isinstance(sealed, Mapping)
    ):
        return {}
    holds: dict[str, CaseHold] = {}
    for key, entry in sealed.items():
        if not isinstance(entry, Mapping) or not isinstance(entry.get("held"), bool):
            continue
        # A deadline decided at run (the door inside the agent) is not held before the run.
        holds[scenario_token(key)] = CaseHold(
            held=entry["held"],
            workers=tuple(sorted(str(one) for one in entry.get("workers") or [])),
            reason=(_cause_reason(entry.get("cause")) if entry["held"] else None),
            relies=entry.get("relies_on_worker_limits") is True,
            unheld=(
                tuple(str(one) for one in entry["unheld_workers"])
                if isinstance(entry.get("unheld_workers"), list)
                else None
            ),
        )
    return holds


def case_hold(holds: Mapping[str, CaseHold] | None, key: str) -> CaseHold:
    """One case's hold; clear when no worker is declared, not known when ALK sealed no answer for it."""
    if holds is None:
        return NO_HOLD
    return holds.get(scenario_token(key), _NOT_KNOWN)


def _routes(evidence: Evidence) -> dict[str, str]:
    """Each routed tool's sealed world action, from the tool proxy's sealed `actions.json` (action to tool)."""
    routes: dict[str, str] = {}
    for action, tool in sorted((evidence.actions_to_tools or {}).items()):
        if isinstance(tool, str) and tool:
            routes.setdefault(tool, str(action))
    return routes


def _limited(evidence: Evidence, worker_id: str) -> bool | None:
    """ALK's own `limited` flag for the worker from `worker-limits.json`; None when it sealed none."""
    sealed = ((evidence.worker_limits or {}).get("workers") or {}).get(worker_id)
    limited = sealed.get("limited") if isinstance(sealed, Mapping) else None
    return limited if isinstance(limited, bool) else None


def _unheld_status(limited: bool | None) -> Status:
    """A worker whose limits are not held: Blocked when ALK says it is limited, else Unavailable; not known reads
    Untested."""
    return "untested" if limited is None else "blocked" if limited else "unavailable"


def _bypasses(calls: list[CallExecution]) -> dict[str, list[WorkerBypass]]:
    """Each worker's recent calls that reached the world without its own channel, newest first."""
    found: dict[str, list[WorkerBypass]] = {}
    for call in calls:
        trial = (call.call_metadata or {}).get(TRIAL_STATE_KEY) or {}
        for notice in trial.get("notices") or []:
            if not isinstance(notice, Mapping) or notice.get("code") != BYPASS_CODE:
                continue
            for worker in notice.get("workers") or []:
                found.setdefault(str(worker), []).append(
                    {
                        "run_id": str(call.test_execution_id),
                        "call_execution_id": str(call.id),
                    }
                )
    return found


def recent_calls(runs: list[Any]) -> list[CallExecution]:
    """The calls of the agent's recent runs whose trial flagged a worker's bypass, newest first: read by the flag
    itself, so a bypass is found however many calls came after it."""
    if not runs:
        return []
    return list(
        CallExecution.objects.filter(
            test_execution_id__in=HostedHarnessJob.no_workspace_objects.filter(
                id__in=runs
            ).values("test_execution_id"),
            **{
                f"call_metadata__{TRIAL_STATE_KEY}__notices__contains": [
                    {"code": BYPASS_CODE}
                ]
            },
        )
        .only("id", "test_execution_id", "call_metadata")
        .order_by("-created_at")[:BYPASS_CALLS_READ]
    )


def _rebuild(name: str, action: str) -> Fix:
    return {
        "type": "rebuild_environment",
        "category": "tool_routing",
        "target": None,
        "action": action,
        "would": f"{name}'s calls are held to its own tools",
        "recheck": None,
    }


def _tool_fix(name: str, worker_id: str, action: str) -> Fix:
    return {
        "type": "serve_tools",
        "category": "tool_routing",
        "target": worker_id,
        "action": action[:1].upper() + action[1:],
        "would": f"{name}'s calls are held to its own tools",
        "recheck": None,
    }


def _no_door(reason: str, name: str, worker_id: str) -> tuple[str, str, Fix]:
    """The code, reason and fix for a build ALK sealed without a door (`door.json` `present: false`), per ALK's
    reason. Whatever the reason, no gateway stands in front of the agent's tools, so a tool service it can stand in
    front of is the fix; with no reason recorded, a rebuild records one first."""
    if reason == "tool_service_not_fronted":
        return (
            reason,
            "This agent's tool service does not run behind the test's tool gateway, so no worker's limits are held.",
            _tool_fix(
                name,
                worker_id,
                f"run the agent's tool service in its source as a service named tools-api, or"
                f" declare it as its runtime's tool service, {_THEN}",
            ),
        )
    if reason == "in_process_unbound":
        return (
            reason,
            "This agent's tools run inside it, where the test cannot check its calls, so no worker's limits are held.",
            _tool_fix(name, worker_id, _SERVE),
        )
    if reason == "no_tool_service":
        return (
            reason,
            "This agent has no tool service for the test's tool gateway to stand in front of, so no worker's limits are held.",
            _tool_fix(name, worker_id, _SERVE),
        )
    if not reason:
        # Sealed by an ALK from before it recorded why (`no_tool_service` kept: the code is part of the API).
        return (
            "no_tool_service",
            "This environment's build did not record why no tool gateway stands in front of the agent's tools, so no"
            " worker's limits are held.",
            {
                **_rebuild(name, "Rebuild the environment so its build records why"),
                "target": worker_id,
                # The rebuild holds nothing yet: the row then names the fix that would.
                "would": (
                    "The build records why no tool gateway stands in front of the agent's tools,"
                    f" and this row then names what would hold {name}'s limits"
                ),
            },
        )
    return (
        "no_tool_service",
        f"This environment's build gave a reason this version does not know ({_word(reason)}), and no tool gateway"
        " stands in front of the agent's tools, so no worker's limits are held.",
        _tool_fix(name, worker_id, _SERVE),
    )


def worker_boundaries(
    pairing: Pairing, evidence: Evidence, calls: list[CallExecution]
) -> list[WorkerBoundaryView]:
    """One row per declared worker, first matching rule wins, decided from the bundle root's `door.json`. No rule
    yields Supported."""
    declared = _declared(pairing)
    if not declared:
        return []
    routes = _routes(evidence)
    outcome = evidence.door_outcome
    bypasses = _bypasses(calls)
    permissions = evidence.worker_permissions or {}
    rows: list[WorkerBoundaryView] = []
    for worker in declared:
        worker_id = str(worker["id"])
        name = str(worker.get("name") or worker_id)
        binding: Literal["separate", "shared"] = (
            "separate" if worker.get("binding") == "separate" else "shared"
        )
        tools = [str(one) for one in worker.get("tools") or [] if one]
        sealed = permissions.get(f"worker:{worker_id}")
        allow = (
            set((sealed or {}).get("allow") or [])
            if isinstance(sealed, Mapping)
            else set()
        )
        limited = _limited(evidence, worker_id)
        status: Status
        held = False
        fix: Fix | None = None
        if evidence.unreadable or evidence.door_unreadable:
            status, code = "untested", "evidence_unreadable"
            reason = "The files built for these versions could not be read, so this worker's limits are not known."
        elif worker_id in bypasses:
            status, code, held = "blocked", BYPASS_CODE, isinstance(sealed, Mapping)
            reason = (
                f"{name} reached the world without its own channel in a recent run, so its"
                " limits were not held there."
            )
            fix = {
                "type": "rebind_worker",
                "category": "tool_routing",
                "target": worker_id,
                "action": (
                    f"Make {name}'s tool client use"
                    f" {worker.get('address_env') or 'its own address'} for every call"
                ),
                "would": "Its calls are held to its own tools again",
                "recheck": None,
            }
        elif outcome is None and evidence.worker_limits is not None:
            # Worker limits sealed without the door decision (an older compose build): a rebuild would not add it.
            status, code = "untested", "door_decision_not_sealed"
            reason = "This environment's build did not record whether its world holds worker limits, so none are held."
        elif outcome is None:
            # Sealed before ALK wrote its door decision: whether a case relies on the worker is not known.
            status, code = "untested", "sealed_before_worker_limits"
            reason = (
                "This environment was built before worker limits, so none are held."
                " Rebuild the environment to hold them."
            )
            fix = _rebuild(
                name, "Rebuild the environment so its world holds worker limits"
            )
        elif not outcome.get("present"):
            # A rebuild alone cannot add a door to a build ALK found none could stand in front of.
            status = _unheld_status(limited)
            code, reason, fix = _no_door(
                str(outcome.get("reason") or ""), name, worker_id
            )
        elif outcome.get("surface") == "in_process" and worker_id not in {
            str(one) for one in outcome.get("workers") or []
        }:
            # The door inside the agent holds only the workers it lists; ALK holds this one's budgeted cases.
            status, code = _unheld_status(limited), "in_process_not_held"
            reason = "The test's tool gateway inside the agent does not hold this worker's deadline or its permitted tools."
            fix = _tool_fix(name, worker_id, _SERVE_APART)
        elif outcome.get("surface") == "in_process":
            status, code = "partial", "in_process_door"
            reason = (
                "The test's tool gateway inside the agent holds this worker's deadline when it runs as a task of its own; "
                "its permitted tools are not enforced, since its calls are not told apart."
            )
        elif binding == "shared":
            status, code = _unheld_status(limited), "shared_binding"
            reason = "Its calls reach the world without its name, so no limit is held for it."
            fix = _rebuild(
                name,
                f"Give {name} its own address for its tools and record it as separate in"
                f" the contract, {_THEN}",
            )
        elif isinstance(sealed, Mapping):
            status, code, held = "partial", "held_at_world_cooperative", True
            reason = (
                "Held at the world on its own channel. Workers share one running copy of the app, so a call made through "
                "another address is not held; each such call is flagged."
            )
        else:
            status, code = _unheld_status(limited), "worker_not_sealed"
            reason = f"{name} is separate in the contract but has no list of permitted tools. Rebuild the environment."
            fix = _rebuild(
                name, "Rebuild the environment so its world holds worker limits"
            )
        views: list[WorkerToolView] = [
            {
                "tool": tool,
                "action": routes.get(tool),
                "boundary": (
                    "not_enforced"
                    if not held or tool not in routes
                    else "allowed"
                    if routes[tool] in allow
                    else "blocked"
                ),
            }
            for tool in tools
        ]
        bypassed = bypasses.get(worker_id, [])
        rows.append(
            {
                "worker_id": worker_id,
                "name": name,
                "binding": binding,
                "status": status,
                "status_label": _CODE_LABELS.get(code, _STATUS_LABELS[status]),
                "reason_code": code,
                "reason": reason,
                "tools": views,
                "bypassed": bypassed[:_BYPASSES_SHOWN],
                "bypassed_count": len(bypassed),
                "fix": fix,
                "checked_at": evidence.checked_at,
            }
        )
    return rows


def blocked_count(workers: list[WorkerBoundaryView]) -> int:
    """The declared workers read Blocked: what the run plan counts as blockers beside the rows."""
    return sum(1 for one in workers if one["status"] == "blocked")
