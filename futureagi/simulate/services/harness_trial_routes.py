"""One scenario's trials in a run lined up by route: who asked whom (or which tool was called), in order, and where the
trials first went different ways. Read from each trial's worker record; nothing is stored."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from simulate.types import (
    CallWorkersRecord,
    RouteCell,
    RouteCellState,
    RouteColumn,
    RouteComparison,
    RouteDifference,
    RouteParty,
    RouteSplit,
    RouteSplitGroup,
    RouteTrial,
    TrialRoute,
    TrialRoutes,
    WorkerStep,
)

# The routes compared: a whole record, or a read that ran and found no hand-off. Any other trial is listed, never
# compared, as its missing steps would read as steps it did not take.
COMPARED = ("recorded", "no_hand_off")
# How a hand-off's end reads in its cell: an answer is a step, a failure failed, a worker that never came back no answer.
_HAND_OFF_CELL: dict[str, RouteCellState] = {
    "finished": "step",
    "passed": "step",
    "failed": "failed",
    "no_return": "no_answer",
    "cut_off": "cut_off",
}


class TrialNotCompared(ValueError):
    """A trial asked to be compared is not one of the scenario's compared trials."""


@dataclass(frozen=True)
class Trial:
    """One trial as the run lists it, and its worker record; `route` says why there is no record to compare."""

    call_execution_id: str
    result: str
    record: CallWorkersRecord | None
    route: TrialRoute


def _local(record: CallWorkersRecord) -> dict[str, tuple[str, str | None]]:
    # A worker's id within the run and its name, so the same worker matches across trials.
    return {
        str(one["worker_id"]): (str(one["id"]), str(one["name"]))
        for one in record.get("workers") or []
    }


def _column(step: WorkerStep, record: CallWorkersRecord) -> RouteColumn:
    workers = _local(record)
    lead = record.get("coordinator")
    coordinator = lead["name"] if lead else None

    def who(
        worker_id: str | None, *, unknown: bool
    ) -> tuple[RouteParty, str | None, str | None]:
        """Who took part: a worker by its id within the run, the coordinator, or unknown when the record does not
        say; a worker the record does not list keeps its id and has no name."""
        if worker_id is not None:
            key = str(worker_id)
            local, name = workers[key] if key in workers else (key, None)
            return "worker", local, name
        if unknown:
            return "unknown", None, None
        return "coordinator", None, coordinator

    if step["kind"] == "handoff":
        handoff: Mapping[str, Any] = step.get("handoff") or step.get("returned") or {}
        # A hand-off the record names no maker for, and cannot place, was not shown to be the coordinator's.
        maker_kind, maker_id, maker = who(
            handoff.get("by"), unknown=step.get("relationship") == "unknown"
        )
        worker_kind, worker_id, worker = who(step["worker_id"], unknown=True)
        return {
            "key": f"handoff:{maker_kind}:{maker_id or ''}>{worker_kind}:{worker_id or ''}",
            "kind": "handoff",
            "from_kind": maker_kind,
            "from_id": maker_id,
            "from_name": maker,
            "to_kind": worker_kind,
            "to_id": worker_id,
            "to_name": worker,
            "tool": None,
        }
    call: Mapping[str, Any] = step.get("call") or {}
    caller_kind, caller_id, caller = who(
        step["worker_id"], unknown=call.get("attribution") == "unattributed"
    )
    tool = str(call.get("tool") or "")
    return {
        "key": f"tool:{caller_kind}:{caller_id or ''}:{tool}",
        "kind": "tool_call",
        "from_kind": caller_kind,
        "from_id": caller_id,
        "from_name": caller,
        "to_kind": None,
        "to_id": None,
        "to_name": None,
        "tool": tool,
    }


def _state(step: WorkerStep) -> RouteCellState:
    if step["kind"] == "handoff":
        return _HAND_OFF_CELL.get(str(step.get("end") or ""), "step")
    call: Mapping[str, Any] = step.get("call") or {}
    if call.get("refusal_code"):
        return "refused"
    return "failed" if call.get("status") == "error" else "step"


def _input(step: WorkerStep) -> str | None:
    """A tool call's input exactly as recorded, as a digest that ignores key order and keeps types (50 is not "50");
    a call with no input digests as no input. Null on a hand-off, when the record did not keep the input, or when its
    full content could not be read (the record holds a marker, not the input): such a call is never compared."""
    call: Mapping[str, Any] = step.get("call") or {}
    if step["kind"] == "handoff" or call.get("input_omitted"):
        return None
    if "input" in (call.get("content_unavailable") or ()):
        return None
    text = json.dumps(
        call.get("input"), sort_keys=True, separators=(",", ":"), default=repr
    )
    return hashlib.sha256(text.encode()).hexdigest()


