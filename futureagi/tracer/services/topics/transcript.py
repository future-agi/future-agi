"""A unit's conversation as the topic page shows it (E11 cards, E12 drawer).

The text comes from Insights' unit loaders (``ee.agenthub.insights.units``),
read lazily so an edition without them reads nothing. Their grammar, one
line at a time:

    [Turn 2] User: where is my refund        a user message (no marker on traces)
    Tool refund.create {"id": 7} -> ERROR pending      a tool call and its reply
      -> more of what the call returned       a continuation of the call
    Step answer (turn) -> ERROR timeout       a failed step
    Assistant: Your refund is done.           the agent's reply
    [… 3 turns omitted …]                     turns left out of a long session

``broke_turn`` on a reading is the 1-based ``[Turn N]`` exchange number (1
for a trace), so the agent reply of that exchange is where it broke. A
recorded call is one exchange of many replies (``holds_call``): the one that
broke is the one its reading quotes.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import structlog

from tracer.utils.skill_files_read import nonspan_attributes, reserved_value_key

logger = structlog.get_logger(__name__)

# The API's outcome buckets (CONTRACT §2.2), from what a reading recorded.
OUTCOME_BUCKETS = {
    "resolved": "resolved",
    "partially_resolved": "partial",
    "escalated": "escalated",
    "unresolved": "unresolved",
    "abandoned": "unresolved",
    "unclear": "unclear",
}
# The fact outcomes each bucket holds.
BUCKET_OUTCOMES = {
    "resolved": ("resolved",),
    "partial": ("partially_resolved",),
    "escalated": ("escalated",),
    "unresolved": ("unresolved", "abandoned"),
    "unclear": ("unclear",),
}
BUCKETS = ("resolved", "partial", "escalated", "unresolved", "unclear")

# As long as the loaders make a whole conversation (``units.SESSION_CHARS``), so
# a message is shown whole, or with the loaders' own note where it was cut.
TEXT_CHARS = 24000
CHIP_CHARS = 60
UNREAD_NOTE = "[tool calls and other steps could not be read for this analysis]"
CALL_NOTE = (
    "[recorded call: only the transcript its provider sends is visible to this "
    "analysis]"
)
# What stands in a quote for a value redaction replaced in the text it was
# taken from ("<EMAIL_ADDRESS>"), also where the quote was cut inside it.
_REPLACED = re.compile(r"<[A-Z_]+(?:>|$)")

_USER = re.compile(r"^\s*(?:\[Turn (\d+)\] )?User: ?(.*)$")
_AGENT = re.compile(r"^\s*Assistant: ?(.*)$")
_TOOL = re.compile(r'^\s*(Tool|Step) ("(?:[^"\\]|\\.)*"|\S+)(.*)$')
_RETURNED = re.compile(r"^\s*-> ?(.*)$")
_OMITTED = re.compile(r"^\[… (\d+) (?:turns|steps) omitted …\]$")
_EARLIER = re.compile(r"^\[(\d+) earlier sessions not shown\]$")
_ERROR = re.compile(r"(?:^|\s)-> ?ERROR(?:\s|$)")
# The words a tool reply says the step did not happen with, as the topic
# page reads them (topicPageModel.brokeReason).
_TOOL_SAID_NO = re.compile(r"error|pending|declined|timeout|undefined|failed", re.I)

# Chip order: the system dimensions people split by first, then the rest by
# key. user_id is shown elsewhere, never as a chip.
CHIP_KEYS = (
    "prompt_version",
    "service_version",
    "model",
    "provider",
    "environment",
    "tool_name",
    "language",
)
CHIP_LABELS = {
    "prompt_version": "Prompt version",
    "service_version": "Version",
    "model": "Model",
    "provider": "Provider",
    "environment": "Environment",
    "tool_name": "Tool",
    "language": "Language",
}
_SKIPPED_KEYS = frozenset({"user_id"})

LINK_FILTER_PARAM = "observeLinkFilter"
DAY = timedelta(days=1)


def bucket(outcome: str | None) -> str:
    """The API bucket of a reading's outcome; anything unknown is unclear."""
    return OUTCOME_BUCKETS.get(str(outcome or ""), "unclear")


