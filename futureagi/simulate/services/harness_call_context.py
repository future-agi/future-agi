"""A hosted harness call's scenario context, for the evals that grade it.

The harness already stores, per call, what the scenario was (``row_data``), which sub-goals it checks
(the receipt), the tool calls the agent made (the ingested tool trace) and what the world recorded (the
trial state). An eval bound with ``data_injection.call_context`` receives this under
``call_context["harness"]``, so it can judge against the scenario's expected outcome and the agent's
actual tool timeline rather than the conversation alone. The harness's own verdicts are never part of
it: a platform eval grades the call on its own, not by repeating them.

Read-only and null-safe: a call with no harness receipt gets ``None`` (a native simulation keeps
today's ``call_context`` exactly), and every piece the call did not record is left out, never
invented and never an error. A hosted call's ``call_context`` also carries the conversation in order
(``transcript``) and leaves out the call's overall score, which is a grade.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.services.call_evidence import conversation_turns

RECEIPT_KEY = "hosted_harness_receipt"
WORLD_ACTIONS_KEY = "harness_world_actions"
WORKERS_KEY = "harness_workers"

# Bounds so one call never floods the judge; what is cut is counted.
MAX_TOOL_CALLS = 60
MAX_RECORD_CHANGES = 60
MAX_TEXT = 2000
MAX_TURNS = 200
# A longer conversation keeps its opening and its end within these; the turns between are counted, not sent.
MAX_TRANSCRIPT_CHARS = 40_000
# The whole harness context, as JSON, stays under this; the longest lists are cut first, and what is cut is
# counted.
MAX_CONTEXT_CHARS = 60_000

# Each call is sent with `at`, seconds into the call on the transcript's clock, so the judge can see which turn it
# belongs to.
_TOOL_FIELDS = (
    "name",
    "arguments",
    "result",
    "ok",
    "error",
    "refused",
    "agent",
    "delegated_to",
    "kind",
)


def _text(value: Any) -> Any:
    """A long text keeps its start and its end, where a turn's closing claim or a result's error sits, with
    the marker of its full length where the middle was cut."""
    if isinstance(value, str) and len(value) > MAX_TEXT:
        half = MAX_TEXT // 2
        return f"{value[:half]} ... [{len(value)} chars] ... {value[-half:]}"
    return value


def _clipped(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _clipped(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clipped(item) for item in value]
    return _text(value)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _entries(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [one for one in value if isinstance(one, Mapping)]


def _filled(value: Mapping[str, Any]) -> dict[str, Any]:
    """The entries that say something: empty strings, lists, mappings and nulls are left out."""
    return {
        str(key): item for key, item in value.items() if item not in (None, "", [], {})
    }


def _persona(value: Any) -> Any:
    """The persona as stored, with its empty fields left out: a JSON object kept as text is read back."""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return _text(value)
        if not isinstance(parsed, Mapping):
            return _text(value)
        value = parsed
    if isinstance(value, Mapping):
        return _clipped(_filled(value))
    return _clipped(value)


def _scenario(
    metadata: Mapping[str, Any], receipt: Mapping[str, Any], channel: str | None
) -> dict[str, Any]:
    row = _mapping(metadata.get("row_data"))
    found = {
        "key": metadata.get("harness_scenario_key") or receipt.get("scenario_key"),
        "situation": _text(row.get("situation")),
        "persona": _persona(row.get("persona")),
        "expected_outcome": _text(row.get("outcome")),
        "channel": channel,
    }
    return {key: value for key, value in found.items() if value not in (None, "", {})}


def _sub_goals(receipt: Mapping[str, Any]) -> list[str]:
    """What the scenario checks: each sub-goal's name only, never how the harness graded it."""
    return [
        _text(goal["name"])
        for goal in _entries(receipt.get("sub_goals"))
        if isinstance(goal.get("name"), str) and goal["name"]
    ]


def _tool_calls(provider_call_data: Any) -> tuple[list[dict[str, Any]], int]:
    livekit = _mapping(_mapping(provider_call_data).get("livekit"))
    calls = _entries(livekit.get("tool_calls"))
    shown = []
    for one in calls[:MAX_TOOL_CALLS]:
        kept = {field: one[field] for field in _TOOL_FIELDS if field in one}
        # Ingestion places each call on the transcript's clock as `start_time_ms`; the stored `at` is an epoch
        # time and is never sent.
        start = one.get("start_time_ms")
        if isinstance(start, int) and not isinstance(start, bool):
            kept = {"at": round(start / 1000, 1), **kept}
        shown.append(_clipped(kept))
    return shown, max(len(calls) - MAX_TOOL_CALLS, 0)


