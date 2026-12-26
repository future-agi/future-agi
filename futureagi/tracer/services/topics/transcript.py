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
# How much of one message, and of a conversation's, the drawer is sent as it
# was written (``whole_messages``).
WHOLE_CHARS = 40_000
CONVERSATION_CHARS = 400_000
# How many exchanges the reading left out the drawer is sent (``_put_back``).
WHOLE_TURNS = 500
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
_OMITTED = re.compile(r"^\[… (\d+) turns omitted …\]$")
_STEPS_OMITTED = re.compile(r"^\[… \d+ steps omitted …\]$")
_EARLIER = re.compile(r"^\[(\d+) earlier sessions not shown\]$")
# What a message held that is no text, and what was cut from it, as the
# loaders note them.
_ATTACHED = re.compile(r"\[(?:image|audio) attached: [^\[\]]*\]")
_NOTED = re.compile(r"\[[^\[\]]*\bthis analysis\]")
# Where a long message was cut (``units.CUT_NOTE``).
_CUT = re.compile(r"\[\d+ characters left out by this analysis\]")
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
# Whose it is and which it is are shown elsewhere, or not at all; and what a
# tracing library says of its own spans says nothing of the conversation.
_SKIPPED_KEYS = frozenset({"user_id", "user.id", "session.id"})
_SKIPPED_PREFIX = "gen_ai."

# What the user did, as a reading notes it, in the order a person reads it.
SIGNALS = ("reasked", "corrected", "asked_human", "left_mid")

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
        and not key.startswith(_SKIPPED_PREFIX)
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


def _message(
    index, role, text, exchange, *, tool=None, omitted=0, unlisted=False
) -> dict:
    return {
        "index": index,
        "role": role,
        "text": text,
        "tool": tool,
        "broke": False,
        "turn": exchange,
        "omitted_before": omitted,
        "steps_unlisted": unlisted,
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


def _mark_broke(messages: list[dict], broke_turn, *, call=False, quotes=None) -> None:
    """Marks the agent message of exchange ``broke_turn`` that broke: its last
    one or, in a text that holds a recorded ``call``, the one the reading's
    ``quotes`` come from (``_quoted_reply``)."""
    try:
        target = int(broke_turn)
    except (TypeError, ValueError):
        return
    said = [m for m in messages if m["turn"] == target]
    if call:
        broke = _quoted_reply(said, quotes)
    else:
        broke = next((m for m in reversed(said) if m["role"] == "agent"), None)
    if broke is not None:
        broke["broke"] = True


def parse_turns(
    content: str | None, *, unit: str = "sessions", broke_turn=None, quotes=None
) -> list[dict]:
    """The unit text as messages ``{index, role: user|agent|tool, text, tool:
    {name, status} | None, broke, turn, omitted_before, steps_unlisted}``.
    ``broke`` marks the last agent message of exchange ``broke_turn`` or, in a
    text that holds a recorded call, the one there that the reading's
    ``quotes`` come from, and none when they hold no words of the agent.
    Omitted-turn notes add to the next message's ``omitted_before``, and a
    note of steps left out sets its ``steps_unlisted``; the unread note is
    dropped."""
    messages: list[dict] = []
    exchange = 0
    omitted = 0
    unlisted = False
    for raw in str(content or "").splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped == UNREAD_NOTE:
            continue
        if _STEPS_OMITTED.match(stripped):
            unlisted = True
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
                    unlisted=unlisted,
                )
            )
            omitted, unlisted = 0, False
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
                    unlisted=unlisted,
                )
            )
            omitted, unlisted = 0, False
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
        _mark_broke(messages, broke_turn, call=holds_call(content), quotes=quotes)
    return messages


def _is_written(text: str, written: str) -> bool:
    """Whether ``text``, a message as the model reads it (on one line, a long
    one cut), is ``written``: all of it or, when it was cut, its start. The
    loaders' notes are left out of both."""
    read, wrote = (" ".join(_NOTED.sub(" ", t).split()) for t in (text, written))
    if _CUT.search(text):
        return wrote.startswith(read[:60].rstrip())
    return read == wrote


