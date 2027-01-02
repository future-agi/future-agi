"""What a v2 judge run says about itself, in its result or with its failure.

The same keys go to ``agent_metadata`` of a stored verdict and to
``GradingError.diagnostics`` of a failed one. They hold names, counts and codes,
never text of an input or a reply. Legacy runs record nothing here.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ee.agent_runtime.contracts import EngineChoice

ENGINE_RECORD_KEYS = (
    "engine",
    "engine_version",
    "profile",
    "reason",
    "takeover",
    "finish",
    "model_calls",
    "calibration",
    "evidence_gaps",
    # Which inputs and how many examples a gap is about.
    "evidence_gap_details",
    "unread_inputs",
)

# Why the host asks for the verdict although the judge was still reading.
_STOPPED_READING = ("input_budget", "deadline", "output_limit", "window", "empty_reply")


@dataclass
class EvidenceGaps:
    """What this verdict had to do without, by code."""

    codes: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def add(self, code: str, detail: Any = None) -> None:
        if code not in self.codes:
            self.codes.append(code)
        if detail:
            self.details[code] = detail

    def add_inputs(self, *, empty: Iterable[str], missing: Iterable[str]) -> None:
        named = {"empty": list(empty), "not_provided": list(missing)}
        if any(named.values()):
            self.add(
                "empty_inputs", {key: names for key, names in named.items() if names}
            )


def engine_record(
    choice: EngineChoice,
    run_info: dict[str, Any] | None,
    *,
    calibration: dict[str, Any] | None,
    gaps: EvidenceGaps,
    tool_log: Sequence[dict[str, Any]] = (),
    loaded: Iterable[str] = (),
    listing_only: bool = False,
) -> dict[str, Any]:
    """The record of one run. ``run_info`` is ``AgentLoop.run_info``, or None when
    the run ended before its first model call. ``loaded`` names what the judge could
    open with a tool: a root of ``explore_trace`` or a handle of ``read_result``.
    ``listing_only``: the spans stand nowhere but behind the tool, so a judge that
    only listed them has not seen what they hold."""
    info = run_info or {}
    if info.get("finish") == "turn_limit":
        gaps.add("turn_limit")
    if info.get("second_look_open"):
        gaps.add("second_look_open")
    if info.get("finish") in _STOPPED_READING:
        gaps.add("stopped_while_reading", info["finish"])
    done = [call for call in tool_log if call.get("status") != "error"]
    if tool_log and not done:
        gaps.add("tools_failed", len(tool_log))
    if info.get("before_opening") or (listing_only and only_listed(tool_log)):
        gaps.add("only_listed")
    opened = {_opened_by(call) for call in done}
    if info.get("trimmed_results"):
        gaps.add("evidence_trimmed", info["trimmed_results"])
    record: dict[str, Any] = {
        "engine": choice.name,
        "engine_version": info.get("engine_version"),
        "profile": choice.profile,
        "reason": choice.reason,
        "takeover": info.get("takeover"),
        "finish": info.get("finish"),
        "model_calls": info.get("model_calls", 0),
        "calibration": calibration,
        "evidence_gaps": list(gaps.codes),
        # No gap: the judge may not have needed them.
        "unread_inputs": len(set(loaded) - opened),
    }
    if gaps.details:
        record["evidence_gap_details"] = dict(gaps.details)
    return record


# What of a trace or a session these actions show: names, types, counts, times.
_LISTING_ACTIONS = frozenset(
    "keys summary search filter_spans span_tree errors slow_spans list_trace_spans".split()
)


def only_listed(tool_log: Sequence[dict[str, Any]]) -> bool:
    """Whether a judge has looked at a trace or a session and opened nothing of it."""
    done = [call for call in tool_log if call.get("status") != "error"]
    actions = [
        (call.get("params") or {}).get("action")
        for call in done
        if call.get("tool_name") == "explore_trace"
    ]
    return (
        bool(actions)
        and _LISTING_ACTIONS.issuperset(actions)
        and all(call.get("tool_name") != "read_result" for call in done)
    )


def _opened_by(call: dict[str, Any]) -> str | None:
    params = call.get("params") or {}
    if call.get("tool_name") == "read_result":
        return params.get("handle")
    if call.get("tool_name") == "explore_trace":
        return params.get("root") or "row"
    return None