# The speaker of the one turn that marks where a cut transcript's gap is.
OMITTED_SPEAKER = "omitted"


def _conversation(call: Any) -> tuple[list[dict[str, Any]], int]:
    """The call's turns, cut to the bounds by keeping the opening and the end (where the outcome is), with the
    number of turns left out between them."""
    turns = [{**turn, "text": _text(turn["text"])} for turn in conversation_turns(call)]
    if len(turns) <= MAX_TURNS and _chars(turns) <= MAX_TRANSCRIPT_CHARS:
        return turns, 0
    head: list[dict[str, Any]] = []
    tail: list[dict[str, Any]] = []
    budget = MAX_TRANSCRIPT_CHARS
    low, high = 0, len(turns) - 1
    # Take turns alternately from each end while they fit.
    while low <= high and len(head) + len(tail) < MAX_TURNS:
        take_head = len(head) <= len(tail)
        turn = turns[low] if take_head else turns[high]
        if len(turn["text"]) > budget:
            break
        budget -= len(turn["text"])
        if take_head:
            head.append(turn)
            low += 1
        else:
            tail.append(turn)
            high -= 1
    left_out = len(turns) - len(head) - len(tail)
    # Mark where the gap is, so the judge does not read the end as following the opening.
    gap = [
        {
            "speaker": OMITTED_SPEAKER,
            "text": f"{left_out} turns left out here for length",
        }
    ]
    return head + (gap if left_out else []) + tail[::-1], left_out


def _chars(turns: list[dict[str, Any]]) -> int:
    return sum(len(turn["text"]) for turn in turns)


_START_LABELS = frozenset({"state", "against"})


def _world(metadata: Mapping[str, Any]) -> dict[str, Any]:
    trial = _mapping(metadata.get(TRIAL_STATE_KEY))
    world: dict[str, Any] = {}
    start = _filled(_mapping(trial.get("start")))
    # Only a start checked against the sealed seed, with nothing else, says nothing the judge can use. Any other
    # start (state "unknown" or "differs", one compared with the first trial instead, or tables) tells the judge
    # the trial may not have begun from a clean seed, so it is kept.
    plain_seed = (
        start.get("state") == "seeded" and start.get("against") == "sealed_seed"
    )
    if start and (set(start) - _START_LABELS or not plain_seed):
        world["start"] = _clipped(start)
    records = trial.get("records")
    if isinstance(records, Mapping):
        changes = _entries(records.get("changes"))
        if changes:
            world["changes"] = [
                _clipped(dict(one)) for one in changes[:MAX_RECORD_CHANGES]
            ]
        try:
            cut = max(int(records.get("truncated") or 0), 0) + max(
                len(changes) - MAX_RECORD_CHANGES, 0
            )
        except (TypeError, ValueError):
            cut = max(len(changes) - MAX_RECORD_CHANGES, 0)
        if cut:
            world["changes_not_shown"] = cut
    state_changes = _entries(trial.get("state_changes"))
    if state_changes:
        world["state_changes"] = [
            _clipped(dict(one)) for one in state_changes[:MAX_RECORD_CHANGES]
        ]
    # The end state's stored artifact is a content hash the judge cannot open, so it is not sent.
    actions = _entries(metadata.get(WORLD_ACTIONS_KEY))
    if actions:
        world["world_actor_actions"] = [
            _clipped(dict(one)) for one in actions[:MAX_RECORD_CHANGES]
        ]
    return world


def _workers(metadata: Mapping[str, Any]) -> dict[str, Any]:
    tree = _mapping(metadata.get(WORKERS_KEY))
    found: dict[str, Any] = {}
    coordinator = _mapping(tree.get("coordinator")).get("name")
    if coordinator:
        found["coordinator"] = coordinator
    workers = _entries(tree.get("workers"))
    if workers:
        found["workers"] = [_clipped(dict(one)) for one in workers]
    events = _entries(tree.get("events"))
    if events:
        found["events"] = [_clipped(dict(one)) for one in events[:MAX_TOOL_CALLS]]
    return found


