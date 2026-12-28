"""A hosted harness call's scenario, tool calls and world records for the evals that grade it, so they judge
against what the agent did and not the conversation alone. Never the harness's own verdicts."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from common.utils.data_injection import (
    HostedCallContext,
    effective_data_injection,
    is_enabled,
)
from evaluations.decision_models import has_decision_prefix, is_decision_model
from model_hub.utils.jev_templates import binding_model
from simulate.constants.hosted_harness import TRIAL_STATE_KEY
from simulate.services.call_evidence import conversation_turns, masked_secrets
from simulate.services.harness_workers import WORKERS_KEY
from simulate.services.hosted_harness_ingestion import WORLD_ACTIONS_KEY

RECEIPT_KEY = "hosted_harness_receipt"
# The call metadata this context reads; nothing else of it reaches the judge.
_READ_KEYS = (
    RECEIPT_KEY,
    "row_data",
    "call_channel",
    "harness_scenario_key",
    TRIAL_STATE_KEY,
    WORLD_ACTIONS_KEY,
    WORKERS_KEY,
)

# Bounds so one call never floods the judge; what is cut is counted.
MAX_TOOL_CALLS = 60
MAX_RECORD_CHANGES = 60
MAX_TEXT = 2000
MAX_TURNS = 200
MAX_TRANSCRIPT_CHARS = 40_000
MAX_CONTEXT_CHARS = 60_000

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
    """A long text keeps its start and end (where a closing claim or an error sits), marked with its length."""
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
    return {
        str(key): item for key, item in value.items() if item not in (None, "", [], {})
    }


def _persona(value: Any) -> Any:
    """A persona stored as JSON text is read back so its empty fields can be left out."""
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
    from simulate.services.harness_scenarios import (
        is_held_out_scenario,
        is_held_out_split,
    )

    row = _mapping(metadata.get("row_data"))
    visual_ep = _mapping(_mapping(metadata.get("alk_visual_artifacts")).get("corpus_episode"))
    ws_ep = _mapping(_mapping(_mapping(metadata.get("world_state")).get("episode")).get("corpus_episode"))
    receipt_ep = _mapping(_mapping(receipt.get("benchmark_artifacts")).get("corpus_episode"))
    held_out = (
        is_held_out_scenario(doc=row)
        or is_held_out_split(metadata.get("split"))
        or is_held_out_split(visual_ep.get("split"))
        or is_held_out_split(ws_ep.get("split"))
        or is_held_out_split(receipt_ep.get("split"))
    )
    found = {
        "key": metadata.get("harness_scenario_key") or receipt.get("scenario_key"),
        "situation": _text(row.get("situation")),
        "persona": _persona(row.get("persona")),
        "expected_outcome": None if held_out else _text(row.get("outcome")),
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
    # Masked as in the transcript before any clipping can split a secret past its pattern.
    calls = _entries(masked_secrets(livekit.get("tool_calls")))
    shown = []
    for one in calls[:MAX_TOOL_CALLS]:
        kept = {field: one[field] for field in _TOOL_FIELDS if field in one}
        # `at` on the transcript's clock lines a call up with its turn; the stored epoch `at` would not.
        start = one.get("start_time_ms")
        if isinstance(start, int) and not isinstance(start, bool):
            kept = {"at": round(start / 1000, 1), **kept}
        shown.append(_clipped(kept))
    return shown, max(len(calls) - MAX_TOOL_CALLS, 0)


# The speaker of the one turn that marks where a cut transcript's gap is.
OMITTED_SPEAKER = "omitted"


def _conversation(call: Any) -> tuple[list[dict[str, Any]], int]:
    """The call's turns; a long one keeps its opening and its end (where the outcome is) and counts the gap."""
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
    # A plain sealed-seed start tells the judge nothing; any other start means the trial may not have begun clean.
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


def runs_on_decision_model(
    template: Any, binding_config: Mapping[str, Any] | None, model: str | None = None
) -> bool:
    """Whether an eval bound with ``binding_config`` runs on a decision model (Jev and the like), which reject any
    context beyond the eval's own variables."""
    chosen = binding_model(template, model=model, runtime_config=binding_config)
    return is_decision_model(chosen) or has_decision_prefix(chosen)


def takes_call_context(
    template: Any, binding_config: Mapping[str, Any] | None, model: str | None = None
) -> bool:
    """Whether an eval reads the hosted call context: an agent eval not run on a decision model, the evals the
    picker offers call context to. Any other eval that turns call context on gets the plain call block, as on dev."""
    if getattr(template, "eval_type", None) != "agent":
        return False
    return not runs_on_decision_model(template, binding_config, model)


def call_context_for(
    call_execution: Any,
    config: Mapping[str, Any] | None,
    template: Any,
    model: str | None = None,
) -> dict[str, Any] | None:
    """The ``call_context`` an eval of ``template`` bound with ``config`` receives, or ``None`` unless it is an eval
    that reads one and the call context it runs with is on (the same setting its judge reads)."""
    if not takes_call_context(template, config, model) or not is_enabled(
        effective_data_injection(getattr(template, "config", None), config),
        "call_context",
    ):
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
        # On by default here, so no phone number or recording link; the overall score is a grade the judge must not see.
        context.pop("phone_number")
        context.pop("recording_url")
        context.pop("overall_score")
        # Masked like the transcript, since a summary or error can quote a secret.
        context = masked_secrets(_filled(context))
        turns, not_shown = _conversation(call_execution)
        if turns:
            context["transcript"] = turns
            if not_shown:
                context["transcript_not_shown"] = not_shown
        context["harness"] = harness
        return HostedCallContext(context)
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
    stored = _mapping(getattr(call, "call_metadata", None))
    # Only what is read here, masked as in the transcript before any clipping can split a secret past its pattern.
    metadata = _mapping(
        masked_secrets({key: stored[key] for key in _READ_KEYS if key in stored})
    )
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
    ("workers", "workers"),
    ("workers", "events"),
)


def _size(context: Mapping[str, Any]) -> int:
    return len(json.dumps(context, default=str))


def _within_size(context: dict[str, Any]) -> dict[str, Any]:
    """Halve the longest list until the context fits; each cut is counted beside it."""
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
