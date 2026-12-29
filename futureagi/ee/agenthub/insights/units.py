"""Turn traces, sessions and users into readable text plus metrics.

A trace reads as one exchange, a session as its turns in order, and a user as
their recent sessions. Each exchange shows what the agent did as well as what
it said: its tool calls with their arguments and results, any step that
failed, and a note where the user or a step sent an image or audio, which this
text can't show. A recorded call, which an import sends as one trace, reads
message by message. A conversation is given whole when it fits the budget, as
nearly every chat does. One that doesn't has its longest messages cut to one
common length, each keeping its start and its end, and then whole turns left
out (the first and last turns, every turn where a step failed, then the second
and the latest ones are kept). What was left out is marked in words that say
this analysis did it, so that it is never read as the agent stopping short.
An insights-agent/v2 run reads each unit's whole span graph itself
(``evidence.py``) and takes the metrics and the text from here only to show,
for units whose roots carry no input or output too (``keep_empty``, with no
text).
"""

from __future__ import annotations

import json
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

import structlog

# Attribute keys known to hold a recording or image URL.
from ee.agenthub.insights.evidence import _MEDIA_ATTRIBUTES, _clean
from tracer.services.analysis_retention import retained_spans

# A span's text is read as Instant eval reads it: one parser for both. Its
# output is the agent's reply, read as the session view reads it.
from tracer.services.instant_eval_rows import agent_text as _agent_text
from tracer.services.instant_eval_rows import message_text as _message_text
from tracer.utils import pii_scrubber
from tracer.utils.pii_scrubber import STRADDLE_CHARS

logger = structlog.get_logger(__name__)

# What a reading is given of a session (or a trace, or a call): about 6,000
# tokens. Of 4,000 real chats 99.8% fit whole. In a longer one no message is
# cut to less than MESSAGE_CHARS; turns are left out instead.
SESSION_CHARS = 24000
MESSAGE_CHARS = 1000
USER_SESSIONS = 8
USER_TURNS_PER_SESSION = 4
USER_CHARS = 24000
USER_MESSAGE_CHARS = 300
EXCERPT_CHARS = 280
# A tool call's arguments and its result are each cut to STEP_CHARS, and a
# turn's step lines fit in STEP_BUDGET characters, the failed ones first (the
# TIGHT_ figures in a conversation over its budget, the USER_ figures in a
# user's sessions). STEP_READ_CHARS is how much of each is read to cut from.
STEP_CHARS = 800
STEP_BUDGET = 4000
TIGHT_STEP_CHARS = 300
TIGHT_STEP_BUDGET = 1600
USER_STEP_CHARS = 160
USER_STEP_BUDGET = 400
STEP_READ_CHARS = 1000

# What the text can't show, in the engine's own words. The reader is told
# what they mean; a quote holding one is the engine's, not the conversation's.
IMAGE_NOTE = "[image attached: not visible to this analysis]"
AUDIO_NOTE = "[audio attached: not heard by this analysis]"
UNREAD_NOTE = "[tool calls and other steps could not be read for this analysis]"
CALL_NOTE = (
    "[recorded call: only the transcript its provider sends is visible to this "
    "analysis]"
)
# Where a message or a step's field was cut, with how much of it is not shown.
CUT_NOTE = re.compile(r"\[\d+ characters left out by this analysis\]")
# The most a cut's note takes, with the spaces around it.
CUT_NOTE_CHARS = 50
NOTE = re.compile(
    r"\[(?:[^\[\]]*\bthis analysis|… \d+ [^\[\]]* omitted …|… \d+ more turns"
    r"|\d+ earlier sessions not shown|binary data)\]"
)
# An image or audio part of a chat input (OpenAI, Anthropic and Gemini
# shapes), quoted or JSON-escaped. ClickHouse counts them in each step's input
# with the same patterns (re2 reads them as Python does).
IMAGE_PART = (
    r'\\?"(?:type\\?"\s*:\s*\\?"(?:image_url|input_image|image)'
    r'|mime_?[tT]ype\\?"\s*:\s*\\?"image/)'
)
AUDIO_PART = (
    r'\\?"(?:type\\?"\s*:\s*\\?"(?:input_audio|audio)'
    r'|mime_?[tT]ype\\?"\s*:\s*\\?"audio/)'
)
_DATA_URI = re.compile(r"data:([\w.+-]+)/[\w.+-]+;base64,[A-Za-z0-9+/=]*")
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{200,}")
_TEXT_PARTS = ("text", "input_text", "output_text")


@dataclass
class UnitText:
    unit_id: str
    content: str = ""
    excerpt: str = ""
    label: str = ""
    user_id: str = ""
    session_id: str = ""
    time: datetime | None = None
    # Earliest copied source, independent of the user unit's displayed last activity.
    source_created_at: datetime | None = None
    metrics: dict = field(default_factory=dict)
    # The unit's last answer: its (last) trace's root output.
    output: str = ""
    # Each turn's messages as they were written, (the user's, the agent's),
    # oldest first: what a person reads, where ``content`` is what the model
    # reads. Only when asked for (``whole``).
    said: list[tuple[str, str]] = field(default_factory=list)
    # Each turn's trace, when it began and how long it took (``trace_id``,
    # ``time``, ``latency_ms``), oldest first. Only when asked for (``whole``).
    exchanges: list[dict] = field(default_factory=list)
    # A root's full input or output could not be read (lost or corrupt
    # trajectory items, the kill switch): the unit holds no text at all,
    # never a preview, and is skipped with that reason.
    content_unavailable: bool = False


@dataclass
class _Turn:
    text: str
    # A step of the turn failed: kept when a long conversation is clipped.
    failed: bool = False


def _values_near(text: str, at: int) -> list[tuple[int, int]]:
    """Where the values redaction would replace lie around offset ``at``.
    Redaction applies Presidio and then the fixed-shape patterns, so both are
    asked. Only the STRADDLE_CHARS on each side are scanned."""
    start = max(0, at - STRADDLE_CHARS)
    window = text[start : at + STRADDLE_CHARS]
    hits = pii_scrubber.find_pii_basic([window])[0]
    found = pii_scrubber.find_pii([window])
    if found is not None:
        hits += found[0]
    return [(start + hit.start, start + hit.end) for hit in hits]