def _injection(config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    config = config or {}
    return (
        (config.get("run_config") or {}).get("data_injection")
        or config.get("data_injection")
        or {}
    )


def call_context_for(
    call_execution: Any, config: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """The ``call_context`` an eval bound with ``config`` receives for this call, or ``None``.

    Built only when the binding turns ``data_injection.call_context`` on, because the call row holds
    personal data (``phone_number``, ``recording_url``). The fields are today's, unchanged, for any other
    call; a hosted harness call carries its scenario context under ``harness`` instead of those two.
    """
    from common.utils.data_injection import is_enabled

    if not is_enabled(_injection(config), "call_context"):
        return None
    context: dict[str, Any] = {
        "id": str(call_execution.id),
        "status": call_execution.status,
        "call_type": call_execution.call_type,
        "simulation_call_type": call_execution.simulation_call_type,
        "phone_number": call_execution.phone_number,
        "started_at": str(call_execution.started_at)
        if call_execution.started_at
        else None,
        "ended_at": str(call_execution.ended_at) if call_execution.ended_at else None,
        "duration_seconds": call_execution.duration_seconds,
        "recording_url": call_execution.recording_url,
        "call_summary": call_execution.call_summary,
        "ended_reason": call_execution.ended_reason,
        "error_message": call_execution.error_message,
        "message_count": call_execution.message_count,
        "overall_score": float(call_execution.overall_score)
        if call_execution.overall_score is not None
        else None,
    }
    harness = harness_call_context(call_execution)
    if harness is not None:
        # A hosted harness call turns the context on by itself, with no opt-in from the person: its phone
        # number and recording link are not sent. Its overall score is a grade of the call, which the judge
        # must not see before giving its own, and empty fields are left out.
        context.pop("phone_number")
        context.pop("recording_url")
        context.pop("overall_score")
        context = _filled(context)
        # The conversation itself, in order, so the judge can line the agent's words up with its tool calls.
        turns, not_shown = _conversation(call_execution)
        if turns:
            context["transcript"] = turns
            if not_shown:
                context["transcript_not_shown"] = not_shown
        context["harness"] = harness
    return context


def is_harness_call(call: Any) -> bool:
    """Whether the call was run by the hosted harness (it carries a receipt)."""
    return isinstance(
        _mapping(getattr(call, "call_metadata", None)).get(RECEIPT_KEY), Mapping
    )


def harness_call_context(call: Any) -> dict[str, Any] | None:
    """The scenario context of one hosted harness call, or ``None`` for any other call."""
    if not is_harness_call(call):
        return None
    metadata = _mapping(getattr(call, "call_metadata", None))
    receipt = metadata[RECEIPT_KEY]
    channel = metadata.get("call_channel") or getattr(
        call, "simulation_call_type", None
    )
    context: dict[str, Any] = {}
    scenario = _scenario(metadata, receipt, str(channel) if channel else None)
    if scenario:
        context["scenario"] = scenario
    goals = _sub_goals(receipt)
    if goals:
        context["sub_goals"] = goals
    calls, not_shown = _tool_calls(getattr(call, "provider_call_data", None))
    if calls:
        context["tool_calls"] = calls
        if not_shown:
            context["tool_calls_not_shown"] = not_shown
    world = _world(metadata)
    if world:
        context["world"] = world
    workers = _workers(metadata)
    if workers:
        context["workers"] = workers
    return _within_size(context)


# The lists a context is cut down along when it is too large, longest first: (parent key or None, list key).
_CUTTABLE = (
    (None, "tool_calls"),
    ("world", "changes"),
    ("world", "state_changes"),
    ("world", "world_actor_actions"),
    ("workers", "events"),
)


def _size(context: Mapping[str, Any]) -> int:
    return len(json.dumps(context, default=str))


def _within_size(context: dict[str, Any]) -> dict[str, Any]:
    """Halve the longest list until the context fits ``MAX_CONTEXT_CHARS``; each cut is counted beside it."""
    while _size(context) > MAX_CONTEXT_CHARS:
        lists = [
            (parent, key, holder[key])
            for parent, key in _CUTTABLE
            for holder in [context if parent is None else context.get(parent)]
            if isinstance(holder, dict)
            and isinstance(holder.get(key), list)
            and holder[key]
        ]
        if not lists:
            break
        parent, key, longest = max(lists, key=lambda found: _size({"list": found[2]}))
        holder = context if parent is None else context[parent]
        kept = len(longest) // 2
        holder[key] = longest[:kept]
        counter = f"{key}_not_shown"
        holder[counter] = int(holder.get(counter) or 0) + len(longest) - kept
    return context
