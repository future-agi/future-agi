"""What the tools of one turn returned, for the turns after it.

A turn had only "get_trace: Result with 4 fields" from the one before it. After a yes the
model then told facts nobody had read, and repeated calls that were refused. So a turn
saves what it has read, with its calls, and no client gets it (``snapshot_results.py``).

The turn that answers a question goes on with the one that asked. It reads the results
once more, as recorded data. Every other turn is told which ones it can still read, and
reads them with ``read_result``: text of somebody else that comes back by itself could
steer a turn that has read nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from ee.falcon_ai.context_manager import (
    ContextManager,
    frame_tool_result,
    without_blank_replies,
)
from ee.falcon_ai.saved_key_masking import mask_history
from ee.falcon_ai.toolkit.results import READ_TOOL_NAME

# The field of a saved tool call.
READ_KEY = "read"
# Of one result, and of all that one question keeps or one turn is shown.
MAX_RESULT_CHARS = 8_000
MAX_CHARS = 24_000
MIN_RESULT_CHARS = 200
_MAX_ARGS_CHARS = 300
# How far back a turn looks for results, in replies, and how many it is told of.
_MAX_REPLIES = 3
_MAX_TOLD = 30

_TITLE = (
    "What your tools had returned before you asked. Use it instead of reading the same "
    "again, do not repeat a call that was refused here, and tell no fact that is in "
    "neither this nor a new result. What was changed since then is not in it."
)


@dataclass
class Read:
    """One result as the model saw it."""

    handle: str
    view: str


def without_handle(read: Read) -> str:
    """The view without the handle and the calls that only worked in its own turn.

    Without a pattern: a line can be of somebody else, and one that first looks for blanks
    takes seconds for a line of ten thousand of them.
    """
    mark = f"[{read.handle}]"
    lines = []
    for line in read.view.split("\n"):
        if line.startswith(mark):
            # What follows the call is how to read on.
            line, call, _ = line[len(mark) :].strip().partition(f"{READ_TOOL_NAME}(")
            if call:
                line = line.rstrip().removesuffix("Read on:").rstrip()
            if not line:
                continue
        lines.append(line)
    return "\n".join(lines)


def _shares(sizes: Sequence[int], room: int, most: int) -> list[int]:
    """How much of each text is kept: short ones whole, long ones the same share."""
    shares = [0] * len(sizes)
    waiting = len(sizes)
    for at in sorted(range(len(sizes)), key=sizes.__getitem__):
        shares[at] = min(sizes[at], most, room // waiting)
        room -= shares[at]
        waiting -= 1
    return shares


def _cut(texts: Sequence[str], room: int) -> list[str]:
    """The texts within ``room``; "" for one of which next to nothing would be left."""
    shares = _shares([len(text) for text in texts], room, MAX_RESULT_CHARS)
    shorten = ContextManager().truncate_result
    return [
        text
        if share >= len(text)
        # The cut keeps some characters more than it is told for very small shares.
        else shorten(text, max_chars=share)
        if share >= 2 * MIN_RESULT_CHARS
        else ""
        for text, share in zip(texts, shares, strict=True)
    ]


def keep(log: Iterable[dict[str, Any]], read: dict[str, Read]) -> None:
    """Save with the calls of this turn what they returned. ``read``: by call ID."""
    calls = [call for call in log if call.get("call_id") in read]
    texts = [without_handle(read[call["call_id"]]) for call in calls]
    for call, text in zip(calls, _cut(texts, MAX_CHARS), strict=True):
        if text:
            call[READ_KEY] = text


def still_readable(history: Iterable[dict[str, Any]], results: Any, typed: str) -> str:
    """Put the results of the newest replies into the store of this turn, and say which
    they are, the newest reply first. "" when there are none.

    Not of the newest alone: after a yes that is the one with the change, and what the
    question was about stands in the reply before it.

    ``typed``: what the user wrote in this chat. Of the arguments only IDs, numbers and
    words of theirs are repeated, as everywhere in the history (``facts.py``).
    """
    from ee.agent_runtime.change_record import folded, told_arguments

    said = folded(typed)
    told: list[str] = []
    replies = [
        m for m in without_blank_replies(history) if m.get("role") == "assistant"
    ]
    for message in reversed(mask_history(replies[-_MAX_REPLIES:])):
        calls = [
            call
            for call in message.get("tool_calls") or []
            if isinstance(call, dict) and isinstance(call.get(READ_KEY), str)
        ]
        for call in calls[-(_MAX_TOLD - len(told)) :] if len(told) < _MAX_TOLD else ():
            name, args = str(call.get("tool_name")), call.get("params")
            args = args if isinstance(args, dict) and name != READ_TOOL_NAME else {}
            handle = results.bring_back(name, args, call[READ_KEY])
            shown = told_arguments(args, said, _MAX_ARGS_CHARS)
            name = re.sub(r"[^\w.:-]+", "_", name)[:100]
            told.append(f"{handle} = {name}({shown})")
    if not told:
        return ""
    return (
        "Results from before this message, whose contents you do not see here: "
        f"{'; '.join(told)}. Read one again with {READ_TOOL_NAME} before you tell a "
        "fact from it. What may have changed since, get anew."
    )


def read_before(history: Iterable[dict[str, Any]], max_chars: int) -> str:
    """What was read for the question that the newest reply of ``history`` ends with.

    Also for the questions right before it: a yes that led to the next question is part
    of the same request, and a yes that was stopped at once answered nothing. "" when
    nothing is known.
    """
    replies: list[list[dict[str, Any]]] = []
    for message in reversed(without_blank_replies(history)):
        if message.get("role") != "assistant":
            continue
        calls = [
            call for call in message.get("tool_calls") or [] if isinstance(call, dict)
        ]
        if not calls and not replies:
            # The question once more, after a yes that was meant for another one.
            continue
        if not any(call.get("requires_confirmation") for call in calls):
            break
        replies.append([call for call in calls if isinstance(call.get(READ_KEY), str)])
    room = min(MAX_CHARS, max_chars) - len(_TITLE)
    told: list[str] = []
    # The newest question first: older ones get what it leaves.
    for calls in replies:
        calls = mask_history([{"tool_calls": calls}])[0]["tool_calls"]
        # A handle among the arguments is none of this turn.
        heads = [
            READ_TOOL_NAME
            if call.get("tool_name") == READ_TOOL_NAME
            else f"{call.get('tool_name')} "
            + json.dumps(call.get("params") or {}, default=str)[:_MAX_ARGS_CHARS]
            for call in calls
        ]
        left = room - sum(len(head) + 2 for head in heads)
        if left < MIN_RESULT_CHARS:
            break
        texts = _cut([call[READ_KEY] for call in calls], left)
        part = [
            f"{head}\n{text}" for head, text in zip(heads, texts, strict=True) if text
        ]
        room -= sum(len(text) + 2 for text in part)
        told = part + told
    framed = frame_tool_result("\n\n".join(told))
    return f"{_TITLE}\n{framed}" if told else ""
