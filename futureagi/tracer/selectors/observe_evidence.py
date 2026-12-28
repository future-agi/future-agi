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
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import structlog
from django.db import DatabaseError
from django.db.models import Q

from model_hub.models.score import Score
from simulate.utils.session_comparison import parse_voice_span_transcripts
from tracer.models.project import Project
from tracer.services.analysis_retention import retained_spans
from tracer.services.clickhouse.v2.span_reader import (
    CHSpan,
    TraceUnit,
    merge_span_attributes,
)
from tracer.services.instant_eval_rows import agent_text, message_text
from tracer.services.simulation_visibility import is_marked_span_attributes
from tracer.utils.pii_scrubber import (
    BINARY_MARKER,
    MEDIA_MARKER,
    STRADDLE_CHARS,
    cut_clear,
)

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
# Trace ids one read of their roots binds (traces_in_sessions): a statement
# inlines them, about 40 bytes each.
_TRACE_BATCH = 2000

# A character class that matches nothing. The activity read counts image and
# audio parts with a pair of patterns; evidence reads no media, so it counts none.
_NO_MEDIA = (r"[^\s\S]", r"[^\s\S]")
_DATA_URI = re.compile(r"data:[\w.+-]+/[\w.+-]+;base64,[A-Za-z0-9+/=]*")
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{200,}")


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
    simulated: bool | None = None
    session_id: str | None = None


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
    asked = {canonical_observe_id(source_id): source_id for source_id in source_ids}
    if not asked:
        return {}
    with get_reader() as reader:
        if source_kind == "session":
            roots = reader.roots_by_session_ids(
                list(asked.values()), project_id=project_id, first_per_trace=True
            )
        elif source_kind == "call":
            roots = reader.roots_by_trace_ids(
                list(asked.values()), project_id=project_id, include_heavy=True
            )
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
        # Both readers order live roots by start time and id. Choose before
        # filtering by kind or retention, so neither can promote a later root.
        first: dict[tuple[str | None, str], CHSpan] = {}
        for root in roots:
            key_id = (
                root.trace_session_id if source_kind == "session" else None,
                root.trace_id,
            )
            first.setdefault(key_id, root)
        roots = retained_spans(project_id, first.values())
        if source_kind == "call":
            roots = [root for root in roots if root.observation_type == "conversation"]
        activity = _activity(reader, project_id, roots)

        by_source: dict[str, dict[str, CHSpan]] = defaultdict(dict)
        for root in roots:
            key = root.trace_session_id if source_kind == "session" else root.trace_id
            source_id = asked.get(canonical_observe_id(key))
            if source_id is not None:
                by_source[source_id][str(root.trace_id)] = root
        child_fallback = _child_turn_fallback(reader, project_id, by_source)
        labels = _labels(reader, project, source_kind, by_source)
    simulated_map = _simulated_by_source(project, source_kind, by_source)
    return {
        source_id: _evidence(
            source_id,
            source_kind,
            sorted(spans.values(), key=lambda span: span.start_time),
            activity,
            labels.get(source_id, ()),
            child_fallback,
            simulated=simulated_map.get(source_id),
        )
        for source_id, spans in by_source.items()
    }