def _shown(text) -> str:
    """A written message as the drawer is sent it, at most WHOLE_CHARS."""
    written = str(text or "").strip()
    if len(written) <= WHOLE_CHARS:
        return written
    return f"{written[: WHOLE_CHARS - 1]}…"


def _put_back(turns: list[dict], said: list, room: int) -> list[dict]:
    """The messages with every exchange the text the model reads left out (a
    long conversation is cut to what a reading takes) back in its place, as
    ``said`` holds it. Its tool calls were not read, so it says they are not
    listed (``steps_unlisted``). An exchange past ``room`` characters, or
    WHOLE_TURNS of them, stays counted in the next message's
    ``omitted_before``."""
    read: dict[int, list[dict]] = {}
    for message in turns:
        read.setdefault(message["turn"], []).append(message)
    if all(exchange in read for exchange in range(1, len(said) + 1)):
        return turns
    out: list[dict] = []
    put, left_out = 0, 0
    for exchange in sorted({*range(1, len(said) + 1), *read}):
        if exchange in read:
            messages = read[exchange]
        else:
            texts = [_shown(text) for text in said[exchange - 1]]
            size = sum(map(len, texts))
            if put >= WHOLE_TURNS or size > room:
                left_out += 1
                continue
            put, room = put + 1, room - size
            messages = [
                _message(0, role, text, exchange, unlisted=True)
                for role, text in zip(("user", "agent"), texts, strict=True)
                if text
            ]
        if messages:
            messages[0]["omitted_before"] = left_out
            left_out = 0
        out.extend(messages)
    for index, message in enumerate(out):
        message["index"] = index
    return out


def whole_messages(turns: list[dict], said, *, broke_turn=None) -> list[dict]:
    """The conversation as it was written: what the user and the agent wrote
    whole, with its line breaks, where the text the model reads holds each on
    one line, cuts a long one and leaves out turns of a long conversation
    (``_put_back``). ``said`` is each exchange's ``(user's, agent's)``, oldest
    first: of an exchange with several, as a recorded call is, the user's
    first with words and the agent's last. A message not found there, or past
    what the drawer is sent of a conversation, stays as it was read.
    ``broke_turn`` as ``parse_turns`` takes it, for an exchange only found
    here."""
    said = list(said or [])
    asks = {
        m["turn"]: m["index"]
        for m in reversed(turns)
        if m["role"] == "user" and m["text"].strip()
    }
    replies = {m["turn"]: m["index"] for m in turns if m["role"] == "agent"}
    room = CONVERSATION_CHARS
    for message in turns:
        exchange, role = message["turn"], message["role"]
        if not 1 <= exchange <= len(said) or role not in ("user", "agent"):
            continue
        whose = asks if role == "user" else replies
        if whose.get(exchange) != message["index"]:
            continue
        written = str(said[exchange - 1][role == "agent"] or "").strip()
        if not written or not _is_written(message["text"], written):
            continue
        written = _shown(written)
        if len(written) > room:
            continue
        room -= len(written)
        notes = [n for n in _ATTACHED.findall(message["text"]) if n not in written]
        message["text"] = "\n".join([written, *notes])
    turns = _put_back(turns, said, room)
    if broke_turn is not None and not any(message["broke"] for message in turns):
        _mark_broke(turns, broke_turn)
    return turns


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


def load_turns(
    project_id, unit: str, unit_ids, *, whole: bool = False
) -> dict[str, dict]:
    """Each readable unit's text: ``{unit_id: {content, trace_ids, time,
    content_unavailable}}``, keyed by the canonical unit id; ``whole`` adds
    ``said``, its messages as they were written (``whole_messages``). ``{}``
    when this edition has no unit loaders. A failed read raises; callers
    decide what to show.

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
    loaded = loader(str(project_id), ids, **({"whole": True} if whole else {})) or {}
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
            **({"said": list(getattr(text, "said", None) or [])} if whole else {}),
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
