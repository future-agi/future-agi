"""Pure span/voice eval context; shared by ID resolution and exact GET payloads."""

from __future__ import annotations

import json
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.simulation_recordings import (
        EvidenceExecute,
        SpanEvidence,
        TraceKey,
    )


def build_span_context(span, *, consumer: str | None = None) -> dict:
    """Build a span_context dict from an ObservationSpan row.

    A span whose full input or output could not be read (a compacted
    trajectory side that is lost, corrupt or under the kill switch) keeps
    its ``content_unavailable`` list in the result, so the preview it holds
    is never mistaken for content. With ``consumer`` (an eval, an LLM) such
    a span is refused instead: ``TrajectoryContentUnavailable`` names the
    consumer. Inline and fully hydrated spans are unchanged.

    For voice spans (observation_type == 'conversation' or Vapi-style
    span_attributes present), promotes the most useful nested fields
    (transcript, recording_url, ended_reason, duration, meaningful
    input/output) to the top level so evaluator templates can use:

        {{span.transcript}}
        {{span.recording_url}}
        {{span.ended_reason}}
        {{span.duration_seconds}}
        {{span.input}}   # first user turn
        {{span.output}}  # last assistant turn

    instead of the deeply-nested real locations
    (`{{span.span_attributes.provider_transcript}}` etc.).
    """
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_UNAVAILABLE_KEY,
        require_full_content,
        unavailable_sides,
    )

    if consumer is not None:
        require_full_content(span, consumer=consumer)
    unavailable = unavailable_sides(span)

    base = {
        "id": span.id,
        "trace_id": str(span.trace_id) if getattr(span, "trace_id", None) else None,
        "name": span.name,
        "observation_type": span.observation_type,
        "input": span.input,
        "output": span.output,
        "span_attributes": span.span_attributes or {},
        "resource_attributes": span.resource_attributes or {},
        "status": span.status,
        "status_message": span.status_message,
        "model": span.model,
        "provider": span.provider,
        "start_time": str(span.start_time) if span.start_time else None,
        "end_time": str(span.end_time) if span.end_time else None,
        "latency_ms": span.latency_ms,
        "cost": float(span.cost) if span.cost is not None else None,
        "prompt_tokens": span.prompt_tokens,
        "completion_tokens": span.completion_tokens,
        "total_tokens": span.total_tokens,
        "metadata": span.metadata or {},
        "tags": span.tags or [],
    }
    if unavailable:
        base[CONTENT_UNAVAILABLE_KEY] = unavailable

    sa = span.span_attributes or {}
    is_voice = (
        span.observation_type == "conversation"
        or "vapi.call_id" in sa
        or "provider_transcript" in sa
        or "call_logs" in sa
    )
    if not is_voice:
        return base

    # Voice enrichment — hoist the useful fields.
    base["is_voice"] = True

    # Turn-by-turn transcript. Prefer the clean provider_transcript list
    # (role/content pairs) over the verbose raw_log messages.
    transcript = sa.get("provider_transcript")
    if not isinstance(transcript, list):
        # Fall back to raw_log.messages if present
        raw_log = sa.get("raw_log")
        if isinstance(raw_log, str):
            try:
                raw_log = json.loads(raw_log)
            except Exception:
                raw_log = None
        if isinstance(raw_log, dict):
            msgs = raw_log.get("messages")
            if isinstance(msgs, list):
                # Vapi messages have extra fields (time, secondsFromStart);
                # normalize to {role, content} for template use.
                transcript = [
                    {
                        "role": m.get("role"),
                        "content": m.get("message") or m.get("content"),
                    }
                    for m in msgs
                    if m.get("role") in ("user", "assistant", "bot", "system")
                ]
            else:
                transcript = None

    if isinstance(transcript, list) and transcript:
        base["transcript"] = transcript
        # Derive meaningful input/output from the transcript when the
        # top-level span.input/output are empty (Vapi leaves them null).
        if not base.get("input"):
            _first_user = next(
                (t.get("content") for t in transcript if t.get("role") in ("user",)),
                None,
            )
            if _first_user:
                base["input"] = _first_user
        if not base.get("output"):
            _last_asst = next(
                (
                    t.get("content")
                    for t in reversed(transcript)
                    if t.get("role") in ("assistant", "bot")
                ),
                None,
            )
            if _last_asst:
                base["output"] = _last_asst

    # Recording URLs — look in raw_log first, then flat attributes.
    raw_log = sa.get("raw_log")
    if isinstance(raw_log, str):
        try:
            raw_log = json.loads(raw_log)
        except Exception:
            raw_log = {}
    if not isinstance(raw_log, dict):
        raw_log = {}

    # Prefer the S3-mirrored flat alias over the raw ingest snapshot.
    base["recording_url"] = (
        sa.get("recording_url")
        or sa.get("recordingUrl")
        or (raw_log.get("artifact") or {})
        .get("recording", {})
        .get("mono", {})
        .get("combinedUrl")
        or raw_log.get("recordingUrl")
        or raw_log.get("recording_url")
    )
    base["stereo_recording_url"] = (
        sa.get("stereo_recording_url")
        or (raw_log.get("artifact") or {}).get("recording", {}).get("stereoUrl")
        or raw_log.get("stereoRecordingUrl")
        or raw_log.get("stereo_recording_url")
    )

    # Call-level fields that are commonly referenced in voice evals.
    base["call_status"] = sa.get("call.status") or raw_log.get("status")
    base["duration_seconds"] = (
        sa.get("call.duration")
        or raw_log.get("durationSeconds")
        or raw_log.get("duration_seconds")
    )
    base["ended_reason"] = sa.get("ended_reason") or raw_log.get("endedReason")
    base["provider_call_id"] = sa.get("vapi.call_id") or raw_log.get("id")
    base["provider_summary"] = raw_log.get("summary")

    # Metrics: WPM, interruptions, talk ratio, turn count
    base["metrics"] = {
        "turn_count": sa.get("call.total_turns"),
        "talk_ratio": sa.get("call.talk_ratio"),
        "user_wpm": sa.get("call.user_wpm"),
        "bot_wpm": sa.get("call.bot_wpm"),
        "user_interruptions": sa.get("numUserInterrupted"),
        "ai_interruption_rate": sa.get("ai_interruption_rate"),
        "avg_agent_latency_ms": sa.get("avg_agent_latency_ms"),
        "turn_latency_avg": sa.get("turnLatencyAverage"),
    }

    return base


