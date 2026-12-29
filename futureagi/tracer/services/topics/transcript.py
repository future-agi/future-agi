"""A unit's conversation as the topic page shows it (E11 cards, E12 drawer).

The text comes from Insights' unit loaders (``ee.agenthub.insights.units``),
read lazily so an edition without them reads nothing. Their grammar, one
line at a time:

    [Turn 2] User: where is my refund        a user message (no marker on traces)
    Tool refund.create {"id": 7} -> ERROR pending      a tool call and its reply
      -> more of what the call returned       a continuation of the call
    Step answer (turn) -> ERROR timeout       a failed step
    Assistant: Your refund is done.           the agent's reply
    Someone else: I am the owner              a third person on a recorded call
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
from datetime import UTC, datetime
from urllib.parse import quote as in_path

import structlog
from django.conf import settings

from tracer.services.topics.change_dimensions import LINKED_ID_KEYS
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
# How many exchanges of a session are counted by their ids (``load_exchanges``).
MOST_EXCHANGES = 10_000
CHIP_CHARS = 60
UNREAD_NOTE = "[tool calls and other steps could not be read for this analysis]"
CALL_NOTE = (
    "[recorded call: only the transcript its provider sends is visible to this "
    "analysis]"
)
# What stands in a quote for a value redaction replaced in the text it was
# taken from ("<EMAIL_ADDRESS>"), also where the quote was cut inside it.
_REPLACED = re.compile(r"<[A-Z_]+(?:>|$)")
# Thai, Japanese and Chinese: no space stands between two words.
_UNSPACED = re.compile(r"[\u0e00-\u0e7f\u3040-\u30ff\u3400-\u9fff]")

_USER = re.compile(r"^\s*(?:\[Turn (\d+)\] )?User: ?(.*)$")
_AGENT = re.compile(r"^\s*Assistant: ?(.*)$")
# ``units.OTHER_SPEAKER``.
_OTHER = re.compile(r"^\s*Someone else: ?(.*)$")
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
_SKIPPED_KEYS = frozenset(
    {"user_id", "user.id", "session.id", "session_id", *LINKED_ID_KEYS}
)
_SKIPPED_PREFIX = "gen_ai."

# What the user did, as a reading notes it, in the order a person reads it.
SIGNALS = ("reasked", "corrected", "asked_human", "left_mid")


class TooManyExchanges(Exception):
    """A session of more exchanges than are counted (MOST_EXCHANGES)."""


def bucket(outcome: str | None) -> str:
    """The API bucket of a reading's outcome; anything unknown is unclear."""
    return OUTCOME_BUCKETS.get(str(outcome or ""), "unclear")


def broke_turn_of(fact) -> int | None:
    """The exchange a unit broke in, by its reading. An older reading can name
    one although it found no failure: nothing broke there."""
    return fact.broke_turn if fact.failure_present else None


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
        # How much of it the reading was given: whole, part or none.
        "read": "whole",
        # The characters shown of a message longer than the drawer is sent.
        "cut": None,
    }


def _tool(kind: str, name: str, rest: str) -> dict:
    """A call or a step from its line (``units._call``): ``rest`` is what
    follows its name, its input (a Step's: its kind in brackets) and, after
    the one arrow, what it returned."""
    head, arrow, returned = rest.partition(" -> ")
    head = head.strip()
    step = re.fullmatch(r"\(([^()]*)\)", head) if kind == "Step" else None
    tool = {
        "name": _tool_name(name),
        "status": "ok",
        "kind": kind.lower(),
        "step_kind": step.group(1) if step else "",
        "input": "" if step else head,
        "result": "",
        "error": "",
    }
    if arrow:
        _add_returned(tool, returned)
    return tool