def _cut_clear(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` characters, moved back before any
    value redaction would replace that the cut would split."""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    values, end = _values_near(text, limit), limit
    # The two can find overlapping values: move back until none holds the cut.
    while inside := [first for first, last in values if first < end < last]:
        end = min(inside)
    return text[:end] if end == limit else text[:end].rstrip()


def _end_clear(text: str, at: int) -> str:
    """``text`` from offset ``at`` on, moved forward past any value redaction
    would replace that starting there would split."""
    values, start = _values_near(text, at), at
    while inside := [last for first, last in values if first < start < last]:
        start = max(inside)
    return text[start:] if start == at else text[start:].lstrip()


def _cut_note(chars: int) -> str:
    return f"[{chars} characters left out by this analysis]"


# A cut moves this far at most to fall between two words.
_WORD_CHARS = 40


def _message(text: str, limit: int | None, clear: bool = False) -> str:
    """A message on one line: whole, or, when it is longer than ``limit``, its
    first two thirds of ``limit`` and its end, with a note between them of how
    much is not shown. The end stays because it says whether the message was
    finished and often holds the question. ``clear``: no cut splits a value
    redaction would replace, so no part of one is kept for it to miss."""
    text = " ".join(str(text or "").split())
    if limit is None or len(text) <= limit + CUT_NOTE_CHARS:
        return text
    head = limit * 2 // 3
    tail = len(text) - (limit - head)
    # Between two words where one ends close by, before any value is looked
    # for: moving a cut afterwards could split one.
    space = text.rfind(" ", head - _WORD_CHARS, head + 1)
    head = space if space > 0 else head
    space = text.find(" ", tail - 1, tail + _WORD_CHARS)
    tail = space + 1 if space > 0 else tail
    start = _cut_clear(text, head) if clear else text[:head]
    end = _end_clear(text, tail) if clear else text[tail:]
    left_out = len(text) - len(start) - len(end)
    return f"{start.rstrip()} {_cut_note(left_out)} {end}".rstrip()


def shortened(content: str, limit: int) -> str:
    """A unit's text for a step that takes less of it than the reading was
    given: whole, or, when it is longer than ``limit``, its first two thirds
    of ``limit`` and its end, with a cut's note between them. Unless both are
    of one line, the note is on a line of its own and the end starts with who
    said it, so no one's words read as someone else's."""
    if len(content) <= limit + CUT_NOTE_CHARS:
        return content
    head = limit * 2 // 3
    start, end = content[:head].rstrip(), content[head - limit :].lstrip()
    # The line the end starts in, and the words that open it.
    line = content.rfind("\n", 0, len(content) - len(end)) + 1
    who, gap = "", " "
    if line > len(start):
        gap = "\n"
        leads = (p.match(content, line) for p in (_SPEAKS, _RETURNED, _CALL))
        if lead := next((m for m in leads if m), None):
            end = content[max(len(content) - len(end), lead.end()) :].lstrip()
            who = f"{lead.group().rstrip()} "
    left_out = len(content) - len(start) - len(end)
    return f"{start}{gap}{_cut_note(left_out)}{gap}{who}{end}"


def _message_limit(lengths: list[int], room: int, least: int) -> int:
    """The longest a message may be for messages of these ``lengths`` to take
    at most ``room`` characters together, the shorter ones whole; never under
    ``least``."""
    low, high = least, max([least, *lengths])
    while low < high:
        limit = (low + high + 1) // 2
        if sum(min(n, limit + CUT_NOTE_CHARS) for n in lengths) <= room:
            low = limit
        else:
            high = limit - 1
    return low


def _clip(text: str, limit: int, clear: bool = False) -> str:
    """``text`` on one line, cut to fit ``limit`` characters with "…" when
    longer. ``clear`` moves the cut back before any value redaction would replace
    (``_cut_clear``), so no part of one is kept for redaction to miss."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    kept = _cut_clear(text, limit - 1) if clear else text[: limit - 1]
    return f"{kept}…"


def _parts_text(text: str) -> str | None:
    """A chat message's content parts as text, an image or audio part as its
    note; None when ``text`` is not a list of parts."""
    if not text.lstrip().startswith("["):
        return None
    try:
        parts = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parts, list) or not all(isinstance(p, dict) for p in parts):
        return None
    out = []
    for part in parts:
        kind = str(part.get("type") or "")
        if kind in _TEXT_PARTS and isinstance(part.get("text"), str):
            out.append(part["text"])
        elif re.search(IMAGE_PART, json.dumps(part)):
            out.append(IMAGE_NOTE)
        elif re.search(AUDIO_PART, json.dumps(part)):
            out.append(AUDIO_NOTE)
        else:
            return None
    return " ".join(out)


def _data_note(match) -> str:
    kind = match.group(1).lower()
    return {"image": IMAGE_NOTE, "audio": AUDIO_NOTE}.get(kind, "[binary data]")


def _scrub(text: str) -> str:
    """Inline media as its note; base64 never enters the text."""
    text = _DATA_URI.sub(_data_note, text)
    return _BASE64_RUN.sub("[binary data]", text)


def _readable(value, read=_message_text) -> str:
    """A root's input or output as text, read with Instant eval's parser
    (``read``: the agent-side reader for an output); content parts and inline
    media become notes."""
    # Nothing recorded reads as nothing, never as "null".
    text = "" if value is None else read(value)
    return _scrub(_parts_text(text) or text)


def _plain(text: str) -> str:
    """Text without the engine's notes, for an excerpt or a label."""
    return NOTE.sub(" ", text)


def _name(text: str) -> str:
    """A step's name as its line shows it: bare, or as a JSON string when it
    holds a space (or starts with a quote mark), so the line says where the
    name ends (``own_words``)."""
    if text and " " not in text and not text.startswith('"'):
        return text
    return json.dumps(text, ensure_ascii=False)


# A line of a unit's text: who speaks, or a Tool or Step and its name, then
# the unit's own words. A call's one " -> " leads to what it returned, which
# for a failed call reads "ERROR <message>"; a failure's output, or all a call
# returned when its arguments hold " -> ", goes on lines of their own below
# it, each after "-> " (``_call``). Session text holds no line break, so each
# of its fields runs to the end of its line or to that one arrow.
_ARROW = " -> "
_STRING = r'"(?:[^"\\]|\\.)*"'
_SPEAKS = re.compile(r"[ \t]*(?:\[Turn \d+\] )?(?:User|Assistant): ")
_CALL = re.compile(rf"[ \t]*(Tool|Step) (?:{_STRING}|\S+)")
_RETURNED = re.compile(r"[ \t]*->(?: |$)", re.MULTILINE)
_FAILED = re.compile(r"ERROR(?: |$)")


def _call(head: str, args: str, output: str, error: str | None = None) -> str:
    """A call as text: ``head[ args][ -> output]``, or, when it failed (with
    ``error`` its message), ``head[ args] -> ERROR[ error]``. A failure's
    output, or all a call returned when ``args`` hold " -> ", goes below it,
    each part on a line of its own after "-> ", so no part's own ": " or
    " -> " can read as where the next one starts (``own_words``)."""
    line = f"{head} {args}" if args else head
    returned = [output] if output else []
    if error is not None:
        returned.insert(0, f"ERROR {error}" if error else "ERROR")
    if _ARROW in args:
        # Below the call even when it returned nothing (a bare "->"), so the
        # arguments end where their line does.
        returned = returned or [""]
    elif len(returned) < 2:
        return f"{line}{_ARROW}{returned[0]}" if returned else line
    return "\n".join([line, *(f"  -> {part}".rstrip() for part in returned)])


def _line_words(line: str, below: bool = False) -> list[tuple[int, int]]:
    """Where a line holds the unit's own words: a message, a call's
    arguments, what it returned or a failure's message. Everything else is
    the engine's: who speaks, a step's name and kind, the arrow, "ERROR", a
    note, the "…" a clipped field ends with, a session's heading and a line
    cut short. ``below``: what the call returned is on the lines below it."""
    speaks = _SPEAKS.match(line)
    result = None if speaks else _RETURNED.match(line)
    call = None if speaks or result else _CALL.match(line)
    # Where what a call returned starts on the line, if it does.
    returned = None
    if speaks:
        marks = [(0, speaks.end())]
    elif result:
        marks = [(0, result.end())]
        returned = result.end()
    elif call:
        arrow = -1 if below else line.find(_ARROW, call.end())
        # A Tool's arguments are the unit's; a Step's kind runs to its arrow.
        if call.group(1) == "Tool":
            marks = [(0, call.end())]
        else:
            marks = [(0, arrow if arrow >= 0 else len(line))]
        if arrow >= 0:
            returned = arrow + len(_ARROW)
            marks.append((arrow, returned))
    else:
        return []
    failed = None if returned is None else _FAILED.match(line, returned)
    if failed:
        marks.append(failed.span())
    marks += [m.span() for m in NOTE.finditer(line)]
    words, at = [], 0
    for start, end in [*sorted(marks), (len(line), len(line))]:
        if start > at:
            piece = line[at:start]
            first = at + len(piece) - len(piece.lstrip())
            rest = piece.rstrip()
            rest = rest[:-1].rstrip() if rest.endswith("…") else rest
            if at + len(rest) > first:
                words.append((first, at + len(rest)))
        at = max(at, end)
    return words


def own_words(content: str, start: int, end: int) -> tuple[int, int] | None:
    """The part of ``content[start:end]`` (a quote found there) that is the
    unit's own words, never the engine's around them. Across a call's parts
    the last one with words in it is kept: what the call returned, or a
    failure's message. None across lines of two messages or calls, which
    joins two parts of the conversation, or with none of the unit's words in
    it."""
    first = content.rfind("\n", 0, start) + 1
    # What a call returned, below it, is read with the call's line.
    while first and _RETURNED.match(content, first):
        first = content.rfind("\n", 0, first - 1) + 1
    kept = None
    while True:
        last = content.find("\n", first)
        last = len(content) if last < 0 else last
        below = bool(_RETURNED.match(content, last + 1))
        for a, b in _line_words(content[first:last], below):
            a, b = max(first + a, start), min(first + b, end)
            if a < b and re.search(r"\w", content[a:b]):
                kept = (a, b)
        if end <= last:
            return kept
        if not below:
            return None
        first = last + 1


def _io(span) -> tuple[str, str]:
    """A root's input as the user's words and its output as the agent's
    reply, never the user's question an output object also holds. Of a
    recorded call, the caller's first words (else the first ones said)."""
    if (call := _recorded_call(span)) is not None:
        said = [(speaker, words) for speaker, words, _ in call if words]
        first = next((words for speaker, words in said if speaker == "User"), "")
        return first or next((words for _, words in said), ""), ""
    attrs = span.attrs_string or {}
    text_in = _readable(attrs.get("input.value") or span.input)
    text_out = _readable(attrs.get("output.value") or span.output, _agent_text)
    return text_in, text_out


# A recorded call as an import sends it (ElevenLabs, Bland): all of it as the
# trace's input, in JSON, and no output.
_CALL_INPUT = re.compile(r'\s*\{\s*"transcript"\s*:\s*\[')
_CALL_SPEAKERS = {"user": "User", "agent": "Assistant", "assistant": "Assistant"}


def _recorded_call(span) -> list[tuple[str, str, dict]] | None:
    """A recorded call's messages, oldest first: who spoke, as their line
    names them, what they said (nothing in one that only records a tool call)
    and the message as sent. None for any other trace, one that was given a
    transcript to work on included: that one has an output. So is one whose
    messages keep their words under another name than an import's: it is read
    as it was sent, with nothing left out."""
    attrs = span.attrs_string or {}
    sent = attrs.get("input.value") or span.input
    if isinstance(sent, str):
        if not _CALL_INPUT.match(sent):
            return None
        try:
            sent = json.loads(sent)
        except (ValueError, RecursionError):
            return None
    if not isinstance(sent, dict) or list(sent) != ["transcript"]:
        return None
    if re.search(r"\w", str(attrs.get("output.value") or span.output or "")):
        return None
    sent = sent["transcript"]
    if not isinstance(sent, list) or not sent:
        return None
    if not all(isinstance(m, dict) and "role" in m for m in sent):
        return None
    # A message with its words nowhere an import puts them would lose them; one
    # that only records what a tool did may have none.
    if not all(
        "message" in m or m.get("tool_calls") or m.get("tool_results") for m in sent
    ):
        return None
    messages = []
    for message in sent:
        words = " ".join(_scrub(_decoded(message.get("message"))).split())
        speaker = _CALL_SPEAKERS.get(str(message["role"]).lower(), OTHER_SPEAKER)
        messages.append((speaker, words, message))
    return messages


def _decoded(value) -> str:
    """A value of a call's JSON as text that can be sent and stored: half of
    a surrogate pair is replaced, a null character left out."""
    return _clean(str(value or "")).replace("\x00", "")


def _call_steps(call: list[tuple[str, str, dict]]) -> list[list[dict]]:
    """The tool calls each message of a recorded call holds, as steps, each
    with what it returned, which may come with a later message."""

    def held(message: dict, key: str) -> list[dict]:
        items = message.get(key)
        items = items if isinstance(items, list) else []
        return [item for item in items if isinstance(item, dict)]

    returned = {
        str(result.get("request_id")): result
        for _, _, message in call
        for result in held(message, "tool_results")
    }
    steps: list[list[dict]] = []
    for _, _, message in call:
        steps.append([])
        for made in held(message, "tool_calls"):
            result = returned.get(str(made.get("request_id"))) or {}
            steps[-1].append(
                {
                    "observation_type": "tool",
                    "name": _decoded(made.get("tool_name")),
                    "input": _decoded(made.get("params_as_json")),
                    "output": _decoded(result.get("result_value")),
                    "status": "ERROR" if result.get("is_error") else "",
                    "status_message": _decoded(result.get("raw_error_message")),
                }
            )
    return steps


def _message_lengths(spans) -> list[int]:
    """How long each message of these exchanges is on one line."""
    lengths = []
    for span in spans:
        call = _recorded_call(span)
        texts = _io(span) if call is None else [words for _, words, _ in call]
        lengths += [len(" ".join(text.split())) for text in texts]
    return lengths


def _call_note(spans) -> str:
    """What a unit's text opens with when it holds a recorded call."""
    called = any(_recorded_call(span) is not None for span in spans)
    return f"{CALL_NOTE}\n\n" if called else ""


UNITS_CONSUMER = "insights_units"


def _content_unavailable(spans) -> bool:
    """Whether any root's text would be built from a preview: a side whose
    full content could not be read and that no exact attribute replaces
    (``_io`` prefers ``input.value`` / ``output.value``)."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryContentUnavailable,
        require_full_content,
    )

    for span in spans:
        attrs = span.attrs_string or {}
        used = [
            side
            for side, key in (("input", "input.value"), ("output", "output.value"))
            if not attrs.get(key)
        ]
        try:
            require_full_content(span, consumer=UNITS_CONSUMER, sides=used)
        except TrajectoryContentUnavailable:
            logger.warning(
                "insight_unit_content_unavailable",
                trace_id=str(getattr(span, "trace_id", "") or ""),
            )
            return True
    return False


def _is_error(span) -> bool:
    return str(span.status or "").upper() == "ERROR"


def _user_labels(end_user_ids) -> dict[str, str]:
    ids = {str(e) for e in end_user_ids if e}
    if not ids:
        return {}
    try:
        from tracer.services.clickhouse.v2.end_user_dict_reader import (
            resolve_user_ids,
        )

        return {k: v for k, v in resolve_user_ids(ids).items() if v}
    except Exception:
        return {}


def _activity(
    reader, project_id: str, roots, read: bool = True
) -> dict[str, list[dict]] | None:
    """Each trace's tool calls, failed steps and steps sent media, oldest
    first (none unless ``read``); None when they couldn't be read (the text
    then says so)."""
    if not read:
        return {}
    trace_ids = sorted({str(s.trace_id) for s in roots})
    try:
        rows = reader.activity_by_trace_ids(
            trace_ids,
            project_id=str(project_id),
            media_patterns=(IMAGE_PART, AUDIO_PART),
            field_chars=STEP_READ_CHARS,
        )
    except Exception:
        logger.warning(
            "insight_unit_activity_unreadable", traces=len(trace_ids), exc_info=True
        )
        return None
    by_trace: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_trace[str(row["trace_id"])].append(row)
    return by_trace


def _step_failed(step: dict) -> bool:
    return str(step.get("status") or "").upper() == "ERROR"


def _is_shown(step: dict) -> bool:
    """A step the text shows as a line: a tool call or a failed step (one
    read only for the media in its input is not)."""
    return step.get("observation_type") == "tool" or _step_failed(step)


def _field(step: dict, key: str, chars: int, clear: bool = False) -> str:
    """A step's input or output as it was sent: a tool's arguments and
    result are data, not a chat message. Only its start is read, so one longer
    than ``chars`` ends in a note of how much is not shown. ``clear``: every
    cut, the read's own end too, is clear of a value redaction would
    replace."""
    raw = str(step.get(key) or "")
    total = max(step.get(f"{key}_chars") or 0, len(raw))
    if clear and total > len(raw):
        # A value is seen whole only with STRADDLE_CHARS read past it.
        raw = _cut_clear(raw, len(raw) - STRADDLE_CHARS)
    unread = total - len(raw)
    text = " ".join(_scrub(raw).split())
    kept = text
    if len(text) > chars + CUT_NOTE_CHARS:
        kept = (_cut_clear(text, chars) if clear else text[:chars]).rstrip()
    left_out = len(text) - len(kept) + unread
    return f"{kept} {_cut_note(left_out)}".strip() if left_out else text


def _step_line(step: dict, chars: int, clear: bool = False) -> str:
    """``Tool name {args} -> result``, or ``Step name (kind) -> ERROR ...``,
    with what it returned below it when ``_call`` says so."""
    kind = str(step.get("observation_type") or "") or "span"
    name = _name(_clip(step.get("name") or kind, 80, clear))
    if kind == "tool":
        head, args = f"Tool {name}", _field(step, "input", chars, clear)
    else:
        head, args = f"Step {name} ({kind})", ""
    error = None
    if _step_failed(step):
        error = _clip(step.get("status_message") or "", 200, clear)
    return _call(head, args, _field(step, "output", chars, clear), error)


def _step_lines(
    steps: list[dict], *, chars: int, budget: int, total: int, clear: bool = False
) -> list:
    """The steps a turn shows, in order: the failed ones, then the first and
    the last, while their lines fit ``budget`` characters; ``total`` is how
    many the trace holds."""
    ends = zip(range(len(steps)), reversed(range(len(steps))), strict=True)
    failed = [i for i, s in enumerate(steps) if _step_failed(s)]
    shown: dict[int, str] = {}
    used = 0
    for index in dict.fromkeys(failed + [i for pair in ends for i in pair]):
        line = _step_line(steps[index], chars, clear)
        if used + len(line) <= budget:
            shown[index] = line
            used += len(line)
    lines, skipped = [], 0
    for index in range(len(steps)):
        if index not in shown:
            skipped += 1
            continue
        if skipped:
            lines.append(f"[… {skipped} steps omitted …]")
            skipped = 0
        lines.append(shown[index])
    skipped += max(0, total - len(steps))
    if skipped:
        lines.append(f"[… {skipped} steps omitted …]")
    return lines


def _exchange(
    root,
    steps: list[dict] | None,
    seen: dict[str, int],
    *,
    text_chars: int | None,
    step_chars: int,
    step_budget: int,
    indent: str = "",
    head: str = "",
    clear: bool = False,
) -> _Turn:
    """One trace as ``User:``, its steps, then ``Assistant:``, each message
    cut to ``text_chars`` (None: whole). ``seen`` holds the most images and
    audio parts any earlier turn's input carried: a chat input repeats the
    history, so only a turn bringing more gets the note. ``clear``: every cut
    is clear of a value redaction would replace."""
    text_in, text_out = _io(root)
    user = _message(text_in, text_chars, clear)
    answer = _message(text_out, text_chars, clear)
    steps = steps or []
    raw_in = str((root.attrs_string or {}).get("input.value") or root.input or "")
    attrs = root.attrs_string or {}
    media = {
        "images": max(
            [len(re.findall(IMAGE_PART, raw_in)), *(s["images"] or 0 for s in steps)]
        ),
        "audio": max(
            [len(re.findall(AUDIO_PART, raw_in)), *(s["audio"] or 0 for s in steps)]
        ),
    }
    if any(attrs.get(k) for k, kind in _MEDIA_ATTRIBUTES.items() if kind == "image"):
        media["images"] = max(media["images"], 1)
    if any(attrs.get(k) for k, kind in _MEDIA_ATTRIBUTES.items() if kind == "audio"):
        media["audio"] = max(media["audio"], 1)
    for key, note in (("images", IMAGE_NOTE), ("audio", AUDIO_NOTE)):
        if media[key] > seen.get(key, 0) and note not in user:
            user = f"{user} {note}".strip()
        seen[key] = max(seen.get(key, 0), media[key])
    did, failed = _did(root, steps, step_chars, step_budget, indent, clear)
    lines = [f"{indent}{head}User: {user}", *did, f"{indent}Assistant: {answer}"]
    return _Turn("\n".join(lines), failed)


def _did(
    root, steps: list[dict], chars: int, budget: int, indent: str, clear: bool
) -> tuple[list[str], bool]:
    """A trace's tool calls and failed steps as lines, the trace's own failure
    last, and whether anything failed."""
    shown = [s for s in steps if _is_shown(s)]
    total = max((s.get("in_trace") or 0 for s in shown), default=0)
    lines = _step_lines(
        shown,
        chars=chars,
        budget=budget,
        total=max(total, len(shown)),
        clear=clear,
    )
    failed = _is_error(root) or any(_step_failed(s) for s in shown)
    if _is_error(root):
        name = _name(_clip(root.name or "turn", 80, clear))
        message = _clip(root.status_message or "", 200, clear)
        lines.append(_call(f"Step {name} (turn)", "", "", message))
    return [indent + line.replace("\n", f"\n{indent}") for line in lines], failed


def _turns_of(
    root,
    steps: list[dict] | None,
    seen: dict[str, int],
    *,
    text_chars: int | None,
    step_chars: int,
    step_budget: int,
    indent: str = "",
    head: str = "",
    clear: bool = False,
) -> list[_Turn]:
    """One trace's turns: the one ``_exchange`` makes, or, for a recorded call,
    one for each message, with the tool calls made there, then what the trace
    itself shows. A call in a session starts with a line of the caller's,
    empty when the agent spoke first, which carries the turn's number."""
    call = _recorded_call(root)
    if call is None:
        exchange = _exchange(
            root,
            steps,
            seen,
            text_chars=text_chars,
            step_chars=step_chars,
            step_budget=step_budget,
            indent=indent,
            head=head,
            clear=clear,
        )
        return [exchange]
    turns = []
    for (speaker, words, _), made in zip(call, _call_steps(call), strict=True):
        lines = [f"{speaker}: {_message(words, text_chars, clear)}"] if words else []
        lines += _step_lines(
            made, chars=step_chars, budget=step_budget, total=len(made), clear=clear
        )
        text = "\n".join(lines).replace("\n", f"\n{indent}")
        if text:
            turns.append(_Turn(indent + text, any(map(_step_failed, made))))
    did, failed = _did(root, steps or [], step_chars, step_budget, indent, clear)
    if did:
        turns.append(_Turn("\n".join(did), failed))
    opens = f"{indent}User: "
    if not turns or (head and not turns[0].text.startswith(opens)):
        turns.insert(0, _Turn(opens))
    turns[0].text = f"{indent}{head}{turns[0].text[len(indent) :]}"
    return turns


def _joined(turns: list[_Turn]) -> str:
    return "\n\n".join(turn.text for turn in turns)


def _conversation(
    spans: list, activity, *, numbered: bool = True, clear: bool = False
) -> str:
    """A conversation's turns, oldest first: whole with roomy steps when that
    fits SESSION_CHARS, else with tight steps and its longest messages cut to
    one common length (never under MESSAGE_CHARS), and past that with turns
    left out (``_turns_text``). Looking for values around each cut (``clear``)
    is the slow part, so lengths are taken from plain cuts, and only a text
    that may be sent is built clear of them."""

    def turns(text_chars, step_chars, step_budget, clear=False) -> list[_Turn]:
        seen: dict[str, int] = {}
        return [
            turn
            for number, span in enumerate(spans, start=1)
            for turn in _turns_of(
                span,
                (activity or {}).get(str(span.trace_id)),
                seen,
                text_chars=text_chars,
                step_chars=step_chars,
                step_budget=step_budget,
                head=f"[Turn {number}] " if numbered else "",
                clear=clear,
            )
        ]

    opens = _call_note(spans)
    roomy = (STEP_CHARS, STEP_BUDGET)
    whole = _joined(turns(None, *roomy))
    if clear and len(whole) <= SESSION_CHARS:
        # A line made shorter can leave room for one more, so it is measured
        # again.
        whole = _joined(turns(None, *roomy, clear=True))
    if len(whole) <= SESSION_CHARS:
        return opens + whole
    lengths = _message_lengths(spans)
    tight = (TIGHT_STEP_CHARS, TIGHT_STEP_BUDGET)
    around = len(_joined(turns(None, *tight))) - sum(lengths)
    limit = _message_limit(lengths, SESSION_CHARS - around, MESSAGE_CHARS)
    return opens + _turns_text(turns(limit, *tight, clear=clear), SESSION_CHARS)


def _turns_text(turns: list[_Turn], budget: int) -> str:
    """Turns in order; over budget, the first, then while they fit the last,
    every turn where a step failed (earliest first), the second and the
    latest, with the turns left out marked."""
    text = _joined(turns)
    if len(text) <= budget:
        return text
    keep: set[int] = {0}
    used = len(turns[0].text) + 62

    def take(index: int) -> bool:
        nonlocal used
        cost = len(turns[index].text) + 2
        if index in keep:
            return True
        if used + cost > budget:
            return False
        keep.add(index)
        used += cost
        return True

    take(len(turns) - 1)
    for index, turn in enumerate(turns):
        if turn.failed:
            take(index)
    take(1)
    for index in reversed(range(len(turns))):
        if not take(index):
            break
    out, skipped = [], 0
    for index, turn in enumerate(turns):
        if index not in keep:
            skipped += 1
            continue
        if skipped:
            out.append(f"[… {skipped} turns omitted …]")
            skipped = 0
        out.append(turn.text)
    if skipped:
        out.append(f"[… {skipped} turns omitted …]")
    return "\n\n".join(out)


def _first_arrival(spans, arrivals, activity=None) -> datetime | None:
    stamps = [getattr(span, "created_at", None) for span in spans]
    stamps += [arrivals.get(str(span.trace_id)) for span in spans]
    stamps += [
        row.get("created_at")
        for span in spans
        for row in (activity or {}).get(str(span.trace_id), [])
    ]
    if not stamps or not all(isinstance(value, datetime) for value in stamps):
        return None
    from tracer.services.analysis_retention import source_time

    return min(source_time(value) for value in stamps)


def _usage(read, ids, wanted: bool) -> dict:
    """``{id: SpanUsage}`` by ``read``: what each session or trace used over all
    of its spans, as Observe's lists count it. Empty unless ``wanted``, or when
    it can't be read: a cost not known is left out of the averages, never
    counted as free."""
    ids = [str(i) for i in ids if i]
    if not wanted or not ids:
        return {}
    try:
        return dict(read(ids))
    except Exception:
        logger.warning("insight_unit_usage_unreadable", units=len(ids), exc_info=True)
        return {}


def _trace_usage(reader, project_id, roots, wanted: bool) -> dict:
    """``_usage`` of the traces of ``roots``."""
    return _usage(
        lambda ids: reader.usage_by_trace_ids(ids, project_id=str(project_id)),
        dict.fromkeys(str(span.trace_id) for span in roots),
        wanted,
    )


def _span_metrics(spans, used) -> dict:
    """A unit's numbers from its roots, and from ``used`` (its session's usage,
    or each of its traces') what it cost and how many of its traces hold a
    failed span: a model call reports what it used, and a tool that it failed,
    on its own span as often as on the root."""
    latencies = [s.latency_ms for s in spans if s.latency_ms]
    known = bool(used) and all(part is not None for part in used)
    costs = [part.cost for part in used] if known else [None]
    return {
        "traces": len(spans),
        "errors": sum(part.failed_traces for part in used)
        if known
        else sum(1 for s in spans if _is_error(s)),
        "latency_ms": statistics.median(latencies) if latencies else None,
        "cost": None if None in costs else round(sum(costs), 6),
        "tokens": sum(part.tokens for part in used) if known else None,
    }


def _exchange_facts(spans) -> list[dict]:
    """What a person reading the conversation is told of each turn beside its
    words, from its root alone (``UnitText.exchanges``)."""
    return [
        {
            "trace_id": str(span.trace_id),
            "time": span.start_time,
            "latency_ms": span.latency_ms or None,
        }
        for span in spans
    ]


def _unread(activity) -> str:
    return f"{UNREAD_NOTE}\n\n" if activity is None else ""


def load_traces(
    project_id: str,
    trace_ids: list[str],
    *,
    keep_empty: bool = False,
    read_steps: bool = True,
    read_usage: bool = False,
    version_cutoff: int | None = None,
    clear_cuts: bool = False,
    whole: bool = False,
) -> dict[str, UnitText]:
    """Each trace's text and metrics; its cost and tokens are None unless
    ``read_usage``. ``clear_cuts`` and ``whole`` as ``load_sessions`` reads
    them."""
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        roots = reader.roots_by_trace_ids(
            [str(t) for t in trace_ids], project_id=str(project_id)
        )
        roots = retained_spans(project_id, roots)
        arrivals = reader.source_arrivals_by_trace_ids(
            [str(span.trace_id) for span in roots],
            project_id=str(project_id),
            version_cutoff=version_cutoff,
        )
        activity = _activity(reader, project_id, roots, read_steps)
        usage = _trace_usage(reader, project_id, roots, read_usage)
    latest = {str(s.trace_id): s for s in roots}
    labels = _user_labels(s.end_user_id for s in latest.values())
    units = {}
    for trace_id, span in latest.items():
        if _content_unavailable([span]):
            units[trace_id] = UnitText(unit_id=trace_id, content_unavailable=True)
            continue
        text_in, text_out = _io(span)
        readable = text_in.strip() or text_out.strip()
        if not (keep_empty or readable):
            continue
        user = labels.get(str(span.end_user_id or ""), "")
        units[trace_id] = UnitText(
            unit_id=trace_id,
            content=(
                _unread(activity)
                + _conversation([span], activity, numbered=False, clear=clear_cuts)
                if readable
                else ""
            ),
            excerpt=_clip(_plain(text_in), EXCERPT_CHARS),
            label=span.trace_name or span.name or "",
            user_id=user,
            session_id=str(span.trace_session_id or ""),
            time=span.start_time,
            source_created_at=_first_arrival([span], arrivals, activity),
            metrics={
                **_span_metrics([span], [usage.get(trace_id)]),
                "turns": 1,
                "source_created_at": _first_arrival(
                    [span], arrivals, activity
                ).isoformat()
                if _first_arrival([span], arrivals, activity)
                else None,
                "source_trace_ids": [str(span.trace_id)],
                "source_session_ids": [str(span.trace_session_id)]
                if span.trace_session_id
                else [],
            },
            output=text_out,
            said=[(text_in, text_out)] if whole else [],
            exchanges=_exchange_facts([span]) if whole else [],
        )
    return units


def load_sessions(
    project_id: str,
    session_ids: list[str],
    *,
    keep_empty: bool = False,
    read_steps: bool = True,
    read_usage: bool = False,
    version_cutoff: int | None = None,
    clear_cuts: bool = False,
    whole: bool = False,
) -> dict[str, UnitText]:
    """Each session's text and metrics; its cost and tokens are None unless
    ``read_usage``. ``clear_cuts`` is for text that will be redacted: every cut
    in it is clear of a value redaction would replace (``_cut_clear``), so no
    part of one is kept. ``whole``: with each turn's messages as they were
    written (``UnitText.said``)."""
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        roots = reader.roots_by_session_ids(
            [str(s) for s in session_ids], project_id=str(project_id)
        )
        roots = retained_spans(project_id, roots)
        arrivals = reader.source_arrivals_by_trace_ids(
            [str(span.trace_id) for span in roots],
            project_id=str(project_id),
            version_cutoff=version_cutoff,
        )
        activity = _activity(reader, project_id, roots, read_steps)
        usage = _usage(
            lambda ids: reader.usage_by_session_ids(ids, project_id=str(project_id)),
            {str(span.trace_session_id) for span in roots},
            read_usage,
        )
    by_session: dict[str, dict[str, object]] = defaultdict(dict)
    for span in roots:
        # Ordered oldest first; a later version of the same root wins.
        by_session[str(span.trace_session_id)][str(span.trace_id)] = span
    labels = _user_labels(
        s.end_user_id for spans in by_session.values() for s in spans.values()
    )
    units = {}
    for session_id, traces in by_session.items():
        spans = sorted(traces.values(), key=lambda s: s.start_time)
        if _content_unavailable(spans):
            units[session_id] = UnitText(unit_id=session_id, content_unavailable=True)
            continue
        texts = [_io(s) for s in spans]
        readable = any(u.strip() or a.strip() for u, a in texts)
        if not (keep_empty or readable):
            continue
        first, last = spans[0], spans[-1]
        user = next(
            (labels.get(str(s.end_user_id)) for s in spans if s.end_user_id), ""
        )
        end = last.end_time or last.start_time
        units[session_id] = UnitText(
            unit_id=session_id,
            content=(
                _unread(activity) + _conversation(spans, activity, clear=clear_cuts)
                if readable
                else ""
            ),
            excerpt=_clip(_plain(texts[0][0]), EXCERPT_CHARS),
            label=_clip(_plain(texts[0][0]), 80),
            user_id=user or "",
            session_id=session_id,
            time=first.start_time,
            source_created_at=_first_arrival(spans, arrivals, activity),
            metrics={
                **_span_metrics(spans, [usage.get(session_id)]),
                "source_created_at": _first_arrival(
                    spans, arrivals, activity
                ).isoformat()
                if _first_arrival(spans, arrivals, activity)
                else None,
                "source_trace_ids": [str(span.trace_id) for span in spans],
                "source_session_ids": [session_id],
                "turns": len(spans),
                "duration_s": max(0.0, (end - first.start_time).total_seconds()),
            },
            output=texts[-1][1],
            said=texts if whole else [],
            exchanges=_exchange_facts(spans) if whole else [],
        )
    return units


def _sessions_of(traces: dict) -> list[list]:
    """A user's roots grouped by session, sessions and turns oldest first."""
    sessions: dict[str, list] = defaultdict(list)
    for span in sorted(traces.values(), key=lambda s: s.start_time):
        sessions[str(span.trace_session_id or span.trace_id)].append(span)
    return sorted(sessions.values(), key=lambda group: group[0].start_time)


def _user_sessions(
    groups: list[list], first: int, activity, text_chars: int | None
) -> list[str]:
    """Each of a user's sessions as a heading and its first turns, numbered
    from ``first``, their messages cut to ``text_chars`` (None: whole). A
    recorded call then takes its share of USER_CHARS at most, messages left
    out."""
    blocks = []
    share = USER_CHARS
    if text_chars is not None:
        # What is left beside each session's heading.
        share -= 100 * len(groups)
        share //= sum(len(group[:USER_TURNS_PER_SESSION]) for group in groups)
    for index, group in enumerate(groups, start=first):
        seen: dict[str, int] = {}
        shown = []
        for span in group[:USER_TURNS_PER_SESSION]:
            turns = _turns_of(
                span,
                (activity or {}).get(str(span.trace_id)),
                seen,
                text_chars=text_chars,
                step_chars=USER_STEP_CHARS,
                step_budget=USER_STEP_BUDGET,
                indent="  ",
            )
            called = len(turns) > 1
            shown.append(_turns_text(turns, share) if called else turns[0].text)
        more = len(group) - len(shown)
        errors = sum(1 for s in group if _is_error(s))
        header = (
            f"Session {index} ({group[0].start_time:%a %d %b}, {len(group)} turns"
            f"{f', {errors} errored' if errors else ''})"
        )
        blocks.append(
            header
            + "\n"
            + "\n".join(shown)
            + (f"\n  [… {more} more turns]" if more > 0 else "")
        )
    return blocks


def load_users(
    project_id: str,
    end_user_ids: list[str],
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    read_steps: bool = True,
    read_usage: bool = False,
    version_cutoff: int | None = None,
) -> dict[str, UnitText]:
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        roots = reader.roots_by_end_user_ids(
            [str(u) for u in end_user_ids],
            project_id=str(project_id),
            since=since,
            until=until,
        )
        roots = retained_spans(project_id, roots)
        arrivals = reader.source_arrivals_by_trace_ids(
            [str(span.trace_id) for span in roots],
            project_id=str(project_id),
            version_cutoff=version_cutoff,
        )
        by_user: dict[str, dict[str, object]] = defaultdict(dict)
        for span in roots:
            by_user[str(span.end_user_id)][str(span.trace_id)] = span
        grouped = {user: _sessions_of(traces) for user, traces in by_user.items()}
        # Steps are read only for the turns a user's text shows.
        activity = _activity(
            reader,
            project_id,
            [
                span
                for ordered in grouped.values()
                for group in ordered[-USER_SESSIONS:]
                for span in group[:USER_TURNS_PER_SESSION]
            ],
            read_steps,
        )
        usage = _trace_usage(reader, project_id, roots, read_usage)
    labels = _user_labels(by_user.keys())
    units = {}
    for end_user_id, ordered in grouped.items():
        spans = sorted(by_user[end_user_id].values(), key=lambda s: s.start_time)
        recent = ordered[-USER_SESSIONS:]
        # The roots whose text the unit holds: the shown turns, the first
        # input and the last output.
        read = [span for group in recent for span in group[:USER_TURNS_PER_SESSION]]
        if _content_unavailable([ordered[0][0], *read, spans[-1]]):
            units[end_user_id] = UnitText(unit_id=end_user_id, content_unavailable=True)
            continue
        before = len(ordered) - len(recent)
        blocks = _user_sessions(recent, before + 1, activity, None)
        if (size := len("\n\n".join(blocks))) > USER_CHARS:
            lengths = _message_lengths(read)
            room = USER_CHARS - (size - sum(lengths))
            limit = _message_limit(lengths, room, USER_MESSAGE_CHARS)
            blocks = _user_sessions(recent, before + 1, activity, limit)
        # Still over: the oldest sessions go, whole and counted.
        while len(blocks) > 1 and len("\n\n".join(blocks)) > USER_CHARS:
            blocks.pop(0)
            before += 1
        content = "\n\n".join(blocks)
        if before:
            content = f"[{before} earlier sessions not shown]\n\n{content}"
        active_days = {s.start_time.date() for s in spans}
        label = labels.get(end_user_id, "") or end_user_id
        first_input = _io(ordered[0][0])[0]
        trace_ids = [str(span.trace_id) for span in spans]
        units[end_user_id] = UnitText(
            unit_id=end_user_id,
            content=_unread(activity) + _call_note(read) + content,
            excerpt=_clip(_plain(first_input), EXCERPT_CHARS),
            label=label,
            user_id=label,
            time=spans[-1].start_time,
            source_created_at=_first_arrival(spans, arrivals, activity),
            metrics={
                **_span_metrics(spans, [usage.get(key) for key in trace_ids]),
                "source_created_at": _first_arrival(
                    spans, arrivals, activity
                ).isoformat()
                if _first_arrival(spans, arrivals, activity)
                else None,
                "source_trace_ids": trace_ids,
                "source_session_ids": list(
                    dict.fromkeys(
                        str(span.trace_session_id)
                        for span in spans
                        if span.trace_session_id
                    )
                ),
                "sessions": len(ordered),
                "turns": len(spans),
                "active_days": len(active_days),
                "first_seen": spans[0].start_time.isoformat(),
                "last_seen": spans[-1].start_time.isoformat(),
            },
            output=_io(spans[-1])[1],
        )
    return units


# A speaker other than the customer or the agent (a person on the line, an
# actor in the scenario) is kept under this fixed label, never under their own
# name: none of the line patterns above can match it, so such a line is never
# read as the customer's, the agent's or a tool call's.
OTHER_SPEAKER = "Someone else"
_SPEAKER_LINE = {"customer": "User", "agent": "Assistant"}
# Why a call that is asked for could not be read (``UnitText.metrics``): kept
# apart from a call that has no transcript, which the run skips and counts.
UNREADABLE = "unreadable"


def _call_text(turns: list[dict]) -> tuple[str, str, int]:
    """A call's turns as the text a report reads: one line for each message
    with its whitespace collapsed, so words inside a message can never start
    a line of their own, all of them whole when they fit SESSION_CHARS.
    Returns the text, the customer's first words and the number of messages."""
    said = []
    for turn in turns:
        text = " ".join(_scrub(str(turn.get("text") or "")).split())
        if text:
            speaker = str(turn.get("speaker") or "")
            said.append((_SPEAKER_LINE.get(speaker, OTHER_SPEAKER), text))
    lengths = [len(text) for _, text in said]
    # A line's speaker and the blank line after it.
    around = sum(len(speaker) + len(": \n\n") for speaker, _ in said)
    limit = _message_limit(lengths, SESSION_CHARS - around, MESSAGE_CHARS)
    lines = [_Turn(f"{speaker}: {_message(text, limit)}") for speaker, text in said]
    first = next((text for speaker, text in said if speaker == "User"), "")
    return _turns_text(lines, SESSION_CHARS), first, len(lines)


def _unreadable(call_id: str, reason: str) -> UnitText:
    return UnitText(unit_id=call_id, metrics={UNREADABLE: reason})


def load_calls(
    test_execution_id: str, call_ids: list[str], shared: dict | None = None
) -> dict[str, UnitText]:
    """The calls of one simulation run as report units, read through the call
    evidence reader (secrets masked). A call is selected by id and that run;
    its organisation and workspace are the run's own. A call with no
    transcript is left out. A call that could not be read (not of this run,
    deleted, the run gone, its store failing) comes back marked ``unreadable``
    so the run never counts it as one with no transcript. ``shared`` is the
    evidence memo, for a caller reading one run's calls in several batches."""
    import uuid

    from simulate.models.test_execution import CallExecution, TestExecution
    from simulate.services.call_evidence import (
        CallRefused,
        Kind,
        State,
        read_call_evidence,
    )

    asked = {}
    for value in call_ids:
        try:
            asked[str(uuid.UUID(str(value)))] = str(value)
        except ValueError:
            continue
    run = (
        TestExecution._base_manager.select_related("run_test")
        .filter(id=test_execution_id, deleted=False, run_test__deleted=False)
        .first()
    )
    if run is None:
        return {
            original: _unreadable(original, "not_found") for original in asked.values()
        }
    found = {}
    if asked:
        found = {
            str(call.id): call
            for call in CallExecution._base_manager.filter(
                id__in=list(asked), test_execution_id=run.id, deleted=False
            ).select_related("test_execution__run_test")
        }
    units: dict[str, UnitText] = {}
    shared = {} if shared is None else shared
    for canonical, original in asked.items():
        call = found.get(canonical)
        if call is None:
            units[original] = _unreadable(original, "not_found")
            continue
        try:
            evidence = read_call_evidence(
                call,
                [Kind.TRANSCRIPT],
                organization_id=run.run_test.organization_id,
                workspace_id=run.run_test.workspace_id,
                shared=shared,
            )[Kind.TRANSCRIPT]
        except CallRefused:
            units[original] = _unreadable(original, "refused")
            continue
        if evidence.state != State.PRESENT:
            if evidence.cause is not None and evidence.cause.value == "unreadable":
                units[original] = _unreadable(original, "store_failed")
            continue
        content, first, count = _call_text(list(evidence.content or []))
        if not content:
            continue
        stamp = call.created_at
        units[original] = UnitText(
            unit_id=original,
            content=content,
            excerpt=_clip(_plain(first), EXCERPT_CHARS),
            label=_clip(_plain(first), 80),
            time=stamp,
            source_created_at=stamp,
            metrics={"calls": 1, "turns": count},
        )
    return units


def load_units(
    unit: str,
    project_id: str,
    unit_ids: list[str],
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    keep_empty: bool = False,
    read_steps: bool = True,
    version_cutoff: int | None = None,
    test_execution_id: str | None = None,
    shared: dict | None = None,
) -> dict[str, UnitText]:
    """Each unit's text and metrics. ``keep_empty`` keeps units whose roots
    hold no input or output (users always are); ``read_steps=False`` leaves
    out their steps (a v2 run reads them itself). ``calls`` are the calls of
    the simulation run ``test_execution_id``, with ``shared`` as their
    evidence memo; any other unit not named here is an error, never read as
    traces. A unit's cost and tokens are of all its spans (``read_usage``)."""
    if unit == "calls":
        if not test_execution_id:
            raise ValueError("calls are read through their simulation run")
        return load_calls(test_execution_id, unit_ids, shared=shared)
    if unit == "sessions":
        return load_sessions(
            project_id,
            unit_ids,
            keep_empty=keep_empty,
            read_steps=read_steps,
            read_usage=True,
            version_cutoff=version_cutoff,
        )
    if unit == "users":
        return load_users(
            project_id,
            unit_ids,
            since,
            until,
            read_steps=read_steps,
            read_usage=True,
            version_cutoff=version_cutoff,
        )
    if unit == "traces":
        return load_traces(
            project_id,
            unit_ids,
            keep_empty=keep_empty,
            read_steps=read_steps,
            read_usage=True,
            version_cutoff=version_cutoff,
        )
    raise ValueError(f"unknown unit {unit!r}")
