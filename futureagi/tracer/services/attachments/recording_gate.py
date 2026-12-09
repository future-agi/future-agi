"""The simulation recording gate on attachment reads.

The trace and voice views serve a trace without recordings where a span of
it, or the metadata of its Postgres trace row, links a simulation call whose
run keeps no recordings (``tracer.services.simulation_recordings``). The
attachment reads serve nothing of such a trace either: no occurrence, no
recording preview, no manifest, no playback grant and no byte. An attachment
is withheld with every trace that holds an occurrence of it, deleted ones
included, so a copy linked to another trace is withheld with the original.

Each trace is decided as the trace detail decides it, by every link it holds:
one row per trace, with the metadata of its Postgres trace row
(``trace_row_metadata``); every span of the traces, read in one statement
(``trace_link_spans``) whatever the organization holds, as the trace detail
reads every span of the trace it serves; and one ``TracePageRecordingGate``
over them, which withholds a trace where any of its spans or its row is
withheld (``PageRecordingGate.withholds``), a span whose call id names no
call of the organization included. A trace is decided once per request.
Where the gate cannot decide (a lookup or a read that fails or runs out of
time, or more traces than one decision reads), the trace is withheld.
"""

import structlog

logger = structlog.get_logger(__name__)

# The trace store read of the spans of the traces decided at once: the
# statement's server-side execution cap.
TRACE_SPANS_TIMEOUT_MS = 5000
# The traces one decision reads. Past it, the traces are withheld.
MAX_GATED_TRACES = 50
# The (attachment, trace) pairs read for the attachments of one batch of
# occurrence rows. Past it, every attachment of the batch is withheld.
MAX_ATTACHMENT_TRACES = 1000


def read_trace_spans(sql, params, statement_settings):
    """Run one statement of ``trace_link_spans`` on the trace store."""
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    result = V2AnalyticsQueryService().execute_ch_query(
        sql,
        params,
        timeout_ms=TRACE_SPANS_TIMEOUT_MS,
        settings=dict(statement_settings or {}),
        server_execution_cap_ms=TRACE_SPANS_TIMEOUT_MS,
    )
    return result.data or []


def withheld_traces(organization_id, project_id, trace_ids, memo=None) -> set:
    """Of ``trace_ids``, traces of one project, those the trace and voice
    views serve without recordings, as ``_key_text`` reads them.

    Decided as the trace detail decides each trace, by every span of it and
    the metadata of its Postgres trace row, read whatever the organization
    holds, through ``TracePageRecordingGate``: a trace any span or row of
    which links a withheld call, or names a call id that names no call of
    the organization, is withheld. A trace the read finds no span of was not
    read whole and is withheld where a call may be linked. ``memo`` answers
    the lookups already asked. A lookup or a read that fails raises.
    """
    from tracer.services.simulation_recordings import (
        TracePageRecordingGate,
        _key_text,
        trace_link_spans,
        trace_row_metadata,
    )

    memo = {} if memo is None else memo
    project = _key_text(project_id)
    traces = list(dict.fromkeys(_key_text(trace_id) for trace_id in trace_ids))
    if not traces:
        return set()
    keys = [(project, trace) for trace in traces]
    metadata = [trace_row_metadata(trace, project) for trace in traces]
    # One attributes object per row: the gate keeps each row's links, those
    # of its metadata included, by the object's identity.
    attributes: list[dict] = [{} for _ in traces]
    # Every span is read, whether or not the organization has a call: a
    # span's call id that names no call of it is withheld, as the trace
    # detail withholds it.
    read = {
        (_key_text(read_project), _key_text(read_trace)): spans
        for (read_project, read_trace), spans in trace_link_spans(
            keys, read_trace_spans
        ).items()
    }
    # A trace the read found no span of is left out, so the gate takes it
    # for one not read whole.
    trace_spans = {key: read[key] for key in keys if read.get(key)}
    gate = TracePageRecordingGate(
        organization_id,
        attributes,
        keys,
        span_metadata=metadata,
        trace_spans=trace_spans,
        memo=memo,
    )
    return {
        trace
        for key, trace in zip(keys, traces, strict=True)
        if gate.withholds_trace(key)
    }


class RecordingGatedAuthority:
    """A read authority that withholds what the recording gate withholds.

    ``source`` answers as the wrapped ``authority`` does, and ``None`` where
    the parent's trace is withheld; the gate is asked only for a parent the
    wrapped authority authorizes. ``withheld_attachments`` answers, for
    occurrence rows already read, the attachments a withheld trace holds.
    Each trace is decided once for the life of the object, one request, so
    the media gateway's checks around each chunk ask the gate nothing more.
    """

    def __init__(self, authority, *, decisions=None, memo=None):
        self.authority = authority
        self._decisions = {} if decisions is None else decisions
        self._memo = {} if memo is None else memo

    def over(self, authority):
        """The same gate over ``authority``, its decisions shared."""
        return RecordingGatedAuthority(
            authority, decisions=self._decisions, memo=self._memo
        )

    def session_is_live(self, viewer):
        return self.authority.session_is_live(viewer)

    def source(self, viewer, scope, parent):
        state = self.authority.source(viewer, scope, parent)
        if state is None or self._withholds(scope, (parent.trace_id,)):
            return None
        return state

    def withheld_attachments(self, scope, rows) -> set:
        """Of the attachments of ``rows``, occurrences of ``scope``, those
        an occurrence of which, deleted ones included, is on a withheld
        trace. One query for their traces, and one decision for those not
        yet decided."""
        from tracer.models.attachment import AttachmentOccurrence

        rows = list(rows)
        traces: dict = {}
        for row in rows:
            traces.setdefault(row.attachment_id, set()).add(row.trace_id)
        if not traces:
            return set()
        pairs = list(
            AttachmentOccurrence.objects.filter(
                scope_id=scope.id, attachment_id__in=list(traces)
            )
            .values_list("attachment_id", "trace_id")
            .distinct()[: MAX_ATTACHMENT_TRACES + 1]
        )
        if len(pairs) > MAX_ATTACHMENT_TRACES:
            return set(traces)
        for attachment_id, trace_id in pairs:
            traces.setdefault(attachment_id, set()).add(trace_id)
        self._decide(scope, set().union(*traces.values()))
        return {
            attachment_id
            for attachment_id, held in traces.items()
            if self._withholds(scope, held)
        }

    def _withholds(self, scope, trace_ids) -> bool:
        return any(self._decisions[key] for key in self._decide(scope, trace_ids))

    def _decide(self, scope, trace_ids) -> set:
        """Decide each of ``trace_ids`` not yet decided, at once, and return
        their keys. A trace the gate cannot decide is withheld."""
        from tracer.services.simulation_recordings import _key_text

        project = _key_text(scope.project_id)
        keys = {(project, _key_text(trace_id)) for trace_id in trace_ids}
        undecided = sorted(key for key in keys if key not in self._decisions)
        if not undecided:
            return keys
        withheld: set | None = None
        if len(undecided) <= MAX_GATED_TRACES:
            try:
                withheld = withheld_traces(
                    getattr(scope, "organization_id", None),
                    project,
                    [trace for _, trace in undecided],
                    self._memo,
                )
            except Exception as exc:  # noqa: BLE001 - a gate with no verdict withholds
                logger.warning(
                    "attachment_recording_gate_unavailable",
                    error_type=type(exc).__name__,
                )
        for key in undecided:
            self._decisions[key] = not isinstance(withheld, set) or key[1] in withheld
        return keys