def _add_returned(tool: dict, text: str) -> None:
    """Adds one part of what a call returned: a failure's message or its
    output."""
    failed = re.match(r"ERROR(?:\s+|$)", text)
    if failed:
        tool["status"] = "error"
    part = "error" if failed else "result"
    said = text[failed.end() :] if failed else text
    tool[part] = f"{tool[part]}\n{said}".strip()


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
            if _holds(message["text"], quote):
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
    """The unit text as messages ``{index, role: user|agent|tool|other, text,
    tool: {name, status} | None, broke, turn, omitted_before,
    steps_unlisted}``, ``other`` for a third person on a recorded call.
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
        spoken = agent or _OTHER.match(line)
        if spoken:
            messages.append(
                _message(
                    len(messages),
                    "agent" if agent else "other",
                    spoken.group(1),
                    max(exchange, 1),
                    omitted=omitted,
                    unlisted=unlisted,
                )
            )
            omitted, unlisted = 0, False
            continue
        call = _TOOL.match(line)
        if call:
            kind, name, rest = call.group(1), call.group(2), call.group(3) or ""
            tool = _tool(kind, name, rest)
            if _ERROR.search(rest):
                tool["status"] = "error"
            messages.append(
                _message(
                    len(messages),
                    "tool",
                    stripped[len(kind) + 1 :],
                    max(exchange, 1),
                    tool=tool,
                    omitted=omitted,
                    unlisted=unlisted,
                )
            )
            omitted, unlisted = 0, False
            continue
        returned = _RETURNED.match(line)
        if returned and messages:
            last = messages[-1]
            tool = last["tool"]
            if tool is not None:
                if "\n" not in last["text"] and tool["result"] and not tool["error"]:
                    # What a call returned is below it only where its input
                    # holds an arrow of its own, or it failed.
                    tool["input"] = f"{tool['input']} -> {tool['result']}"
                    tool["result"] = ""
                _add_returned(tool, returned.group(1))
            last["text"] = f"{last['text']}\n-> {returned.group(1)}".rstrip()
            continue
        if messages:
            messages[-1]["text"] = f"{messages[-1]['text']}\n{stripped}"
    for message in messages:
        if message["role"] != "tool" and _CUT.search(message["text"]):
            message["read"] = "part"
        if len(message["text"]) > TEXT_CHARS:
            message["cut"] = TEXT_CHARS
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


def _cut_at(text) -> int | None:
    """Where ``_shown`` cut a message, or None when it is shown whole."""
    return WHOLE_CHARS if len(str(text or "").strip()) > WHOLE_CHARS else None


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
                {
                    **_message(0, role, text, exchange, unlisted=True),
                    "read": "none",
                    "cut": _cut_at(written),
                }
                for role, text, written in zip(
                    ("user", "agent"), texts, said[exchange - 1], strict=True
                )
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
        cut_at = _cut_at(written)
        written = _shown(written)
        if len(written) > room:
            continue
        room -= len(written)
        notes = [n for n in _ATTACHED.findall(message["text"]) if n not in written]
        message["text"] = "\n".join([written, *notes])
        message["cut"] = cut_at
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
            **(
                {
                    "said": list(getattr(text, "said", None) or []),
                    "exchanges": list(getattr(text, "exchanges", None) or []),
                }
                if whole
                else {}
            ),
        }
    return out


def load_exchanges(project_id, unit: str, unit_id: str) -> dict:
    """What ``load_turns`` says of a unit beside its words, ``{trace_ids, time,
    exchanges}``, from ids alone: no text is read. The exchanges are numbered
    as ``units.load_sessions`` numbers them: a trace stands where its newest
    root began. ``{}`` for a session that has no live trace any more. A failed
    read raises, and so does a session of more than MOST_EXCHANGES roots
    (TooManyExchanges)."""
    if unit == "traces":
        return {
            "trace_ids": [unit_id],
            "time": None,
            "exchanges": [{"trace_id": unit_id}],
        }
    from tracer.services.analysis_retention import retained_spans
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.clickhouse.v2 import get_reader

    wall_ms = getattr(settings, "INTERACTIVE_READ_DEFAULT_WALL_MS", 30_000)
    with get_reader() as reader:
        roots = reader.root_ids_by_session_ids(
            [unit_id],
            project_id=str(project_id),
            limit=MOST_EXCHANGES + 1,
            deadline=ReadDeadline.start(wall_ms),
            every=True,
        )
    if len(roots) > MOST_EXCHANGES:
        raise TooManyExchanges
    # Oldest first: of a trace with several roots the last one stands.
    newest = {root.trace_id: root for root in retained_spans(project_id, roots)}
    if not newest:
        return {}
    ordered = sorted(newest.values(), key=lambda root: root.start_time)
    return {
        "trace_ids": [root.trace_id for root in ordered],
        "time": ordered[0].start_time,
        "exchanges": [
            {"trace_id": root.trace_id, "time": root.start_time} for root in ordered
        ],
    }


def named_turns(found: dict | None, said: list[dict]) -> set[int]:
    """The exchanges a reading (``diagnosis``) or a person (``said``:
    ``verdicts.of_reading``) names: where it broke and where its quotes were
    noted."""
    found = found or {}
    named = [found.get("broke_turn")]
    named += [quote["turn"] for quote in found.get("quotes") or []]
    named += [word.get("turn") for word in said]
    return {turn for turn in named if turn}


def exchanges(project_id, loaded) -> list[dict]:
    """Each exchange's number, when it began (ISO), how long it took (ms) and
    its trace with where that opens in Observe, oldest first."""
    out = []
    for number, item in enumerate(loaded or [], start=1):
        trace_id = str(item.get("trace_id") or "")
        latency = item.get("latency_ms")
        at = _aware(item.get("time"))
        out.append(
            {
                "turn": number,
                "started_at": at.isoformat() if at else None,
                "latency_ms": int(latency) if latency else None,
                "trace_id": trace_id,
                "trace_url": trace_url(project_id, trace_id) if trace_id else None,
            }
        )
    return out


def _answer(readings: dict, lens: str, part: str) -> str:
    reading = readings.get(lens)
    value = reading.get(part) if isinstance(reading, dict) else None
    return str(value or "").strip()


def _number(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def _whole(value) -> int | None:
    number = _number(value)
    return None if number is None else int(number)


def diagnosis(fact, eval_names: dict[str, str] | None = None) -> dict:
    """What a unit's reading found, as it is stored: what went wrong in a few
    words and in a sentence, what the user wanted, what the agent did, how the
    user took it, the words quoted from it with the exchange each was noted
    under, and the unit's numbers and evals. ``by_model`` is false for a unit
    read without a model: it holds the unit's numbers and says nothing of the
    conversation. Never whose it is."""
    by_model = fact.reading_mode == "model"
    readings = fact.lens_readings if isinstance(fact.lens_readings, dict) else {}
    readings = readings if by_model else {}
    signals = fact.signals if by_model and isinstance(fact.signals, dict) else {}
    metrics = fact.metrics if isinstance(fact.metrics, dict) else {}
    evals = fact.evals if isinstance(fact.evals, dict) else {}
    names = eval_names or {}
    mode = str(fact.failure_mode or "").strip()
    failed = bool(by_model and fact.failure_present)
    quotes = []
    for item in (fact.quotes or []) if by_model else []:
        quote = str(item.get("quote") or "") if isinstance(item, dict) else ""
        if quote.strip():
            quotes.append({"text": quote, "turn": _whole(item.get("turn"))})
    return {
        "by_model": by_model,
        "failure_present": failed,
        "title": _answer(readings, "short", "label") if failed else "",
        "sentence": _answer(readings, "short", "answer") if failed else "",
        "mode": mode if failed and mode.lower() != "none" else "",
        "wanted": _answer(readings, "want", "answer"),
        "wanted_label": _answer(readings, "want", "label"),
        "did": _answer(readings, "did", "answer"),
        "feeling": str(fact.feeling or "") if by_model else "",
        "feeling_words": _answer(readings, "feel", "answer"),
        "signals": [name for name in SIGNALS if signals.get(name)],
        "quotes": quotes,
        "broke_turn": broke_turn_of(fact) if by_model else None,
        "read_at": fact.read_at.isoformat() if fact.read_at else None,
        "metrics": {
            "turns": _whole(metrics.get("turns")),
            "duration_ms": _number(metrics.get("duration_ms")),
            "tokens": _whole(metrics.get("tokens")),
            "cost_usd": _number(metrics.get("cost_usd")),
            "error_count": _whole(metrics.get("error_count")),
        },
        "evals": [
            {
                "name": names[config_id],
                "passed": value.get("passed")
                if isinstance(value.get("passed"), bool)
                else None,
                "score": _number(value.get("score")),
                "label": str(value.get("label") or ""),
            }
            for config_id, value in sorted(evals.items())
            if isinstance(value, dict) and config_id in names
        ],
    }


def eval_names(project, facts) -> dict[str, str]:
    """The names of the project's evals that ``facts`` hold a result of, by
    config id; asks nothing when they hold none."""
    ids = {
        key
        for fact in facts
        for key in (fact.evals if isinstance(fact.evals, dict) else {})
        if _is_uuid(key)
    }
    if not ids:
        return {}
    from tracer.models.custom_eval_config import CustomEvalConfig

    configs = (
        CustomEvalConfig.objects.filter(project_id=project.id, deleted=False)
        .filter(id__in=ids)
        .select_related("eval_template")
    )
    names = {}
    for config in configs:
        template = getattr(config, "eval_template", None)
        name = (config.name or "").strip() or str(getattr(template, "name", "") or "")
        names[str(config.id)] = name.strip() or "Eval"
    return names


def _is_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def _parted(left: str, right: str) -> bool:
    """Whether a word ends between two neighbouring characters: always where
    a script sets no space between its words."""
    letters = (one for one in (left, right) if re.match(r"\w", one))
    return len([one for one in letters if not _UNSPACED.match(one)]) < 2


def _holds_words(text: str, quote: str) -> bool:
    """Whether ``quote`` stands in ``text`` as words of its own, as the reader
    looks for it: "No" is not in "Not a problem", and a quote of nothing but a
    value redaction replaced is in no text."""
    parts = [part for part in _REPLACED.split(quote) if re.search(r"\w", part)]
    if not parts:
        return False
    found = re.finditer(".{0,200}?".join(map(re.escape, parts)), text)
    return any(
        _parted(text[max(0, m.start() - 1) : m.start()], m.group()[0])
        and _parted(m.group()[-1], text[m.end() : m.end() + 1])
        for m in found
    )


def in_broken_reply(quotes: list[dict], turns: list[dict]) -> list[dict]:
    """The quotes with whether their words are in the reply that broke
    (``broke``), spaces and line breaks aside; the first that is comes first."""
    said = next((m["text"] for m in turns if m.get("broke")), "")
    said = " ".join(said.split())
    marked = [
        {**q, "broke": _holds_words(said, " ".join(q["text"].split()))} for q in quotes
    ]
    return sorted(marked, key=lambda q: not q["broke"])


def deleted_units(project_id, unit: str, unit_ids, *, live=()) -> set[str]:
    """Which of these units were deleted, rather than aged out or never kept:
    they are marked deleted in Postgres, or every span ClickHouse still holds
    of them is a tombstone (a trace sent by a collector has no Postgres row).
    A session is looked for under its merged ids too. One look at each store
    for a whole list; ClickHouse is not asked about the ones that are ``live``,
    whose text was just read there. Raises when either can't be read."""
    from tracer.services.analysis_retention import stored_session_ids
    from tracer.services.clickhouse.v2 import collector_tombstones

    ids = {str(unit_id) for unit_id in unit_ids if unit_id}
    gone = _marked(project_id, unit, ids)
    left = sorted(ids - gone - {str(unit_id) for unit_id in live})
    if not left or not collector_tombstones.clickhouse_reads_enabled():
        return gone
    if unit == "traces":
        stored = {unit_id: [unit_id] for unit_id in left}
        counts = collector_tombstones.span_counts(project_id, trace_ids=left)
    else:
        stored = stored_session_ids(left)
        every = {one for spellings in stored.values() for one in spellings}
        counts = collector_tombstones.span_counts(project_id, session_ids=sorted(every))
    return gone | {
        unit_id
        for unit_id, spellings in stored.items()
        if collector_tombstones.every_span_deleted(
            counts[one] for one in spellings if one in counts
        )
    }