# The keys ``build_span_context`` lifts a voice span's recordings to.
SPAN_RECORDING_KEYS = ("recording_url", "stereo_recording_url")


def without_span_recordings(span: dict, urls=()) -> dict:
    """A copy of a span (or its span context) with its recordings left out.

    The lifted recording keys are dropped, and every other value is passed
    through ``simulate.utils.recording_visibility.without_recordings``, so
    the recordings in ``span_attributes``, its ``raw_log`` included, are
    left out too, as is any value equal to one of the span's own recording
    URLs or of ``urls`` (keys, such as the linked call's own,
    ``PageRecordingGate.call_urls``), whatever key holds it. Where ``urls``
    holds ``EVERY_URL_KEY`` (a linked call id that names no call), every
    URL is left out (``without_urls``).
    """
    from simulate.utils.recording_visibility import (
        recording_urls_in,
        without_recordings,
    )

    served = without_recordings(
        {key: value for key, value in span.items() if key not in SPAN_RECORDING_KEYS},
        recording_urls_in(span) | set(urls),
    )
    # A dict is always read back as a dict; anything else is served empty.
    return served if isinstance(served, dict) else {}


def _span_field(span, name):
    """A field of a span given as a dict or as an object."""
    if isinstance(span, dict):
        return span.get(name)
    return getattr(span, name, None)


def _span_resource_marks(span):
    """The mark and run fields of a span's resource attributes, for a gate:
    the ``resource_marks`` a caller already trimmed, else its
    ``resource_attributes`` trimmed here."""
    from tracer.services.simulation_recordings import recording_resource_marks

    marks = _span_field(span, "resource_marks")
    if marks is not None:
        return marks
    return recording_resource_marks(_span_field(span, "resource_attributes"))


def _span_gate(
    span: dict,
    organization,
    memo: dict | None,
    trace_spans=(),
    trace_metadata=None,
    *,
    span_evidence: Iterable[SpanEvidence] = (),
    span_resource=None,
):
    """The recording gate of one span (or span context), as every tracer
    read path builds it: its links read by the shared resolver, its metadata
    and lifted provider call id included, the links of ``trace_spans``, the
    spans of its trace, with theirs, ``span_evidence``, what the evidence
    read found in every row of its trace (``read_trace_spans``), and the
    link ``trace_metadata``, the metadata of its trace's Postgres trace row
    (``trace_row_metadata``), holds, as the trace detail reads it: one more
    row with no attributes.

    The simulation mark and run references a span holds only in its resource
    attributes are read too: ``span_resource`` for ``span``, and the
    ``resource_marks`` of each of ``trace_spans``, neither of which is part of
    what is served."""
    from tracer.services.simulation_recordings import PageRecordingGate

    attributes = [
        span.get("span_attributes"),
        *(_span_field(other, "span_attributes") for other in trace_spans),
    ]
    metadata = [
        span.get("metadata"),
        *(_span_field(other, "metadata") for other in trace_spans),
    ]
    resources = [
        span_resource if span_resource is not None else _span_resource_marks(span),
        *(_span_resource_marks(other) for other in trace_spans),
    ]
    if trace_metadata is not None:
        attributes.append({})
        metadata.append(trace_metadata)
        resources.append(None)
    return PageRecordingGate(
        organization,
        attributes,
        provider_call_ids=(span.get("provider_call_id"),),
        span_metadata=metadata,
        span_resources=resources,
        span_evidence=span_evidence,
        memo=memo,
    )