# A column of a trial's route: the column, the step's key in the record (null for the caller's turn), its state and its
# tool input.
_Step = tuple[RouteColumn, int | None, RouteCellState, str | None]


def _turn(kind: str, coordinator: str | None, ended: bool) -> _Step:
    """The caller's message (`said`) or the reply to it (`reply`); a reply that never came reads no answer."""
    said = kind == "said"
    party: tuple[RouteParty, str | None] = ("caller", None)
    agent: tuple[RouteParty, str | None] = ("coordinator", coordinator)
    (from_kind, from_name), (to_kind, to_name) = (
        (party, agent) if said else (agent, party)
    )
    column: RouteColumn = {
        "key": f"{kind}:{from_kind}>{to_kind}",
        "kind": "said" if said else "reply",
        "from_kind": from_kind,
        "from_id": None,
        "from_name": from_name,
        "to_kind": to_kind,
        "to_id": None,
        "to_name": to_name,
        "tool": None,
    }
    return column, None, "step" if ended else "no_answer", None


def _route(
    record: CallWorkersRecord, tool_calls: bool, turns: bool = False
) -> list[_Step]:
    """Each step of the record that is a column, in reading order: its column, its key in the record, its state and
    its input. With `turns`, each turn the caller took opens with their message and closes with the reply."""
    steps = [
        (
            _column(step, record),
            step["key"],
            _state(step),
            _input(step),
            step.get("turn"),
        )
        for step in record.get("steps") or []
        if step["kind"] == "handoff" or tool_calls
    ]
    if not turns:
        return [step[:4] for step in steps]
    lead = record.get("coordinator")
    coordinator = lead["name"] if lead else None
    # Only a turn the caller opened has their message and a reply due; other work keeps its place before them.
    spoken = [
        one
        for one in record.get("turns") or []
        if one["expects_messages"] and one["request"] is not None
    ]
    numbers = {one["turn"] for one in spoken}
    # Work before the caller spoke comes first; work in no recorded turn (no time, or after the kept transcript) last.
    route: list[_Step] = [
        step[:4] for step in steps if step[4] is not None and step[4] not in numbers
    ]
    for one in spoken:
        route.append(_turn("said", coordinator, True))
        route.extend(step[:4] for step in steps if step[4] == one["turn"])
        route.append(_turn("reply", coordinator, one["response"] is not None))
    route.extend(step[:4] for step in steps if step[4] is None)
    return route


def _lined_up(
    routes: list[list[RouteColumn]],
) -> tuple[list[RouteColumn], list[list[int]]]:
    """The columns of every trial in one order, and each trial's steps' column positions. Each trial's own order is
    kept: a step repeating the column just before it stays in it (`repeated`), and a hand-off a trial makes after a
    column that another trial made it before gets a column of its own, so two trials that made the same hand-offs in a
    different order never line up as one route."""
    merged: list[RouteColumn] = []
    placed: list[list[RouteColumn]] = []
    for route in routes:
        at = -1
        mine: list[RouteColumn] = []
        for column in route:
            if at >= 0 and merged[at]["key"] == column["key"]:
                mine.append(merged[at])
                continue
            later = next(
                (
                    j
                    for j in range(at + 1, len(merged))
                    if merged[j]["key"] == column["key"]
                ),
                None,
            )
            if later is None:
                at += 1
                merged.insert(at, RouteColumn(**column))
            else:
                at = later
            mine.append(merged[at])
        placed.append(mine)
    positions = {id(one): index for index, one in enumerate(merged)}
    # A hand-off with a second column keeps its key apart, so each column's key is its own.
    seen: dict[str, int] = {}
    for one in merged:
        seen[one["key"]] = seen.get(one["key"], 0) + 1
        if seen[one["key"]] > 1:
            one["key"] = f"{one['key']}#{seen[one['key']]}"
    return merged, [[positions[id(one)] for one in mine] for mine in placed]


def _cell(found: list[tuple[int | None, RouteCellState, str | None]]) -> RouteCell:
    states = [state for _, state, _ in found]
    state: RouteCellState = (
        "repeated" if len(found) > 1 else states[0] if found else "absent"
    )
    return {
        "state": state,
        "step": found[0][0] if found else None,
        "steps": [key for key, _, _ in found if key is not None],
        "count": len(found),
        "states": states,
        "inputs": [kept for _, _, kept in found],
    }


