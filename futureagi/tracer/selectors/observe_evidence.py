"""What Observe recorded for the sessions or calls a person picked, read to
build a regression test from: the conversation, the tool calls with their
inputs and outputs, and the labels people gave it.

Every part says when it could not be read, or was cut. Anything the user
deleted stays out (``retained_spans``), so evidence never outlives its source.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

import structlog
from django.db.models import Q

from model_hub.models.score import Score
from simulate.utils.session_comparison import parse_voice_span_transcripts
from tracer.models.project import Project
from tracer.services.analysis_retention import retained_spans
from tracer.services.clickhouse.v2.span_reader import CHSpan, merge_span_attributes
from tracer.services.instant_eval_rows import message_text
from tracer.utils.pii_scrubber import STRADDLE_CHARS, cut_clear

logger = structlog.get_logger(__name__)

# A "trace" is one trace with no conversation root, read as one exchange: an SDK
# agent's trace that has no session.
SourceKind = Literal["session", "call", "trace"]
# What a label was given to: the whole session, one trace, or one span.
# "row": a dataset row's label column.
LabelTarget = Literal["session", "trace", "span", "row"]

# A turn's text, a tool call's input and output, and its error are each cut to
# these characters. A source keeps MAX_TURNS turns, its first and last half, and
# MAX_TOOL_CALLS calls, failed ones first: a failure often comes at the end.
TURN_CHARS = 2000
TOOL_FIELD_CHARS = 2000
TOOL_ERROR_CHARS = 300
MAX_TURNS = 100
MAX_TOOL_CALLS = 100

# A character class that matches nothing. The activity read counts image and
# audio parts with a pair of patterns; evidence reads no media, so it counts none.
_NO_MEDIA = (r"[^\s\S]", r"[^\s\S]")
_DATA_URI = re.compile(r"data:[\w.+-]+/[\w.+-]+;base64,[A-Za-z0-9+/=]*")
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{200,}")
_AGENT_ROLES = ("assistant", "ai", "agent", "model", "bot")
# LangChain and LangGraph write a message's role as its ``type``, or as the class
# named last in a serialised constructor object's ``id``.
_LANGCHAIN_TYPES = ("human", "ai", "system", "tool", "function", "chat", "developer")
_LANGCHAIN_CLASSES = {
    "HumanMessage": "human",
    "HumanMessageChunk": "human",
    "AIMessage": "ai",
    "AIMessageChunk": "ai",
    "SystemMessage": "system",
    "ToolMessage": "tool",
    "FunctionMessage": "function",
    "ChatMessage": "chat",
}
# The agent's text fields in an output object; never ``input`` or ``query``,
# which hold the user's side.
_AGENT_TEXT_KEYS = (
    "content",
    "text",
    "message",
    "output",
    "answer",
    "result",
    "response",
)


@dataclass(frozen=True)
class Turn:
    role: Literal["user", "agent"]
    text: str
    truncated: bool
    trace_id: str
    # When the turn's trace started; None for a voice turn, whose own time the
    # call does not record.
    at: datetime | None


@dataclass(frozen=True)
class ToolCall:
    span_id: str
    trace_id: str
    name: str
    at: datetime
    failed: bool
    error: str
    input: str
    output: str
    input_truncated: bool
    output_truncated: bool


@dataclass(frozen=True)
class Label:
    name: str
    kind: str
    value: object
    notes: str
    target: LabelTarget


@dataclass(frozen=True)
class SourceEvidence:
    """One session or call as Observe recorded it, a dataset row, or a
    transcript a person added.

    ``tool_calls`` is None when the calls could not be read, and
    ``transcript_unreadable`` says a recorded transcript could not be parsed;
    the ``*_truncated`` flags say a cap cut a part (``labels_truncated`` is set
    only by a reader that cuts the labels' text). ``expected`` is a dataset
    row's expected outcome; None when nothing records one."""

    source_id: str
    trace_ids: tuple[str, ...]
    # None for a transcript a person added, which records no time.
    started_at: datetime | None
    ended_at: datetime | None
    turns: tuple[Turn, ...]
    turns_truncated: bool
    # Middle turns left out to fit; the first and last are kept.
    turns_omitted: int
    transcript_unreadable: bool
    tool_calls: tuple[ToolCall, ...] | None
    tool_calls_truncated: bool
    labels: tuple[Label, ...]
    labels_truncated: bool = False
    expected: str | None = None
    expected_truncated: bool = False


def observe_evidence(
    project: Project, source_kind: SourceKind, source_ids: list[str]
) -> dict[str, SourceEvidence]:
    """Evidence for each id asked that the project still holds, keyed by that
    id as given. An id is absent when nothing of it is retained in the project,
    or when a call read names a non-conversation trace. A trace read accepts
    standalone traces (including conversation roots and wrapper roots whose I/O
    lives on child LLM or agent spans)."""
    from tracer.services.clickhouse.v2 import get_reader

    project_id = str(project.id)
    asked = {_canonical(source_id): source_id for source_id in source_ids}
    if not asked:
        return {}
    with get_reader() as reader:
        if source_kind == "session":
            roots = reader.roots_by_session_ids(
                list(asked.values()), project_id=project_id
            )
        elif source_kind == "call":
            roots = [
                root
                for root in reader.roots_by_trace_ids(
                    list(asked.values()), project_id=project_id, include_heavy=True
                )
                if root.observation_type == "conversation"
            ]
        else:
            roots = list(
                reader.roots_by_trace_ids(
                    list(asked.values()), project_id=project_id, include_heavy=False
                )
            )
            # Conversation-typed traces hold provider_transcript in heavy columns;
            # re-read only those roots with include_heavy=True so regular traces stay lean.
            conv_ids = sorted(
                {
                    str(root.trace_id)
                    for root in roots
                    if root.observation_type == "conversation"
                }
            )
            if conv_ids:
                heavy = {
                    (str(span.trace_id), getattr(span, "id", None)): span
                    for span in reader.roots_by_trace_ids(
                        conv_ids, project_id=project_id, include_heavy=True
                    )
                }
                roots = [
                    heavy.get((str(root.trace_id), getattr(root, "id", None)), root)
                    for root in roots
                ]
        roots = retained_spans(project_id, roots)
        activity = _activity(reader, project_id, roots)

        by_source: dict[str, dict[str, CHSpan]] = defaultdict(dict)
        for root in roots:
            key = root.trace_session_id if source_kind == "session" else root.trace_id
            source_id = asked.get(_canonical(key))
            if source_id is not None:
                # Roots come oldest version first; a later version of a root wins.
                by_source[source_id][str(root.trace_id)] = root
        child_fallback = _child_turn_fallback(reader, project_id, by_source)
        labels = _labels(reader, project, source_kind, by_source)
    return {
        source_id: _evidence(
            source_id,
            source_kind,
            sorted(spans.values(), key=lambda span: span.start_time),
            activity,
            labels.get(source_id, ()),
            child_fallback,
        )
        for source_id, spans in by_source.items()
    }


def _canonical(value: object) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        return str(value)


def _activity(reader, project_id: str, roots) -> dict[str, list[dict]] | None:
    """Each trace's tool calls and failed steps, failed first; None when they
    could not be read, so the part reads as unreadable rather than empty."""
    trace_ids = sorted({str(root.trace_id) for root in roots})
    if not trace_ids:
        return {}
    try:
        rows = reader.activity_by_trace_ids(
            trace_ids,
            project_id=project_id,
            media_patterns=_NO_MEDIA,
            # Read past the cut, so a value the cut would split is seen whole.
            field_chars=TOOL_FIELD_CHARS + STRADDLE_CHARS,
            error_chars=TOOL_ERROR_CHARS + STRADDLE_CHARS,
            per_trace=MAX_TOOL_CALLS,
        )
    except Exception:
        logger.exception("observe_evidence_activity_unreadable", traces=len(trace_ids))
        return None
    by_trace: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_trace[str(row["trace_id"])].append(row)
    return by_trace


def _evidence(
    source_id: str,
    source_kind: SourceKind,
    roots: list[CHSpan],
    activity: dict[str, list[dict]] | None,
    labels: tuple[Label, ...],
    child_fallback: dict[str, list[Turn]] | None = None,
) -> SourceEvidence:
    turns: list[Turn] = []
    unreadable = False
    for root in roots:
        if source_kind == "call" or root.observation_type == "conversation":
            found, bad = _call_turns([root])
            unreadable = unreadable or bad
        else:
            found = _session_turns([root])
            if not found and child_fallback:
                found = list(child_fallback.get(str(root.trace_id), ()))
        turns.extend(found)
    calls, calls_truncated = _tool_calls(roots, activity)
    return SourceEvidence(
        source_id=source_id,
        trace_ids=tuple(str(root.trace_id) for root in roots),
        started_at=roots[0].start_time,
        ended_at=max(root.end_time or root.start_time for root in roots),
        turns=head_and_tail(turns, MAX_TURNS),
        turns_truncated=len(turns) > MAX_TURNS,
        turns_omitted=max(0, len(turns) - MAX_TURNS),
        transcript_unreadable=unreadable,
        tool_calls=calls,
        tool_calls_truncated=calls_truncated,
        labels=labels,
    )


_CHILD_SPAN_TYPES = frozenset({"llm", "agent", "chain"})
_CHILD_SPAN_CAP_PER_TRACE = 40


def _child_turn_fallback(
    reader,
    project_id: str,
    by_source: dict[str, dict[str, CHSpan]],
) -> dict[str, list[Turn]]:
    """For non-conversation traces whose wrapper root span carries no input or
    output text, fall back to child LLM/agent/chain spans in bounded order."""
    empty_trace_ids = sorted(
        {
            str(root.trace_id)
            for spans in by_source.values()
            for root in spans.values()
            if root.observation_type != "conversation" and not _session_turns([root])
        }
    )
    if not empty_trace_ids:
        return {}
    try:
        spans = reader.list_by_trace_ids(
            empty_trace_ids,
            project_id=project_id,
            include_heavy=False,
            limit=len(empty_trace_ids) * _CHILD_SPAN_CAP_PER_TRACE,
        )
    except Exception:
        logger.exception(
            "observe_evidence_child_fallback_failed", traces=len(empty_trace_ids)
        )
        return {}
    by_trace: dict[str, list[CHSpan]] = defaultdict(list)
    for span in spans:
        if not span.parent_span_id:
            continue
        obs_type = str(span.observation_type or "").lower()
        if obs_type and obs_type not in _CHILD_SPAN_TYPES:
            continue
        by_trace[str(span.trace_id)].append(span)
    extracted: dict[str, list[Turn]] = {}
    for trace_id, children in by_trace.items():
        # Prefer agent/chain spans when they hold I/O; else fall back to llm spans.
        agent_spans = [
            s
            for s in children
            if str(s.observation_type or "").lower() in ("agent", "chain")
        ]
        turns = _session_turns(agent_spans) if agent_spans else []
        if not turns:
            llm_spans = [
                s for s in children if str(s.observation_type or "").lower() == "llm"
            ]
            turns = _session_turns(llm_spans)
        if turns:
            extracted[trace_id] = turns
    return extracted


def head_and_tail(turns: list[Turn], keep: int) -> tuple[Turn, ...]:
    """At most ``keep`` turns: the first and last halves."""
    if len(turns) <= keep:
        return tuple(turns)
    return tuple(turns[: keep - keep // 2] + turns[len(turns) - keep // 2 :])


def _session_turns(roots: list[CHSpan]) -> list[Turn]:
    """A text session: each trace is one exchange, the user's text in its input
    (``message_text``) then the agent's reply in its output (``_agent_text``)."""
    turns = []
    for root in roots:
        attrs = root.attrs_string or {}
        for role, value in (
            ("user", message_text(attrs.get("input.value") or root.input)),
            ("agent", _agent_text(attrs.get("output.value") or root.output)),
        ):
            turn = recorded_turn(role, value, str(root.trace_id), root.start_time)
            if turn is not None:
                turns.append(turn)
    return turns


def _call_turns(roots: list[CHSpan]) -> tuple[list[Turn], bool]:
    """A call: the transcript its conversation span recorded, without the tool
    messages (those are read as tool calls), and whether a recorded transcript
    could not be parsed and nothing else could be read in its place."""
    turns: list[Turn] = []
    unreadable = False
    for root in roots:
        attrs = merge_span_attributes(
            root.attrs_string, root.attrs_number, root.attrs_bool, root.attributes_extra
        )
        # Collector ingest keeps the provider transcript as a JSON string in
        # attrs_string; the parser reads only a list, and would otherwise drop
        # a call where only the caller spoke (a voicemail, a hang-up).
        transcript = attrs.get("provider_transcript")
        corrupt = False
        if isinstance(transcript, str) and transcript:
            try:
                attrs["provider_transcript"] = json.loads(transcript)
            except ValueError:
                corrupt = True
                logger.warning(
                    "observe_evidence_transcript_unparseable", trace_id=root.trace_id
                )
        found = [
            turn
            for entry in parse_voice_span_transcripts(attrs)
            if (
                turn := recorded_turn(
                    "user" if entry["role"] == "user" else "agent",
                    " ".join(str(m) for m in entry.get("messages") or [] if m),
                    str(root.trace_id),
                    None,
                )
            )
            is not None
        ]
        unreadable = unreadable or (corrupt and not found)
        turns.extend(found)
    return turns, unreadable


def recorded_turn(role, value: str, trace_id: str, at: datetime | None) -> Turn | None:
    """A turn's text without media or binary runs, cut to TURN_CHARS; None
    when nothing is left."""
    text = _BASE64_RUN.sub("[binary data]", _DATA_URI.sub("[media]", value or ""))
    text = text.strip()
    if not text:
        return None
    return Turn(
        role=role,
        text=cut_clear(text, TURN_CHARS),
        truncated=len(text) > TURN_CHARS,
        trace_id=trace_id,
        at=at,
    )


def _agent_text(value) -> str:
    """The agent's reply in a root's output, which is JSON or plain text.

    A chat (``_chat_messages``) gives the content of its last message whose role
    is in ``_AGENT_ROLES``, and nothing when it holds none: its user message is
    not the reply. Otherwise an object gives its first string field among
    ``_AGENT_TEXT_KEYS``, never ``input`` or ``query``. Anything else, including
    text that is not JSON, is its raw text."""
    text = value if isinstance(value, str) else json.dumps(value)
    stripped = (text or "").strip()
    if stripped[:1] not in ("[", "{"):
        return text or ""
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return text
    messages = _chat_messages(parsed)
    if messages is not None:
        for role, content in reversed(messages):
            if role in _AGENT_ROLES:
                if content is None:
                    return ""
                return content if isinstance(content, str) else json.dumps(content)
        return ""
    if isinstance(parsed, dict):
        for key in _AGENT_TEXT_KEYS:
            field = parsed.get(key)
            if isinstance(field, str):
                return field
    return text


def _chat_messages(parsed) -> list[tuple[str, object]] | None:
    """A chat's messages as (role, content): the messages of an array, or of
    one held under ``messages``. None when it holds no message, such as a list
    of documents or content parts."""
    messages = parsed.get("messages") if isinstance(parsed, dict) else parsed
    if not isinstance(messages, list):
        return None
    found = [m for item in messages if (m := _as_message(item)) is not None]
    return found or None


def _as_message(item) -> tuple[str, object] | None:
    """An item's role and content when it is a chat message: an object with a
    string ``role``; a LangChain message, whose ``type`` (in ``_LANGCHAIN_TYPES``)
    is its role when it has no role, and which has ``content``; or a LangChain
    constructor object, whose role is ``kwargs.type`` or the class named last in
    its ``id`` and whose content is ``kwargs.content``. A class name in ``type``
    (``AIMessageChunk``) reads as its base role (``ai``). None otherwise."""
    if not isinstance(item, dict):
        return None
    kwargs = item.get("kwargs")
    constructor = item.get("lc") and item.get("type") == "constructor"
    if constructor and isinstance(kwargs, dict):
        ids = item.get("id")
        name = ids[-1] if isinstance(ids, list) and ids else ""
        named = str(kwargs.get("type") or _LANGCHAIN_CLASSES.get(str(name), ""))
        named = _LANGCHAIN_CLASSES.get(named, named)
        if named == "chat" and isinstance(kwargs.get("role"), str):
            named = kwargs["role"]
        return named, kwargs.get("content")
    role = item.get("role")
    kind = item.get("type")
    kind = _LANGCHAIN_CLASSES.get(kind, kind) if isinstance(kind, str) else None
    if not role and kind in _LANGCHAIN_TYPES and "content" in item:
        return kind, item["content"]
    if isinstance(role, str):
        return role, item.get("content")
    return None


def _tool_calls(
    roots: list[CHSpan], activity: dict[str, list[dict]] | None
) -> tuple[tuple[ToolCall, ...] | None, bool]:
    if activity is None:
        return None, False
    calls: list[ToolCall] = []
    truncated = False
    for root in roots:
        rows = activity.get(str(root.trace_id), [])
        # ``in_trace`` counts the trace's tool calls and failed steps; a read
        # that returned fewer left some out.
        truncated = truncated or bool(rows and rows[0]["in_trace"] > len(rows))
        calls.extend(
            ToolCall(
                span_id=str(row["id"]),
                trace_id=str(row["trace_id"]),
                name=str(row["name"] or ""),
                at=row["start_time"],
                failed=str(row["status"] or "").upper() == "ERROR",
                error=cut_clear(str(row["status_message"] or ""), TOOL_ERROR_CHARS),
                input=cut_clear(str(row["input"] or ""), TOOL_FIELD_CHARS),
                output=cut_clear(str(row["output"] or ""), TOOL_FIELD_CHARS),
                input_truncated=int(row["input_chars"] or 0) > TOOL_FIELD_CHARS,
                output_truncated=int(row["output_chars"] or 0) > TOOL_FIELD_CHARS,
            )
            for row in rows
            if row["observation_type"] == "tool"
        )
    # Failed calls go into the cap first, then show in the order they ran.
    kept = sorted(calls, key=lambda call: (not call.failed, call.at, call.span_id))
    kept = sorted(kept[:MAX_TOOL_CALLS], key=lambda call: (call.at, call.span_id))
    return tuple(kept), truncated or len(calls) > MAX_TOOL_CALLS


def _labels(
    reader,
    project: Project,
    source_kind: SourceKind,
    by_source: dict[str, dict[str, CHSpan]],
) -> dict[str, tuple[Label, ...]]:
    """The annotations on each source, on itself, one of its traces or one of
    their spans: input evidence for a test, never its verdict. Read within the
    project's organization and project only."""
    source_of_trace = {
        _canonical(trace_id): source_id
        for source_id, spans in by_source.items()
        for trace_id in spans
    }
    if not source_of_trace:
        return {}
    sessions = {_canonical(source_id): source_id for source_id in by_source}
    match = Q(trace_id__in=list(source_of_trace))
    if source_kind == "session":
        match |= Q(trace_session_id__in=list(sessions))
    # A span's annotation often leaves trace_id empty; it can only have been
    # made after the span started.
    earliest = min(
        root.start_time for spans in by_source.values() for root in spans.values()
    )
    match |= Q(observation_span_id__isnull=False, created_at__gte=earliest)
    scores = list(
        Score.no_workspace_objects.filter(
            match,
            Q(tracer_project_id=project.id) | Q(tracer_project_id__isnull=True),
            organization_id=project.organization_id,
            deleted=False,
            label__deleted=False,
        )
        .select_related("label")
        .order_by("created_at", "id")
    )
    span_trace = reader.trace_ids_for_span_ids(
        sorted(
            {
                str(score.observation_span_id)
                for score in scores
                if score.observation_span_id and not score.trace_id
            }
        ),
        project_id=str(project.id),
    )
    labels: dict[str, list[Label]] = defaultdict(list)
    for score in scores:
        session = sessions.get(_canonical(score.trace_session_id))
        source_id: str | None
        target: LabelTarget
        if source_kind == "session" and session is not None:
            source_id, target = session, "session"
        else:
            trace_id = score.trace_id or span_trace.get(str(score.observation_span_id))
            source_id = source_of_trace.get(_canonical(trace_id))
            target = "span" if score.observation_span_id else "trace"
        if source_id is None:
            continue
        labels[source_id].append(
            Label(
                name=score.label.name,
                kind=str(score.label.type),
                value=score.value,
                notes=score.notes or "",
                target=target,
            )
        )
    return {source_id: tuple(found) for source_id, found in labels.items()}