def session_survivors(session_ids: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Return owners of the ids asked and of every alias in their groups.
    Unmerged ids resolve to themselves. A failed read must propagate.
    """
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        groups, aliases = reader.resolve_ids("trace_session_id_remap", session_ids)
    owners = {raw: survivor for survivor, members in groups.items() for raw in members}
    if any(not owners.get(raw) for raw in session_ids):
        raise ValueError("Missing session survivor")
    return owners, aliases


def traces_in_sessions(
    project_id: str, trace_ids: list[str], session_ids: list[str] | dict[str, str]
) -> set[tuple[str, str]]:
    """Each of ``trace_ids`` the project holds in one of ``session_ids``, with that
    session, both as given: a session is read as every trace in it, so a call or
    trace of the session is part of what a read of the session holds. A session is
    matched through its consolidation (its survivor), as Observe reads one; a trace
    whose root is deleted is left out. Bounded reads of the traces' roots
    (``trace_units``) and of the sessions' remaps. A mapping supplies
    already resolved survivors for this request."""
    from tracer.services.clickhouse.v2 import get_reader

    traces = list(dict.fromkeys(trace_ids))
    if not traces or not session_ids:
        return set()
    units: dict[str, TraceUnit] = {}
    with get_reader() as reader:
        for start in range(0, len(traces), _TRACE_BATCH):
            units.update(
                reader.trace_units(
                    traces[start : start + _TRACE_BATCH], project_id=project_id
                )
            )
        # A restricted read may already have resolved every session in scope.
        survivors = (
            session_ids
            if isinstance(session_ids, dict)
            else reader.remap_groups("trace_session_id_remap", session_ids)
        )
    sessions: dict[str, list[str]] = defaultdict(list)
    for session_id in dict.fromkeys(session_ids):
        canonical = canonical_observe_id(session_id)
        owner = survivors.get(session_id, survivors.get(canonical, canonical))
        sessions[canonical_observe_id(owner)].append(session_id)
    given: dict[str, list[str]] = defaultdict(list)
    for trace in traces:
        given[canonical_observe_id(trace)].append(trace)
    return {
        (original, session_id)
        for trace_id, unit in units.items()
        if unit.session_id
        for original in given.get(canonical_observe_id(trace_id), ())
        for session_id in sessions.get(canonical_observe_id(unit.session_id), ())
    }


def canonical_observe_id(value: object) -> str:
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
            # No compacted step is read for media it cannot match, so an
            # item missing on a step that is not shown leaves the calls
            # readable.
            count_media=False,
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
    *,
    simulated: bool | None = None,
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
    if source_kind != "call" and _session_content_unavailable(
        [root for root in roots if root.observation_type != "conversation"]
    ):
        # A turn would be a preview, not what was said: no turn is
        # kept, and the transcript reads as unreadable.
        turns, unreadable = [], True
    calls, calls_truncated = _tool_calls(roots, activity)
    return SourceEvidence(
        source_id=source_id,
        trace_ids=tuple(str(root.trace_id) for root in roots),
        session_id=str(roots[0].trace_session_id)
        if roots[0].trace_session_id
        else None,
        started_at=roots[0].start_time,
        ended_at=max(root.end_time or root.start_time for root in roots),
        turns=head_and_tail(turns, MAX_TURNS),
        turns_truncated=len(turns) > MAX_TURNS,
        turns_omitted=max(0, len(turns) - MAX_TURNS),
        transcript_unreadable=unreadable,
        tool_calls=calls,
        tool_calls_truncated=calls_truncated,
        labels=labels,
        simulated=simulated,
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
            child_types=sorted(_CHILD_SPAN_TYPES),
            limit_per_trace=_CHILD_SPAN_CAP_PER_TRACE,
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
        used = agent_spans
        if not turns:
            llm_spans = [
                s for s in children if str(s.observation_type or "").lower() == "llm"
            ]
            turns = _session_turns(llm_spans)
            used = llm_spans
        if turns and _session_content_unavailable(used):
            # A turn read from a child whose full content could not be read
            # would be its stored preview: the trace keeps no child turn.
            continue
        if turns:
            extracted[trace_id] = turns
    return extracted


def head_and_tail(turns: list[Turn], keep: int) -> tuple[Turn, ...]:
    """At most ``keep`` turns: the first and last halves."""
    if len(turns) <= keep:
        return tuple(turns)
    return tuple(turns[: keep - keep // 2] + turns[len(turns) - keep // 2 :])


OBSERVE_EVIDENCE_CONSUMER = "observe_evidence"


def _session_content_unavailable(roots: list[CHSpan]) -> bool:
    """Whether a text session's turns would be read from a preview: a root
    side whose full content could not be read and that no exact attribute
    (``input.value`` / ``output.value``, which ``_session_turns`` prefers)
    replaces."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryContentUnavailable,
        require_full_content,
    )

    for root in roots:
        attrs = root.attrs_string or {}
        used = [
            side
            for side, key in (("input", "input.value"), ("output", "output.value"))
            if not attrs.get(key)
        ]
        try:
            require_full_content(root, consumer=OBSERVE_EVIDENCE_CONSUMER, sides=used)
        except TrajectoryContentUnavailable:
            logger.warning(
                "observe_evidence_transcript_content_unavailable",
                trace_id=str(root.trace_id),
            )
            return True
    return False