class TraceSpansUnavailable(RuntimeError):
    """The evidence read of a span's trace, or the resource mark probe that
    starts it, failed or ran out of time, or the read found no row of the
    trace, so no verdict was reached."""


# The wall of the evidence read of one span's trace where its caller gives no
# deadline of its own (``read_trace_spans``).
TRACE_SPAN_EVIDENCE_WALL_MS = 20_000


@dataclass(frozen=True)
class TraceSpanEvidence:
    """What the evidence read decided for the trace of one span
    (``read_trace_spans``), for ``span_for_run``.

    ``elements`` are the distinct span tuples of every row of the trace
    (``simulation_recordings.SpanEvidence``), none where the read did not run
    or no row names anything; ``strict`` is set where the trace is served in
    strict mode without a gate verdict (over the evidence bounds, a cap
    overrun, or more tuples than the read keeps).
    """

    elements: tuple[SpanEvidence, ...] = ()
    strict: bool = False


def read_trace_spans(
    # Unread: kept so callers that hand over the trace store's reader need no change.
    reader: Any,
    trace_id,
    project_id,
    organization,
    *,
    span=None,
    memo=None,
    execute: EvidenceExecute | None = None,
    deadline: ReadDeadline | None = None,
) -> TraceSpanEvidence:
    """What decides the recordings of a span of a trace in ``project_id``
    (``span_for_run``), with no span of it read into Python.

    The trace is decided by every physical row of it, superseded and deleted
    versions included, with the evidence read
    (``simulation_recordings.read_trace_evidence``), under ``deadline``
    (else ``TRACE_SPAN_EVIDENCE_WALL_MS``) with ``execute`` (else
    ``evidence_execute``); ``reader`` is not read. It runs where ``span``
    (the span served) names a call or a simulation mark, its resource
    attributes included, or else where ``organization`` has any simulation
    call, or is unknown (``spans_may_link_a_call``, its one query kept in
    ``memo``), or else where a physical row of the trace has a resource mark
    path (``read_resource_marked_traces``, one bounded probe of the trace's
    key, asked only where nothing else starts the read, under the same
    deadline), as the lists start it; elsewhere no row of the trace can link
    a call of the organization, and nothing is returned. A provider call id
    alone, the span's lifted ``provider_call_id`` included, runs the read
    only where the organization has a call or is unknown.

    Raises ``TraceSpansUnavailable`` only where the probe or the evidence
    read fails or runs out of time, or the read finds no row of the trace.
    """
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.simulation_recordings import (
        TraceEvidenceUnavailable,
        evidence_execute,
        read_resource_marked_traces,
        read_trace_evidence,
        recording_resource_marks,
        spans_may_link_a_call,
        trace_evidence_key,
    )

    span = span or {}
    key = trace_evidence_key(project_id, trace_id)
    starts = spans_may_link_a_call(
        organization,
        [
            (
                _span_field(span, "span_attributes"),
                _span_field(span, "metadata"),
                recording_resource_marks(_span_field(span, "resource_attributes")),
            )
        ],
        memo,
    )
    # Started after the Postgres lookup above; the probe and the read share it.
    wall = deadline or ReadDeadline.start(TRACE_SPAN_EVIDENCE_WALL_MS)
    run = execute or evidence_execute
    try:
        if not starts and key not in read_resource_marked_traces(
            [key], execute=run, deadline=wall
        ):
            return TraceSpanEvidence()
        evidence = read_trace_evidence([key], execute=run, deadline=wall)
    except TraceEvidenceUnavailable as exc:
        raise TraceSpansUnavailable("span_limit_exceeded") from exc
    if key in evidence.strict:
        return TraceSpanEvidence(strict=True)
    if key not in evidence.elements:
        # The read decided nothing of the trace: no verdict is reached.
        raise TraceSpansUnavailable("span_limit_exceeded")
    return TraceSpanEvidence(elements=tuple(evidence.elements[key]))