def canonical_unit_id(unit: str, raw) -> str:
    """A session id as facts key it (a dashed lower-case UUID when it
    parses); a trace id as it is."""
    text = str(raw or "").strip()
    if unit != "sessions":
        return text
    try:
        return str(uuid.UUID(text))
    except (ValueError, AttributeError, TypeError):
        return text


def cut(text, limit: int) -> str:
    """``text`` in at most ``limit`` characters, cut at a word with "…"."""
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    head = value[: max(1, limit - 1)]
    space = head.rfind(" ")
    if space > limit // 2:
        head = head[:space]
    return head.rstrip(" ,;:.") + "…"


def _label_of(key: str) -> str:
    if key in CHIP_LABELS:
        return CHIP_LABELS[key]
    if key.startswith("annotation."):
        key = key[len("annotation.") :]
    words = re.sub(r"[._]+", " ", key).strip()
    return words[:1].upper() + words[1:] if words else key


def _chip_value(value) -> str | None:
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    text = str(value).strip()
    if not text:
        return None
    return cut(text, CHIP_CHARS)


def chips_for(attrs: dict | None, limit: int = 6) -> list[dict]:
    """The unit's attributes as chips ``{key, label, value}``: the known
    system dimensions first in a fixed order, then the rest by key, at most
    ``limit``. The attributes are read without skill file-read evidence
    (``nonspan_attributes``), and a key whose values are never read back
    (``reserved_value_key``: the ``fi`` and ``fi.skill`` containers too) is
    never a chip."""
    attrs = nonspan_attributes(attrs) if isinstance(attrs, dict) else {}
    known = [key for key in CHIP_KEYS if key in attrs]
    rest = sorted(
        key
        for key in attrs
        if key not in CHIP_KEYS
        and key not in _SKIPPED_KEYS
        and isinstance(key, str)
        and not reserved_value_key(key)
    )
    chips = []
    for key in [*known, *rest]:
        value = _chip_value(attrs.get(key))
        if value is None:
            continue
        chips.append({"key": key, "label": _label_of(key), "value": value})
        if len(chips) >= max(0, int(limit)):
            break
    return chips


def _tool_name(raw: str) -> str:
    if raw.startswith('"'):
        try:
            value = json.loads(raw)
        except ValueError:
            return raw.strip('"')
        return str(value)
    return raw


def _message(index, role, text, exchange, *, tool=None, omitted=0) -> dict:
    return {
        "index": index,
        "role": role,
        "text": text,
        "tool": tool,
        "broke": False,
        "turn": exchange,
        "omitted_before": omitted,
    }


def holds_call(content: str | None) -> bool:
    """Whether a unit's text holds a recorded call, whose messages are all of
    one exchange: which exchange broke doesn't say which reply did."""
    return CALL_NOTE in str(content or "").splitlines()


def _holds(text: str, quote: str) -> bool:
    """Whether ``text`` holds ``quote``, with any words where redaction had
    replaced a value."""
    at = 0
    for part in _REPLACED.split(quote):
        at = text.find(part, at)
        if at < 0:
            return False
        at += len(part)
    return True


def _quoted_reply(messages: list[dict], quotes) -> dict | None:
    """The agent message that the first of a reading's ``quotes`` to hold
    words of the agent was taken from: a reading quotes what went wrong
    before what shows it. A quote's words are whoever's said them first."""
    for item in quotes or []:
        quote = str(item.get("quote") or "") if isinstance(item, dict) else ""
        if not re.search(r"\w", _REPLACED.sub("", quote)):
            continue
        for message in messages:
            # Below a tool's line is what it returned; below a speaker's, what
            # someone else said after them.
            own = message["text"]
            if message["role"] != "tool":
                own = own.partition("\n")[0]
            if _holds(own, quote):
                if message["role"] == "agent":
                    return message
                break
    return None