def was_deleted(project_id, unit: str, unit_id: str) -> bool:
    """``deleted_units`` for one unit."""
    return bool(deleted_units(project_id, unit, [unit_id]))


def _marked(project_id, unit: str, ids: set[str]) -> set[str]:
    """Which of these units are marked deleted in Postgres."""
    from tracer.services.analysis_retention import deleted_source_ids

    if not ids:
        return set()
    traces, sessions = deleted_source_ids(
        project_id,
        trace_ids=sorted(ids) if unit == "traces" else [],
        session_ids=[] if unit == "traces" else sorted(ids),
    )
    gone = {str(value) for value in (traces if unit == "traces" else sessions)}
    return {one for one in ids if canonical_unit_id(unit, one).lower() in gone}


def marked_deleted(project_id, unit: str, unit_ids) -> set[str]:
    """Which of these units are marked deleted in Postgres, where
    ``deleted_units`` asks ClickHouse too. All of them when it can't be
    told."""
    ids = {str(unit_id) for unit_id in unit_ids}
    try:
        return _marked(project_id, unit, ids)
    except Exception:  # noqa: BLE001 - not known to be there, so not shown
        logger.warning("topic_units_deletion_unread", project_id=str(project_id))
        return ids


def _aware(value) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def trace_url(project_id, trace_id: str) -> str:
    """One trace in Observe."""
    return f"/dashboard/observe/{project_id}/trace/{trace_id}"


def session_url(project_id, session_id: str) -> str:
    """One session in Observe: its own address, which holds no list, no dates
    and no filters."""
    return f"/dashboard/observe/{project_id}/session/{in_path(session_id, safe='')}"


def links(project_id, unit: str, unit_id: str, trace_ids=None) -> dict:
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
        session = session_url(project_id, unit_id)
    trace = trace_url(project_id, trace_id) if trace_id else None
    return {"session_url": session, "trace_url": trace}