def _session_turns(roots: list[CHSpan]) -> list[Turn]:
    """A text session: each trace is one exchange, the user's text in its input
    (``message_text``) then the agent's reply in its output (``agent_text``)."""
    turns = []
    for root in roots:
        attrs = root.attrs_string or {}
        for role, value in (
            ("user", message_text(attrs.get("input.value") or root.input)),
            ("agent", agent_text(attrs.get("output.value") or root.output)),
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
    when nothing is left. The markers put in their place come from the PII
    scrubber, which reads a token beside one as possibly cut there."""
    text = _BASE64_RUN.sub(BINARY_MARKER, _DATA_URI.sub(MEDIA_MARKER, value or ""))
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
        canonical_observe_id(trace_id): source_id
        for source_id, spans in by_source.items()
        for trace_id in spans
    }
    if not source_of_trace:
        return {}
    sessions = {canonical_observe_id(source_id): source_id for source_id in by_source}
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
        session = sessions.get(canonical_observe_id(score.trace_session_id))
        source_id: str | None
        target: LabelTarget
        if source_kind == "session" and session is not None:
            source_id, target = session, "session"
        else:
            trace_id = score.trace_id or span_trace.get(str(score.observation_span_id))
            source_id = source_of_trace.get(canonical_observe_id(trace_id))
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


_PROVIDER_CALL_ID_ATTR_KEYS = (
    "vapi.call_id",
    "retell.call_id",
    "bland.call_id",
    "twilio.call_sid",
    "elevenlabs.conversation_id",
    "provider_call_id",
)


def _parse_json_mapping(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def _provider_call_ids_from_attrs(attrs: Mapping[str, Any]) -> list[str]:
    ids: list[str] = []
    for key in _PROVIDER_CALL_ID_ATTR_KEYS:
        val = attrs.get(key)
        if isinstance(val, str) and val.strip():
            ids.append(val.strip())
    return list(dict.fromkeys(ids))


def _simulated_by_source(
    project: Project,
    source_kind: SourceKind,
    by_source: Mapping[str, Mapping[str, CHSpan]],
) -> dict[str, bool]:
    """Per-source simulation provenance for voice-provider call imports.

    Checks canonical simulation marks on each call root span first, then matches
    extracted provider call identifiers against organization-scoped CallExecution
    records in a single batched query.
    """
    if source_kind != "call" or not by_source:
        return {}
    result: dict[str, bool] = {}
    candidates_by_source: dict[str, list[str]] = {}
    all_candidates: list[str] = []
    for source_id, spans in by_source.items():
        marked = False
        source_candidates: list[str] = []
        for root in spans.values():
            attrs = merge_span_attributes(
                root.attrs_string,
                root.attrs_number,
                root.attrs_bool,
                root.attributes_extra,
            )
            resource_attrs = _parse_json_mapping(getattr(root, "resource_attrs", ""))
            if is_marked_span_attributes(attrs, resource_attrs):
                marked = True
                break
            source_candidates.extend(_provider_call_ids_from_attrs(attrs))
        if marked:
            result[source_id] = True
        else:
            deduped = list(dict.fromkeys(source_candidates))
            candidates_by_source[source_id] = deduped
            all_candidates.extend(deduped)
            result[source_id] = False
    unique_candidates = list(dict.fromkeys(all_candidates))
    org_id = getattr(project, "organization_id", None)
    if not unique_candidates or not org_id:
        return result
    try:
        from simulate.models.test_execution import CallExecution

        rows = (
            CallExecution.objects.filter(
                test_execution__run_test__organization_id=org_id,
            )
            .filter(
                Q(customer_call_id__in=unique_candidates)
                | Q(service_provider_call_id__in=unique_candidates)
            )
            .values_list("customer_call_id", "service_provider_call_id")
        )
        matched_ids: set[str] = set()
        for customer_call_id, service_provider_call_id in rows:
            if customer_call_id:
                matched_ids.add(str(customer_call_id))
            if service_provider_call_id:
                matched_ids.add(str(service_provider_call_id))
    except DatabaseError as exc:
        logger.warning(
            "observe_evidence_call_execution_lookup_failed",
            project_id=str(project.id),
            error_type=type(exc).__name__,
        )
        return result
    if matched_ids:
        for source_id, cands in candidates_by_source.items():
            if any(cid in matched_ids for cid in cands):
                result[source_id] = True
    return result