def trace_spans_for_run(
    trace_id,
    project_id,
    organization,
    *,
    span=None,
    memo=None,
    deadline: ReadDeadline | None = None,
) -> TraceSpanEvidence:
    """What decides the recordings of a span of a trace, for ``span_for_run``
    (``read_trace_spans``, with ``deadline``: it raises
    ``TraceSpansUnavailable`` only where the probe or the evidence read fails
    or runs out of time, or the read finds no row of the trace). Nothing
    where the trace or its project is not known.
    """
    if not trace_id or not project_id:
        return TraceSpanEvidence()
    return read_trace_spans(
        None,
        trace_id,
        project_id,
        organization,
        span=span,
        memo=memo,
        deadline=deadline,
    )


def span_for_run(
    span: dict,
    organization,
    memo: dict | None = None,
    trace_spans: Iterable[Any] | TraceSpanEvidence = (),
    trace_metadata=None,
    span_resource=None,
    span_evidence: TraceSpanEvidence | None = None,
) -> dict:
    """``span`` as served where its run keeps no recordings.

    ``span_resource`` holds the mark and run fields of the span's resource
    attributes (``recording_resource_marks``), read by the gate and never
    served. ``span_evidence``, given with the spans of a trace read whole
    (``trace_spans``) that holds stored rows not served (superseded or
    deleted versions), is what the evidence read found in every row of it,
    and decides the span as ``TraceSpanEvidence`` given as ``trace_spans``
    does.

    A span linked to a simulation call of ``organization`` whose run keeps no
    recordings is returned without them (``without_span_recordings``), the
    linked call's own recording URLs included. The link is read as every
    tracer read path reads it (``span_call_links``). ``trace_spans`` decides
    its trace: the spans of the trace, each with ``span_attributes`` and
    ``metadata`` (a caller that read the trace whole), or what the evidence
    read found in every row of it (``TraceSpanEvidence``,
    ``trace_spans_for_run``). Where any of them is so linked, the span is
    returned without them too, as the trace detail serves every span of the
    trace, with the recording URLs of every span of the trace read left out
    as well. So is a span whose trace is so linked by ``trace_metadata``,
    the metadata of its Postgres trace row (``trace_row_metadata``), as the
    trace detail reads it. A span that names a call id that names no call of
    ``organization`` (or whose trace does) is returned without them too: the
    link cannot be checked, and the call's own recording URLs cannot be read
    (``linked_call_recording_urls`` answers ``EVERY_URL_KEYS`` for it, which
    ``without_span_recordings`` honours), as is a span that names a call
    where ``organization`` is unknown (or whose trace does). A span whose
    trace the evidence read serves in strict mode, and, where
    ``organization`` is unknown, a span whose trace holds any evidence, are
    returned without them too. Every span returned without them is returned
    with no URL at all (``without_urls``), whether or not ``organization``
    is known and its links resolve. Any other span, one that names no call
    id at all included, is returned as it is.
    """
    from simulate.utils.recording_visibility import (
        EVERY_URL_KEYS,
        recording_urls_in,
        without_urls,
    )

    evidence = TraceSpanEvidence()
    spans: list[Any] = []
    if isinstance(trace_spans, TraceSpanEvidence):
        evidence = trace_spans
    else:
        spans = list(trace_spans or ())
        if span_evidence is not None:
            evidence = span_evidence
    urls: set[str]
    if evidence.strict or (organization is None and evidence.elements):
        urls = set(EVERY_URL_KEYS)
    else:
        gate = _span_gate(
            span,
            organization,
            memo,
            spans,
            trace_metadata,
            span_evidence=evidence.elements,
            span_resource=span_resource,
        )
        if not gate.withholds_any:
            return span
        urls = set(gate.call_urls()) | recording_urls_in(trace_metadata)
        for other in spans:
            urls |= recording_urls_in(_span_field(other, "span_attributes"))
            urls |= recording_urls_in(_span_field(other, "metadata"))
    served = without_urls(without_span_recordings(span, urls))
    # A dict is always read back as a dict; anything else is served empty.
    return served if isinstance(served, dict) else {}


def span_attributes_for_run(
    span_attributes,
    organization,
    memo: dict | None = None,
    metadata=None,
    span_resource=None,
):
    """A span's attributes as served where its run keeps no recordings.

    ``span_resource`` holds the mark and run fields of the span's resource
    attributes (``recording_resource_marks``), read by the gate and never
    served.

    The attributes of a span linked to a simulation call of ``organization``
    whose run keeps no recordings are returned without them, the linked
    call's own recording URLs included, and with no URL at all
    (``without_urls``), whether or not ``organization`` is known and its
    links resolve, as ``span_for_run`` serves a span; any other span's are
    returned as they are. The link is read from the attributes and from
    ``metadata``, the span's metadata column, as every tracer read path
    reads it (``span_call_links``). With a ``memo`` already primed for the
    span's links (``_RunRecordingGate.prime``), nothing more is asked.
    """
    from simulate.utils.recording_visibility import without_urls
    from tracer.services.simulation_recordings import PageRecordingGate

    if not isinstance(span_attributes, dict):
        return span_attributes
    gate = PageRecordingGate(
        organization,
        [span_attributes],
        span_metadata=[metadata],
        span_resources=[span_resource],
        memo=memo,
    )
    if not gate.withholds(span_attributes, metadata=metadata):
        return span_attributes
    return without_urls(gate.attributes(span_attributes, metadata=metadata))