def parse_turns(
    content: str | None, *, unit: str = "sessions", broke_turn=None, quotes=None
) -> list[dict]:
    """The unit text as messages ``{index, role: user|agent|tool, text, tool:
    {name, status} | None, broke, turn, omitted_before}``. ``broke`` marks the
    last agent message of exchange ``broke_turn`` or, in a text that holds a
    recorded call, the one there that the reading's ``quotes`` come from, and
    none when they hold no words of the agent. Omitted-turn notes add to the
    next message's ``omitted_before``; the unread note is dropped."""
    messages: list[dict] = []
    exchange = 0
    omitted = 0
    for raw in str(content or "").splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped == UNREAD_NOTE:
            continue
        note = _OMITTED.match(stripped) or _EARLIER.match(stripped)
        if note:
            omitted += int(note.group(1))
            continue
        user = _USER.match(line)
        if user:
            exchange = int(user.group(1)) if user.group(1) else max(exchange, 1)
            messages.append(
                _message(
                    len(messages), "user", user.group(2), exchange, omitted=omitted
                )
            )
            omitted = 0
            continue
        agent = _AGENT.match(line)
        if agent:
            messages.append(
                _message(
                    len(messages),
                    "agent",
                    agent.group(1),
                    max(exchange, 1),
                    omitted=omitted,
                )
            )
            omitted = 0
            continue
        call = _TOOL.match(line)
        if call:
            kind = call.group(1)
            status = "error" if _ERROR.search(call.group(3) or "") else "ok"
            messages.append(
                _message(
                    len(messages),
                    "tool",
                    stripped[len(kind) + 1 :],
                    max(exchange, 1),
                    tool={"name": _tool_name(call.group(2)), "status": status},
                    omitted=omitted,
                )
            )
            omitted = 0
            continue
        returned = _RETURNED.match(line)
        if returned and messages:
            last = messages[-1]
            last["text"] = f"{last['text']}\n-> {returned.group(1)}".rstrip()
            if last["tool"] is not None and returned.group(1).startswith("ERROR"):
                last["tool"]["status"] = "error"
            continue
        if messages:
            messages[-1]["text"] = f"{messages[-1]['text']}\n{stripped}"
    for message in messages:
        message["text"] = message["text"][:TEXT_CHARS]
    if broke_turn is not None:
        try:
            target = int(broke_turn)
        except (TypeError, ValueError):
            target = None
        said = [m for m in messages if m["turn"] == target]
        if holds_call(content):
            broke = _quoted_reply(said, quotes)
        else:
            broke = next((m for m in reversed(said) if m["role"] == "agent"), None)
        if broke is not None:
            broke["broke"] = True
    return messages


def timeline(turns: list[dict]) -> list[dict]:
    """One entry per message: ``{turn, role, status: ok|error|broke}``."""
    out = []
    for message in turns:
        if message.get("broke"):
            status = "broke"
        elif (message.get("tool") or {}).get("status") == "error":
            status = "error"
        else:
            status = "ok"
        out.append(
            {"turn": message.get("turn", 1), "role": message["role"], "status": status}
        )
    return out


def ask_and_reply(
    turns: list[dict], *, call: bool = False
) -> tuple[str, str, int | None]:
    """The first user message, the agent reply that broke (else the last
    agent reply), and the exchange it broke in. A ``call`` that no reply is
    known to have broken has none: its last one is often only a goodbye."""
    ask = next((m["text"] for m in turns if m["role"] == "user"), "")
    broke = next((m for m in turns if m.get("broke")), None)
    if broke is not None:
        return ask, broke["text"], broke.get("turn")
    if call:
        return ask, "", None
    agents = [m for m in turns if m["role"] == "agent"]
    return ask, (agents[-1]["text"] if agents else ""), None


def tool_failed(turns: list[dict]) -> bool:
    """Whether a tool reply in the conversation says the step did not
    happen (an error, or a pending, declined or failed result). An example
    card then gives the reason the transcript gives for where it broke."""
    return any(
        m["role"] == "tool"
        and (
            (m.get("tool") or {}).get("status") == "error"
            or _TOOL_SAID_NO.search(m.get("text") or "") is not None
        )
        for m in turns
    )


