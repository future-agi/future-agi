"""Pure span/voice eval context; shared by ID resolution and exact GET payloads."""

import json
from contextlib import contextmanager


def resolve_span_context_media(span_context: dict, project_id) -> dict:
    """``span_context`` with offloaded media tokens replaced by data URIs, so
    the evaluator receives the media itself; scoped to the span's project."""
    from tracer.utils.media_offload import resolve_media

    return resolve_media(span_context, project_id)


def build_span_context(span) -> dict:
    """Build a span_context dict from an ObservationSpan row.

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


def _span_gate(
    span: dict, organization, memo: dict | None, trace_spans=(), trace_metadata=None
):
    """The recording gate of one span (or span context), as every tracer
    read path builds it: its links read by the shared resolver, its metadata
    and lifted provider call id included, the links of ``trace_spans``, the
    spans of its trace, with theirs, and the link ``trace_metadata``, the
    metadata of its trace's Postgres trace row (``trace_row_metadata``),
    holds, as the trace detail reads it: one more row with no attributes."""
    from tracer.services.simulation_recordings import PageRecordingGate

    attributes = [
        span.get("span_attributes"),
        *(_span_field(other, "span_attributes") for other in trace_spans),
    ]
    metadata = [
        span.get("metadata"),
        *(_span_field(other, "metadata") for other in trace_spans),
    ]
    if trace_metadata is not None:
        attributes.append({})
        metadata.append(trace_metadata)
    return PageRecordingGate(
        organization,
        attributes,
        provider_call_ids=(span.get("provider_call_id"),),
        span_metadata=metadata,
        memo=memo,
    )


class TraceSpansUnavailable(RuntimeError):
    """The spans of a trace could not be read whole within the bound."""


def read_trace_spans(
    reader, trace_id, project_id, organization, *, span=None, memo=None
) -> list[dict]:
    """The spans of a trace in ``project_id``, as ``span_for_run`` reads them
    for their links: each with its ``span_attributes`` and its ``metadata``
    (JSON text), read once with the link-bearing columns only
    (``simulation_recordings.TRACE_LINK_COLUMNS``, attributes_extra included,
    so a link held only there is read too; not the input and output columns,
    and not hydrated from the trajectory store).

    Bounded as the trace detail is (``trace_detail_reads._MAX_PHYSICAL_SPANS``,
    1000 spans): at most one span more than that is read. A trace with more
    was not read whole, nor was one the read found no span of, and a span
    not read may link a call: it raises ``TraceSpansUnavailable`` where
    ``span`` (the span served) or a span read names a call or a simulation
    mark, or else where ``organization`` has any simulation call, or is
    unknown (``spans_may_link_a_call``, its one query kept in ``memo``). A
    provider call id alone, the span's lifted ``provider_call_id`` included,
    raises only in the latter case. Elsewhere no span of the trace can link
    a call of the organization, and the spans read (none, for an empty
    read) are returned.
    """
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.services.clickhouse.v2.span_selectors import merged_row_span_attributes
    from tracer.services.simulation_recordings import (
        TRACE_LINK_COLUMNS,
        spans_may_link_a_call,
    )

    # Read when called, so the bound is the trace detail's own.
    bound = trace_detail_reads._MAX_PHYSICAL_SPANS
    rows = reader.trace_spans(
        [str(trace_id)],
        project_id=str(project_id),
        columns=list(TRACE_LINK_COLUMNS),
        per_trace_limit=bound + 1,
    )
    spans = [
        {
            "span_attributes": merged_row_span_attributes(row),
            "metadata": row.get("metadata"),
        }
        for row in rows
    ]
    # A read that found no span, not even the span served, is not whole.
    if spans and len(spans) <= bound:
        return spans
    span = span or {}
    pairs = [
        (_span_field(span, "span_attributes"), _span_field(span, "metadata")),
        *((other["span_attributes"], other["metadata"]) for other in spans),
    ]
    if spans_may_link_a_call(organization, pairs, memo):
        raise TraceSpansUnavailable("span_limit_exceeded")
    return spans


def trace_spans_for_run(
    trace_id, project_id, organization, *, span=None, memo=None
) -> list[dict]:
    """The spans of a trace, as ``span_for_run`` reads them for their links.

    Each with its ``span_attributes`` and ``metadata``, read once from the
    trace store in ``project_id`` with the link-bearing columns only
    (``read_trace_spans``: a trace of more than 1000 spans, or one the read
    finds no span of, raises ``TraceSpansUnavailable`` only where ``span``
    or a span read names a call or a simulation mark, or ``organization``
    has any simulation call, or is unknown).
    Empty where the trace or its project is not known.
    """
    from tracer.services.clickhouse.v2 import get_reader

    if not trace_id or not project_id:
        return []
    with get_reader() as reader:
        return read_trace_spans(
            reader, trace_id, project_id, organization, span=span, memo=memo
        )


def span_for_run(
    span: dict,
    organization,
    memo: dict | None = None,
    trace_spans=(),
    trace_metadata=None,
) -> dict:
    """``span`` as served where its run keeps no recordings.

    A span linked to a simulation call of ``organization`` whose run keeps no
    recordings is returned without them (``without_span_recordings``), the
    linked call's own recording URLs included. The link is read as every
    tracer read path reads it (``span_call_links``). ``trace_spans`` are the
    spans of its trace, each with ``span_attributes`` and ``metadata``
    (``trace_spans_for_run``): where any of them is so linked, the span is
    returned without them too, as the trace detail serves every span of the
    trace, with the recording URLs of every span of the trace left out as
    well. So is a span whose trace is so linked by ``trace_metadata``, the
    metadata of its Postgres trace row (``trace_row_metadata``), as the
    trace detail reads it. A span that names a call id that names no call of
    ``organization`` (or whose trace does) is returned without them too: the
    link cannot be checked, and the call's own recording URLs cannot be read
    (``linked_call_recording_urls`` answers ``EVERY_URL_KEYS`` for it, which
    ``without_span_recordings`` honours), as is a span that names a call
    where ``organization`` is unknown (or whose trace does). Every span
    returned without them is returned with no URL at all (``without_urls``),
    whether or not ``organization`` is known and its links resolve. Any
    other span, one that names no call id at all included, is returned as it
    is.
    """
    from simulate.utils.recording_visibility import recording_urls_in, without_urls

    trace_spans = list(trace_spans or ())
    gate = _span_gate(span, organization, memo, trace_spans, trace_metadata)
    if not gate.withholds_any:
        return span
    urls = set(gate.call_urls()) | recording_urls_in(trace_metadata)
    for other in trace_spans:
        urls |= recording_urls_in(_span_field(other, "span_attributes"))
        urls |= recording_urls_in(_span_field(other, "metadata"))
    served = without_urls(without_span_recordings(span, urls))
    # A dict is always read back as a dict; anything else is served empty.
    return served if isinstance(served, dict) else {}


def span_attributes_for_run(
    span_attributes, organization, memo: dict | None = None, metadata=None
):
    """A span's attributes as served where its run keeps no recordings.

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
        organization, [span_attributes], span_metadata=[metadata], memo=memo
    )
    if not gate.withholds(span_attributes, metadata=metadata):
        return span_attributes
    return without_urls(gate.attributes(span_attributes, metadata=metadata))