def trace_context_for_run(
    trace_context: dict,
    spans,
    organization,
    memo: dict | None = None,
    *,
    span_evidence: TraceSpanEvidence | None = None,
) -> dict:
    """A trace context as served where its run keeps no recordings.

    ``spans`` are the trace's spans, each with ``span_attributes`` and
    ``metadata``. ``span_evidence`` holds what the evidence read found across
    every stored physical row of the trace (superseded and deleted versions
    included), and decides the trace alongside ``spans`` and the trace row's
    own ``metadata``. Where any of them is linked to a simulation call of
    ``organization`` whose run keeps no recordings (or names a call id that
    names no call there, or a call where ``organization`` is unknown), or
    where the evidence read serves the trace in strict mode (or finds any
    evidence with an unknown ``organization``), the trace's metadata, input,
    output and every other value are served without the recording URLs of its
    spans and of the linked calls themselves, and with no URL at all
    (``withhold_every_url``). Any other trace context is returned as it is.
    Asked once for the trace. Changes ``trace_context`` in place and returns
    it.
    """
    from simulate.utils.recording_visibility import (
        EVERY_URL_KEYS,
        recording_urls_in,
        withhold_every_url,
        withhold_span_payload,
    )
    from tracer.services.simulation_recordings import PageRecordingGate

    evidence = span_evidence if span_evidence is not None else TraceSpanEvidence()
    spans = list(spans or ())
    attributes = [getattr(span, "span_attributes", None) for span in spans]
    metadata = [getattr(span, "metadata", None) for span in spans]
    resources = [_span_resource_marks(span) for span in spans]
    # The trace row's own metadata may link the call too, as the trace
    # detail reads it: one more row with no attributes.
    attributes.append({})
    metadata.append(trace_context.get("metadata"))
    resources.append(None)
    urls: set[str]
    if evidence.strict or (organization is None and evidence.elements):
        urls = set(EVERY_URL_KEYS)
    else:
        gate = PageRecordingGate(
            organization,
            attributes,
            span_metadata=metadata,
            span_resources=resources,
            span_evidence=evidence.elements,
            memo=memo,
        )
        if not gate.withholds_any:
            return trace_context
        urls = set(gate.call_urls()) | recording_urls_in(trace_context)
        for span_attributes in attributes:
            urls |= recording_urls_in(span_attributes)
        for span_metadata in metadata:
            urls |= recording_urls_in(span_metadata)
    withhold_span_payload(trace_context, urls=urls)
    withhold_every_url(trace_context)
    return trace_context


def read_trace_context_evidence(
    trace_id,
    project_id,
    organization,
    *,
    spans=(),
    trace_metadata=None,
    memo: dict | None = None,
    execute: EvidenceExecute | None = None,
    deadline: ReadDeadline | None = None,
) -> TraceSpanEvidence:
    """What decides the recordings of a trace context across every stored row.

    Reads every physical row of ``(project_id, trace_id)``, superseded and
    deleted versions included, with ``simulation_recordings.read_trace_evidence``
    under ``deadline`` (else ``TRACE_SPAN_EVIDENCE_WALL_MS``) with ``execute``
    (else ``evidence_execute``). Runs where any served span or
    ``trace_metadata`` names a call or a simulation mark, or where
    ``organization`` has any simulation call or is unknown
    (``spans_may_link_a_call``), or where a physical row of the trace carries
    a resource mark (``read_resource_marked_traces``).

    Raises ``TraceSpansUnavailable`` when the probe or the evidence read fails
    or runs out of time, or when the read finds no physical row of the trace.
    """
    if not trace_id or not project_id:
        return TraceSpanEvidence()
    from tracer.services.clickhouse.read_budget import (
        ReadDeadline,
        ReadDeadlineExceeded,
    )
    from tracer.services.simulation_recordings import (
        TraceEvidenceUnavailable,
        evidence_execute,
        read_resource_marked_traces,
        read_trace_evidence,
        spans_may_link_a_call,
        trace_evidence_key,
    )

    span_list = list(spans or ())
    triples = [
        (
            _span_field(span, "span_attributes"),
            _span_field(span, "metadata"),
            _span_resource_marks(span),
        )
        for span in span_list
    ]
    if trace_metadata is not None:
        triples.append(({}, trace_metadata, None))
    key = trace_evidence_key(project_id, trace_id)
    starts = spans_may_link_a_call(organization, triples, memo)
    wall = deadline or ReadDeadline.start(TRACE_SPAN_EVIDENCE_WALL_MS)
    run = execute or evidence_execute
    try:
        if not starts and key not in read_resource_marked_traces(
            [key], execute=run, deadline=wall
        ):
            return TraceSpanEvidence()
        evidence = read_trace_evidence([key], execute=run, deadline=wall, memo=memo)
    except (TraceEvidenceUnavailable, ReadDeadlineExceeded) as exc:
        raise TraceSpansUnavailable("span_limit_exceeded") from exc
    if key in evidence.strict:
        return TraceSpanEvidence(strict=True)
    if key not in evidence.elements:
        raise TraceSpansUnavailable("span_limit_exceeded")
    return TraceSpanEvidence(elements=evidence.elements[key])