def load_turns(project_id, unit: str, unit_ids) -> dict[str, dict]:
    """Each readable unit's text: ``{unit_id: {content, trace_ids, time,
    content_unavailable}}``, keyed by the canonical unit id. ``{}`` when this
    edition has no unit loaders. A failed read raises; callers decide what
    to show.

    A unit whose stored text exists but whose full content could not be
    read (lost or corrupt trajectory items, the kill switch) is kept, with
    no content and ``content_unavailable`` set, so a caller can say its text
    can't be shown rather than that it is gone; it never carries a preview.
    A unit with no readable text at all is left out."""
    ids = [str(unit_id) for unit_id in unit_ids or [] if unit_id]
    if not ids:
        return {}
    try:
        from ee.agenthub.insights import units as unit_texts
    except ImportError:
        return {}
    loader = unit_texts.load_traces if unit == "traces" else unit_texts.load_sessions
    loaded = loader(str(project_id), ids) or {}
    out: dict[str, dict] = {}
    for unit_id, text in loaded.items():
        unavailable = bool(getattr(text, "content_unavailable", False))
        content = "" if unavailable else getattr(text, "content", "") or ""
        if not (unavailable or content.strip()):
            continue
        metrics = getattr(text, "metrics", None) or {}
        out[canonical_unit_id(unit, unit_id)] = {
            "content": content,
            "trace_ids": [str(t) for t in metrics.get("source_trace_ids") or [] if t],
            "time": getattr(text, "time", None),
            "content_unavailable": unavailable,
        }
    return out


def was_deleted(project_id, unit: str, unit_id: str) -> bool:
    """Whether a unit whose text is gone was deleted, rather than aged out or
    never kept: it is marked deleted in Postgres, or every span ClickHouse
    still holds of it is a tombstone (a trace sent by a collector has no
    Postgres row). A session is looked for under its merged ids too. Raises
    when either can't be read."""
    from tracer.services.analysis_retention import (
        deleted_source_ids,
        equivalent_session_ids,
    )
    from tracer.services.clickhouse.v2 import collector_tombstones

    whole_session = unit != "traces"
    traces, sessions = deleted_source_ids(
        project_id,
        trace_ids=[] if whole_session else [unit_id],
        session_ids=[unit_id] if whole_session else [],
    )
    if traces or sessions:
        return True
    if not collector_tombstones.clickhouse_reads_enabled():
        return False
    if not whole_session:
        return collector_tombstones.every_span_deleted(project_id, trace_ids=[unit_id])
    merged = {str(uuid.UUID(value)) for value in equivalent_session_ids([unit_id])}
    return collector_tombstones.every_span_deleted(
        project_id, session_ids=sorted(merged)
    )


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _aware(value) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def session_url(project_id, session_id: str, started_at=None, *, now=None) -> str:
    """The Traces list filtered to one session, on days that hold it (the
    shape ``insightsLinks.sessionTracesLink`` builds)."""
    params = {"tab": "traces", "selectedTab": "trace"}
    at = _aware(started_at)
    if at is not None:
        current = _aware(now) or datetime.now(UTC)
        end = min(current, at + 2 * DAY)
        params["primaryTraceDateFilter"] = json.dumps(
            {"dateFilter": [_stamp(at - DAY), _stamp(end)], "dateOption": "Custom"},
            separators=(",", ":"),
        )
    params[LINK_FILTER_PARAM] = json.dumps(
        [
            {
                "column_id": "session_id",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": session_id,
                },
            }
        ],
        separators=(",", ":"),
    )
    return f"/dashboard/observe/{project_id}/llm-tracing?{urlencode(params)}"


def links(
    project_id, unit: str, unit_id: str, started_at=None, trace_ids=None, *, now=None
) -> dict:
    """Where the unit opens in Observe: ``session_url`` (sessions only) and
    ``trace_url`` (the trace, or the session's last trace; null without
    one)."""
    trace_id: str | None
    if unit == "traces":
        trace_id = unit_id
        session = None
    else:
        ids = [t for t in trace_ids or [] if t]
        trace_id = ids[-1] if ids else None
        session = session_url(project_id, unit_id, started_at, now=now)
    trace = f"/dashboard/observe/{project_id}/trace/{trace_id}" if trace_id else None
    return {"session_url": session, "trace_url": trace}