def trace_context_for_run(
    trace_context: dict, spans, organization, memo: dict | None = None
) -> dict:
    """A trace context as served where its run keeps no recordings.

    ``spans`` are the trace's spans, each with ``span_attributes`` and
    ``metadata``. Where any of them, or the trace context's own
    ``metadata`` (its trace row's, as the trace detail reads it), is linked
    to a simulation call of ``organization`` whose run keeps no recordings
    (or names a call id that names no call there, or a call where
    ``organization`` is unknown), the trace's metadata, input, output and
    every other value are served without the recording URLs of its spans
    and of the linked calls themselves, and with no URL at all
    (``withhold_every_url``), whether or not ``organization`` is known and
    the links resolve, as the shared trace link serves its header. Any
    other trace context is returned as it is. Asked once for the trace.
    Changes ``trace_context`` in place and returns it.
    """
    from simulate.utils.recording_visibility import (
        recording_urls_in,
        withhold_every_url,
        withhold_span_payload,
    )
    from tracer.services.simulation_recordings import PageRecordingGate

    spans = list(spans or ())
    attributes = [getattr(span, "span_attributes", None) for span in spans]
    metadata = [getattr(span, "metadata", None) for span in spans]
    # The trace row's own metadata may link the call too, as the trace
    # detail reads it: one more row with no attributes.
    attributes.append({})
    metadata.append(trace_context.get("metadata"))
    gate = PageRecordingGate(
        organization, attributes, span_metadata=metadata, memo=memo
    )
    if not gate.withholds_any:
        return trace_context
    urls = set(gate.call_urls()) | recording_urls_in(trace_context)
    for span_attributes in attributes:
        urls |= recording_urls_in(span_attributes)
    withhold_span_payload(trace_context, urls=urls)
    withhold_every_url(trace_context)
    return trace_context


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

    Unlike the span id path (``span_for_run``), this gate decides from the
    spans only: a link held only in the trace row's own metadata is not read,
    and the trace row's own input, output and metadata are served as they
    are.
    """

    def __init__(self, organization):
        self._organization = organization
        self._memo: dict = {}
        # Trace id -> the recording URLs (keys) its spans are read without,
        # for each primed trace that links a withheld call.
        self._withheld_traces: dict[str, frozenset] = {}

    def prime(self, span_attributes, span_metadata=None, trace_ids=None) -> None:
        from simulate.utils.recording_visibility import recording_urls_in
        from tracer.services.simulation_recordings import PageRecordingGate

        rows = list(span_attributes or ())
        if not rows:
            return
        metadata = list(span_metadata or ())
        gate = PageRecordingGate(
            self._organization, rows, span_metadata=metadata, memo=self._memo
        )
        # The call URLs of the trace's withheld calls, into the memo too.
        gate.call_urls()
        by_trace: dict[str, list[int]] = {}
        for index, trace_id in enumerate(list(trace_ids or ())[: len(rows)]):
            if trace_id not in (None, ""):
                by_trace.setdefault(str(trace_id), []).append(index)
        for trace_key, indexes in by_trace.items():
            trace_rows = [rows[index] for index in indexes]
            # Asked of the memo only: every link was asked above.
            trace_gate = (
                gate
                if len(indexes) == len(rows)
                else PageRecordingGate(
                    self._organization,
                    trace_rows,
                    span_metadata=[
                        metadata[index] if index < len(metadata) else None
                        for index in indexes
                    ],
                    memo=self._memo,
                )
            )
            if not trace_gate.withholds_any:
                continue
            urls = set(trace_gate.call_urls())
            for index in indexes:
                urls |= recording_urls_in(rows[index])
                if index < len(metadata):
                    urls |= recording_urls_in(metadata[index])
            self._withheld_traces[trace_key] = frozenset(urls)

    def __call__(self, span_attributes, metadata=None, trace_id=None):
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
                span_attributes, self._organization, self._memo, metadata=metadata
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
    spans links a withheld call is read without recordings. The session's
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