def _same_way(column: RouteColumn, one: RouteCell, other: RouteCell) -> bool | None:
    """Whether two trials went the same way in a column: each occurrence ended the same, in order, and a tool was
    called with the same input each time. None when it can't be told: the ends match and the kept inputs do, but an
    input was not kept in one of them."""
    if (one["state"], one["states"]) != (other["state"], other["states"]):
        return False
    if column["kind"] != "tool_call":
        return True
    pairs = list(zip(one["inputs"], other["inputs"], strict=True))
    if any(a is not None and b is not None and a != b for a, b in pairs):
        return False
    return None if any(a is None or b is None for a, b in pairs) else True


def _split(columns: list[RouteColumn], trials: list[RouteTrial]) -> RouteSplit | None:
    """The first column where the compared trials did different things, and which trials did what there. Trials split
    on how each occurrence ended, in order; tool inputs show only in a comparison. The caller's turns never split
    trials, so the split reads the same with `compare`."""
    compared = [one for one in trials if one["cells"] is not None]
    for index, column in enumerate(columns):
        if column["kind"] in ("said", "reply"):
            continue
        groups: list[RouteSplitGroup] = []
        for trial in compared:
            cell = (trial["cells"] or [])[index]
            # Each occurrence's own end, in order: two trials that asked twice split when the asks ended differently.
            group = next(
                (
                    one
                    for one in groups
                    if (one["state"], one["states"]) == (cell["state"], cell["states"])
                ),
                None,
            )
            if group is None:
                group = {
                    "state": cell["state"],
                    "count": cell["count"],
                    "states": cell["states"],
                    "trials": [],
                }
                groups.append(group)
            group["trials"].append(trial["number"])
        if len(groups) > 1:
            return {"column": index, "key": column["key"], "groups": groups}
    return None


def _differs(
    column: RouteColumn, one: RouteCell, other: RouteCell
) -> RouteDifference | None:
    """What went differently in a row two trials did not take the same way: how it ended, or only the tool input."""
    same = _same_way(column, one, other)
    if same is not False:
        return None
    return (
        "end"
        if (one["state"], one["states"]) != (other["state"], other["states"])
        else "input"
    )


def _comparison(
    columns: list[RouteColumn], trials: list[RouteTrial], pair: tuple[int, int]
) -> RouteComparison:
    """Two trials side by side: every column either of them took, and whether the two went the same way there."""
    cells = {one["number"]: one["cells"] for one in trials}
    first, second = (cells.get(number) for number in pair)
    if first is None or second is None:
        raise TrialNotCompared(pair)
    return {
        "trials": list(pair),
        "rows": [
            {
                "column": index,
                "same": _same_way(column, first[index], second[index]),
                "differs": _differs(column, first[index], second[index]),
            }
            for index, column in enumerate(columns)
            if first[index]["count"] or second[index]["count"]
        ],
    }


def trial_routes(
    scenario_key: str,
    trials: list[Trial],
    *,
    tool_calls: bool = False,
    compare: tuple[int, int] | None = None,
) -> TrialRoutes:
    """The scenario's trials lined up: columns in order, each trial's cell in each, the first split, and the two
    trials in `compare` side by side, each caller turn its own columns there. Raises `TrialNotCompared` when either is
    not a compared trial."""
    routes: dict[int, list[_Step]] = {
        index: _route(one.record, tool_calls, compare is not None)
        if one.record is not None
        else []
        for index, one in enumerate(trials)
        if one.route in COMPARED
    }
    columns, positions = _lined_up(
        [[step[0] for step in route] for route in routes.values()]
    )
    at = dict(zip(routes, positions, strict=True))
    lined: list[RouteTrial] = []
    for index, one in enumerate(trials):
        route = routes.get(index)
        cells = None
        if route is not None:
            found: dict[int, list[tuple[int | None, RouteCellState, str | None]]] = {}
            for position, (_, number, state, kept) in zip(
                at[index], route, strict=True
            ):
                found.setdefault(position, []).append((number, state, kept))
            cells = [_cell(found.get(position, [])) for position in range(len(columns))]
        lined.append(
            {
                "number": index + 1,
                "call_execution_id": one.call_execution_id,
                "result": one.result,
                "route": one.route,
                "cells": cells,
            }
        )
    split = _split(columns, lined)
    return {
        "scenario_key": scenario_key,
        "tool_calls": tool_calls,
        "trials": lined,
        "columns": columns,
        "split": split,
        "same_route": split is None,
        "comparison": None if compare is None else _comparison(columns, lined, compare),
    }