class _RunRecordingGate:
    """``span_attributes_for_run`` for one read, batched by trace.

    Called with a span's attributes and its metadata column as the mapping
    walker reads them, so a span linked in its metadata only is gated as
    the span list and detail gate it. Before the walker reads the spans of
    a trace it hands them all to ``prime``, with their metadata, so their
    links, provider ids, levels and call URLs are asked at once for the
    trace (``PageRecordingGate`` on a shared memo), not once per call; each
    span read after that asks nothing more.

    A trace is gated as a whole, as the trace detail gates it: where any span
    primed with its trace id links a withheld call, every span of that trace
    is read without recordings, one that links no call itself (a child span
    holding a copy of the call's audio) included, with the recording URLs of
    every span of the trace and the linked calls' own left out, and with no
    URL at all (``without_urls``), whether or not the organization is known
    and the links resolve. A span read on its own is served as
    ``span_attributes_for_run`` serves it, with no URL at all too where
    withheld.

    A trace primed with its project is decided by every stored row of it as
    well, superseded and deleted versions included, and by the trace row's
    own metadata (``read_trace_context_evidence``), as the trace id path
    decides its trace context: a link, a mark or a call id naming no call
    held only in a row not served withholds the trace's spans, and a trace
    served in strict mode (or holding any evidence where the organization is
    unknown) is read with no URL at all. The evidence reads of one block
    share one deadline (``TRACE_SPAN_EVIDENCE_WALL_MS``). A read that fails
    raises ``TraceSpansUnavailable``, so nothing is handed over.

    The trace row's own input, output and metadata are served as they are.
    """

    def __init__(self, organization):
        self._organization = organization
        self._memo: dict = {}
        # Trace id -> the recording URLs (keys) its spans are read without,
        # for each primed trace that links a withheld call.
        self._withheld_traces: dict[str, frozenset] = {}
        # One wall for every evidence read of the block, started lazily.
        self._deadline: ReadDeadline | None = None

    def _evidence_deadline(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline

        if self._deadline is None:
            self._deadline = ReadDeadline.start(TRACE_SPAN_EVIDENCE_WALL_MS)
        return self._deadline

    def prime(
        self,
        span_attributes,
        span_metadata=None,
        trace_ids=None,
        span_resources=None,
        *,
        trace=None,
    ) -> None:
        """Ask the links of ``span_attributes`` at once. ``span_resources``
        are the trimmed resource marks (``recording_resource_marks``) of each
        row, in the same order, read by the gate and never served.
        ``trace``, the trace row the spans were read for, names the project
        of its trace for the evidence read of every stored row of it, and
        its metadata decides the trace too.

        Raises ``TraceSpansUnavailable`` where the evidence read of a trace
        fails, runs out of time, or finds no stored row of it."""
        from simulate.utils.recording_visibility import (
            EVERY_URL_KEYS,
            recording_urls_in,
        )
        from tracer.services.simulation_recordings import PageRecordingGate

        rows = list(span_attributes or ())
        if not rows:
            return
        metadata = list(span_metadata or ())
        resources = list(span_resources or ())
        gate = PageRecordingGate(
            self._organization,
            rows,
            span_metadata=metadata,
            span_resources=resources,
            memo=self._memo,
        )
        # The call URLs of the trace's withheld calls, into the memo too.
        gate.call_urls()
        by_trace: dict[str, list[int]] = {}
        for index, trace_id in enumerate(list(trace_ids or ())[: len(rows)]):
            if trace_id not in (None, ""):
                by_trace.setdefault(str(trace_id), []).append(index)
        trace_key_of_row = str(getattr(trace, "id", "")) if trace is not None else None
        for trace_key, indexes in by_trace.items():
            trace_rows = [rows[index] for index in indexes]
            trace_metadata_list = [
                metadata[index] if index < len(metadata) else None for index in indexes
            ]
            trace_resources = [
                resources[index] if index < len(resources) else None
                for index in indexes
            ]
            trace_row_metadata = None
            evidence = TraceSpanEvidence()
            if trace_key == trace_key_of_row:
                trace_row_metadata = getattr(trace, "metadata", None)
                evidence = read_trace_context_evidence(
                    trace_key,
                    getattr(trace, "project_id", None),
                    self._organization,
                    spans=[
                        {
                            "span_attributes": attributes,
                            "metadata": span_meta,
                            "resource_marks": marks,
                        }
                        for attributes, span_meta, marks in zip(
                            trace_rows,
                            trace_metadata_list,
                            trace_resources,
                            strict=True,
                        )
                    ],
                    trace_metadata=trace_row_metadata,
                    memo=self._memo,
                    deadline=self._evidence_deadline(),
                )
            if evidence.strict or (self._organization is None and evidence.elements):
                self._withheld_traces[trace_key] = frozenset(EVERY_URL_KEYS)
                continue
            gate_rows = list(trace_rows)
            gate_metadata = list(trace_metadata_list)
            gate_resources = list(trace_resources)
            if trace_row_metadata is not None:
                # The trace row's own metadata, as the trace detail reads it:
                # one more row with no attributes.
                gate_rows.append({})
                gate_metadata.append(trace_row_metadata)
                gate_resources.append(None)
            # Asked of the memo only where nothing more is read: every span
            # link was asked above.
            trace_gate = (
                gate
                if len(indexes) == len(rows)
                and trace_row_metadata is None
                and not evidence.elements
                else PageRecordingGate(
                    self._organization,
                    gate_rows,
                    span_metadata=gate_metadata,
                    span_resources=gate_resources,
                    span_evidence=evidence.elements,
                    memo=self._memo,
                )
            )
            if not trace_gate.withholds_any:
                continue
            urls = set(trace_gate.call_urls()) | recording_urls_in(trace_row_metadata)
            for index in indexes:
                urls |= recording_urls_in(rows[index])
                if index < len(metadata):
                    urls |= recording_urls_in(metadata[index])
            self._withheld_traces[trace_key] = frozenset(urls)

    def __call__(
        self, span_attributes, metadata=None, trace_id=None, span_resource=None
    ):
        from simulate.utils.recording_visibility import (
            recording_urls_in,
            without_recordings,
            without_urls,
        )

        urls = (
            self._withheld_traces.get(str(trace_id))
            if trace_id not in (None, "")
            else None
        )
        if urls is None or not isinstance(span_attributes, dict):
            return span_attributes_for_run(
                span_attributes,
                self._organization,
                self._memo,
                metadata=metadata,
                span_resource=span_resource,
            )
        served = without_recordings(
            span_attributes, urls | recording_urls_in(span_attributes)
        )
        # Every withheld span with no URL at all, as ``span_for_run`` serves
        # the span id path's span, whatever the organization.
        return without_urls(served)


@contextmanager
def span_recordings_withheld(organization):
    """Within the block, spans that mapping paths resolve against are read as
    ``span_attributes_for_run`` serves them, for ``organization``.

    For a read path that hands the resolved values over, such as the eval
    playground's session mapping. The spans of each trace are asked at once
    (``_RunRecordingGate.prime``), and every span of a trace any of whose
    spans, stored rows or trace row metadata links a withheld call is read
    without recordings; a failed evidence read raises
    ``TraceSpansUnavailable`` out of the block. The session's
    trace list (``_session_traces_memo``) and each trace's spans
    (``_trace_span_memo``) are read once for the block, however many mapping
    paths walk them. The gate and both memos are reset when the block exits,
    so eval task resolution elsewhere on the same worker is never affected.
    """
    from tracer.utils.eval import (
        _session_traces_memo,
        _span_attributes_gate,
        _trace_span_memo,
    )

    token = _span_attributes_gate.set(_RunRecordingGate(organization))
    # Memos of its own: the spans read into them are primed for this block's
    # gate, and nothing read here outlives the block.
    memo_token = _trace_span_memo.set({})
    session_token = _session_traces_memo.set({})
    try:
        yield
    finally:
        _session_traces_memo.reset(session_token)
        _trace_span_memo.reset(memo_token)
        _span_attributes_gate.reset(token)


def _trace_rows_metadata(trace_keys: Iterable[TraceKey]) -> dict[TraceKey, Any]:
    """The metadata of the Postgres trace rows for ``trace_keys``, read in one
    query, as ``trace_row_metadata`` reads each: ``None`` where a trace has no
    row in that project, where an id is not a UUID, and where the table is
    gone. A lookup that fails otherwise raises ``RecordingLookupUnavailable``.
    """
    import uuid

    from django.db.utils import ProgrammingError

    from tracer.models.trace import Trace
    from tracer.services.simulation_recordings import recording_lookups

    wanted: dict[TraceKey, tuple[uuid.UUID, uuid.UUID]] = {}
    result: dict[TraceKey, Any] = {}
    for key in trace_keys:
        try:
            wanted[key] = (uuid.UUID(key[0]), uuid.UUID(key[1]))
        except (TypeError, ValueError):
            result[key] = None
    if not wanted:
        return result
    found: dict[tuple[str, str], Any] = {}
    rows = Trace.no_workspace_objects.filter(
        id__in={trace_id for _, trace_id in wanted.values()},
        project_id__in={project_id for project_id, _ in wanted.values()},
    ).values_list("project_id", "id", "metadata")
    with recording_lookups():
        try:
            for project_id, trace_id, metadata in rows:
                found[(str(project_id), str(trace_id))] = metadata
        except ProgrammingError:
            found = {}
    for key, (project_uuid, trace_uuid) in wanted.items():
        result[key] = found.get((str(project_uuid), str(trace_uuid)))
    return result


def session_context_for_run(
    session_context: dict,
    organization: Any,
    memo: dict | None = None,
    *,
    execute: EvidenceExecute | None = None,
    deadline: ReadDeadline | None = None,
) -> dict:
    """A session context as served where any of its traces keeps no recordings.

    Each trace listed in ``session_context["traces"]`` is decided by every
    physical row of it (superseded and deleted versions included, read once
    with ``read_trace_evidence`` under ``deadline``, else
    ``TRACE_SPAN_EVIDENCE_WALL_MS``) and by the metadata of its Postgres trace
    row (``_trace_rows_metadata``). A trace whose run keeps no recordings,
    whose link names no call of ``organization``, whose evidence read runs in
    strict mode (over the bounds, a cap overrun, overflow, or no row in the
    trace store), or that carries any evidence when ``organization`` is
    unknown is served in strict mode (``strict_mode_payload``), so its trace
    ``name`` and each of its spans' ``name`` carry no URL at all while every
    non-URL field stays intact. When any listed trace is served in strict
    mode, the session's own ``name`` is passed through ``strict_mode_value``
    too. Any other trace is left as stored.

    A read or lookup failure raises (``TraceEvidenceUnavailable`` or
    ``RecordingLookupUnavailable``) so callers hand over no session context at
    all. Changes ``session_context`` in place and returns it.
    """
    from tracer.services import simulation_recordings
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.simulation_recordings import (
        TracePageRecordingGate,
        read_trace_evidence,
        strict_mode_payload,
        strict_mode_value,
        trace_evidence_key,
    )

    raw_traces = session_context.get("traces") or ()
    traces = [trace for trace in raw_traces if isinstance(trace, dict)]
    if not traces:
        return session_context
    session_project_id = session_context.get("project_id")
    keys: list[TraceKey | None] = []
    for trace in traces:
        trace_project = (
            trace.get("project_id") or trace.get("project") or session_project_id
        )
        trace_id = trace.get("id")
        keys.append(
            trace_evidence_key(trace_project, trace_id)
            if trace_project and trace_id
            else None
        )
    trace_keys = list(dict.fromkeys(key for key in keys if key is not None))
    if not trace_keys:
        return session_context
    trace_rows_meta = _trace_rows_metadata(trace_keys)
    metadata = [trace_rows_meta.get(key) if key is not None else None for key in keys]
    # One attributes object per trace row: TracePageRecordingGate indexes each
    # row's metadata links by the attributes object's identity.
    attributes: list[dict[str, Any]] = [{} for _ in traces]
    run_memo: dict = {} if memo is None else memo
    evidence = read_trace_evidence(
        trace_keys,
        execute=execute or simulation_recordings.evidence_execute,
        deadline=deadline or ReadDeadline.start(TRACE_SPAN_EVIDENCE_WALL_MS),
        missing="strict",
        memo=run_memo,
    )
    gate = TracePageRecordingGate(
        organization,
        attributes,
        keys,
        span_metadata=metadata,
        evidence=evidence,
        memo=run_memo,
    )
    any_strict = False
    for trace, key in zip(traces, keys, strict=True):
        if key is not None and gate.withholds_trace(key):
            strict_mode_payload(trace)
            any_strict = True
    if any_strict and isinstance(session_context.get("name"), str):
        session_context["name"] = strict_mode_value(session_context["name"])
    return session_context
