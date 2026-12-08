"""Recording URLs of simulation calls on tracer read paths.

A span pulled from a voice provider is linked to its simulation call by the
``fi.simulator.call_execution_id`` span attribute
(``tracer.services.simulation_visibility.SIMULATION_MARK_KEY``), which
ingestion sets only from its organization-scoped lookup of the provider call.
Where the call's run keeps no recordings
(``simulate.services.harness_evals.recordings_kept``), a tracer read path
serves none of the span's recording URLs.

Every read path reads a span's link with the one resolver here
(``_ordered_call_links``): any spelling of the link in the span attributes,
its eval attributes, its raw provider log (as an object or as JSON text), its
metadata (the span's own column, or a ``metadata`` attribute) and its
processed provider log, each id as ``canonical_call_id`` reads it, and the
provider's call id (``span_provider_call_id``, the one reader of it). The
recording gate reads every link (``span_call_links``); a span is served
without recordings where any link it names is withheld, so one link that
names no call does not hide another that does. The first link of the same
read is ``voice_call_links``. The voice-call detail's simulation context
keeps its own lookup (``tracer.views.trace._simulation_context_for_voice_call``),
which serves no recording: the gate decides the recordings of that response.

A page builds one ``PageRecordingGate`` from the attributes (and metadata)
of all its rows: the provider ids are matched in the caller's organization
in one query, the linked ids are resolved there in one more, deleted calls
included, and the artifact levels of their run tests are asked at once, so a
page costs at most three queries however many rows it has (two without
provider ids), and none when no row is linked and none names a provider id.
Where a row is withheld, the linked calls' own recording URLs are read on
first use, two more queries for the page (``call_urls``), and left out of it
under any key. Which linked calls are withheld is answered by
``simulate.utils.recording_visibility.withheld_linked_call_ids``. A span that
names no call id (no link, or a link that is not a call id) is served as it
is. A span whose call id names no call of the organization is served without
recordings and with no URL at all: the link cannot be checked, and the call's
own URLs cannot be read (``linked_call_recording_urls`` answers
``EVERY_URL_KEYS`` for it). So is a span that names a call where the
organization is unknown (``withholds_every_url``). The span list builds its
one gate from its rows and every span of their traces, read once for the page
(``TracePageRecordingGate``), so a link held by a span off the page costs the
page these lookups too. It asks once per request whether the organization
has any call (``organization_has_calls``), and reads the spans of the page's
traces only where it has one, or is unknown, or a row of the page names a
call or a simulation mark (a provider id alone names no call of an
organization with none): elsewhere no span can link a call of the
organization. The list of trace rows gates each row by every span of its
trace the same way, read once for the page (``withhold_trace_headers``), as
the trace detail gates its header. A trace read with no span at all was not
read whole either, as one over the bound is not.

Every Postgres lookup a gate asks runs in a transaction of its own, under its
own ``SET LOCAL statement_timeout`` (``simulate.utils.recording_visibility``).
A lookup that fails or runs out of time raises ``RecordingLookupUnavailable``
(``recording_lookups``): no verdict is reached, and the read it serves is
unavailable rather than served.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from django.db import DatabaseError

from tracer.services.postgres_read_policy import ApplicationPostgresReadError

# Spellings of a span's link to its simulation call, in the order read.
SIMULATOR_CALL_EXECUTION_KEYS = (
    "fi.simulator.call_execution_id",
    "fi.simulator.callExecutionId",
    "call_execution_id",
    "callExecutionId",
)


def _decoded_object(raw) -> dict:
    """``raw`` as a dict: a dict as it is, JSON text decoded, and decoded once
    more when it held quoted JSON text (a ``String`` column read through
    ``toJSONString``). Anything else reads ``{}``."""
    value = raw
    for _ in range(2):
        if not isinstance(value, str):
            break
        text = value.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except (ValueError, TypeError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def span_metadata_object(raw) -> dict:
    """The span metadata as a dict, for the simulation call link it may hold.

    A dict is read as it is. JSON text is decoded, and decoded once more when
    it held quoted JSON text, so every read path reads the same link however
    the metadata came back. Anything else reads ``{}``.
    """
    return _decoded_object(raw)


def _link_values(source: dict) -> Iterator[str]:
    """Every link ``source`` holds, in the order read: each spelling of
    ``SIMULATOR_CALL_EXECUTION_KEYS``, then a nested ``fi.simulator``."""
    for key in SIMULATOR_CALL_EXECUTION_KEYS:
        value = source.get(key)
        if value not in (None, ""):
            yield str(value)
    fi = source.get("fi")
    if isinstance(fi, dict):
        simulator = fi.get("simulator")
        if isinstance(simulator, dict):
            for key in ("call_execution_id", "callExecutionId"):
                value = simulator.get(key)
                if value:
                    yield str(value)


# Where a provider's raw call log keeps its call id, in the order read: Vapi
# ``id``, Retell and Bland ``call_id``, ElevenLabs ``conversation_id`` and
# Twilio ``sid``, each the field ``ObservabilityService.process_raw_logs``
# maps to the processed log's ``call_id`` for that provider.
PROVIDER_CALL_ID_KEYS = ("id", "call_id", "conversation_id", "sid")


def span_provider_call_id(raw_log=None, processed_log=None):
    """The provider's call id of a voice span, as every surface reads it.

    The processed log's ``call_id`` where a surface has one (the voice list
    and detail), else the first of ``PROVIDER_CALL_ID_KEYS`` the raw
    provider log holds (as an object or as JSON text), so a surface that
    reads the raw log alone (the span and trace lists and details, the
    shared trace link, the eval playground) matches the same call by the
    same id the voice list does, whichever provider pulled it. ``None``
    where neither names one.
    """
    if isinstance(processed_log, dict):
        value = processed_log.get("call_id")
        if value not in (None, ""):
            return value
    raw = _decoded_object(raw_log)
    for key in PROVIDER_CALL_ID_KEYS:
        value = raw.get(key)
        if value not in (None, ""):
            return value
    return None


def _ordered_call_links(
    span_attributes=None,
    *,
    metadata=None,
    eval_attributes=None,
    raw_log=None,
    processed_log=None,
) -> tuple[tuple[str, ...], Any]:
    """The one link resolver of every tracer read path.

    Links are read under any spelling from the span attributes, the eval
    attributes and the raw provider log (given, or else read from the
    attributes, as objects or as JSON text), the span metadata
    (``span_metadata_object``), the processed provider log, and a
    ``metadata`` attribute (where a collector-routed voice span keeps its
    call id), in that order. Returns every link, each once, as
    ``canonical_call_id`` reads it, in the order read, and the provider's
    call id (``span_provider_call_id``).
    """
    from simulate.utils.recording_visibility import canonical_call_id

    attributes = span_attributes if isinstance(span_attributes, dict) else {}
    if eval_attributes is None:
        eval_attributes = attributes.get("eval_attributes")
    if raw_log is None:
        raw_log = attributes.get("raw_log")
    raw_log = _decoded_object(raw_log)
    sources = (
        attributes,
        _decoded_object(eval_attributes),
        raw_log,
        span_metadata_object(metadata),
        processed_log,
        _decoded_object(attributes.get("metadata")),
    )
    links = tuple(
        dict.fromkeys(
            call_id
            for source in sources
            if isinstance(source, dict)
            for value in _link_values(source)
            if (call_id := canonical_call_id(value)) is not None
        )
    )
    return links, span_provider_call_id(raw_log, processed_log)


def voice_call_links(
    *,
    span_attributes=None,
    eval_attributes=None,
    raw_log=None,
    metadata=None,
    processed_log=None,
):
    """The first simulation call a voice call names.

    Returns ``(call_execution_id, provider_call_id)``: the first link the
    one resolver reads (``_ordered_call_links``, the sources and spellings
    the recording gate reads, ``span_call_links``), and the provider's call
    id (``span_provider_call_id``).
    """
    links, provider = _ordered_call_links(
        span_attributes,
        metadata=metadata,
        eval_attributes=eval_attributes,
        raw_log=raw_log,
        processed_log=processed_log,
    )
    return (links[0] if links else None), provider


def span_call_links(
    span_attributes=None,
    *,
    metadata=None,
    eval_attributes=None,
    raw_log=None,
    processed_log=None,
) -> tuple[frozenset, Any]:
    """Every simulation call a span names, and its provider's call id.

    Every link the one resolver reads (``_ordered_call_links``), as
    ``canonical_call_id`` reads it, and the provider's call id
    (``span_provider_call_id``).
    """
    links, provider = _ordered_call_links(
        span_attributes,
        metadata=metadata,
        eval_attributes=eval_attributes,
        raw_log=raw_log,
        processed_log=processed_log,
    )
    return frozenset(links), provider


def _stripped(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _call_id(value) -> str | None:
    from simulate.utils.recording_visibility import canonical_call_id

    return canonical_call_id(value)


class RecordingLookupUnavailable(ApplicationPostgresReadError):
    """A recording lookup failed or ran out of time, so no verdict was reached.

    The read it serves is unavailable: a caller answers it with no payload,
    never with the payload as it would be without the gate.
    """


@contextmanager
def recording_lookups():
    """Ask the recording lookups of the block, a failure of any of them
    raised as ``RecordingLookupUnavailable``.

    Each lookup is bounded where it is made: in a transaction of its own,
    under its own ``SET LOCAL statement_timeout``
    (``simulate.utils.recording_visibility``), so the block opens no
    transaction of its own and a block whose answers are all in the memo
    asks nothing. A lookup that fails or runs past its timeout leaves the
    gate with no verdict.
    """
    try:
        yield
    except RecordingLookupUnavailable:
        raise
    except DatabaseError as exc:
        raise RecordingLookupUnavailable("recording lookup unavailable") from exc


class PageRecordingGate:
    """Which spans of one page are served without recordings, asked once.

    ``span_metadata``, when given, holds each row's span metadata in the
    order of ``span_attributes``. ``memo``, shared by several gates, answers
    every call, provider id, level and call URL already asked, so a gate
    built for one more span of a primed page asks nothing.
    """

    def __init__(
        self,
        organization,
        span_attributes: Iterable[Any],
        extra_call_ids: Iterable[Any] = (),
        provider_call_ids: Iterable[Any] = (),
        *,
        span_metadata: Iterable[Any] | None = None,
        memo: dict | None = None,
    ):
        # Looked up on the module, so a stand-in for a lookup is seen here.
        from simulate.utils import recording_visibility

        self._organization = organization
        self._memo = {} if memo is None else memo
        rows = list(span_attributes or ())
        metadata = list(span_metadata) if span_metadata is not None else []
        # The links of each attributes object, read once per page; the
        # object is held with them, so its id is not reused meanwhile.
        self._links: dict[int, tuple[Any, frozenset, Any]] = {}
        call_ids: set[str] = set()
        provider_ids: set[str] = set()
        for index, attributes in enumerate(rows):
            row_metadata = metadata[index] if index < len(metadata) else None
            links, provider_call_id = span_call_links(attributes, metadata=row_metadata)
            if isinstance(attributes, dict):
                # Its metadata's links included, so a later call that passes
                # the attributes alone still reads them.
                self._links[id(attributes)] = (attributes, links, provider_call_id)
            call_ids.update(links)
            if provider := _stripped(provider_call_id):
                provider_ids.add(provider)
        call_ids.update(filter(None, map(_call_id, extra_call_ids)))
        provider_ids.update(filter(None, map(_stripped, provider_call_ids)))
        with recording_lookups():
            # Provider call id -> the ids of the calls it names; each call
            # found is entered in the memo, so it costs no second lookup.
            self._by_provider_id = recording_visibility.resolve_provider_call_ids(
                provider_ids, organization, self._memo
            )
            for found in self._by_provider_id.values():
                call_ids.update(found)
            self._withheld = (
                recording_visibility.withheld_linked_call_ids(
                    call_ids, organization, self._memo
                )
                if call_ids
                else set()
            )
        # The recording URLs of each attributes object, read once per page.
        self._source_urls: dict[int, tuple[Any, frozenset]] = {}
        # The withheld calls' own recording URLs, read on first use.
        self._call_urls: dict[str, frozenset] | None = None

    @property
    def withholds_any(self) -> bool:
        """Whether any span of the page is served without recordings."""
        return bool(self._withheld)

    @property
    def withholds_every_url(self) -> bool:
        """Whether a span withheld on the page is served with no URL at all.

        Where the organization is unknown, a span that names a call is
        withheld, but the call cannot be looked up, so its own recording
        URLs (``call_urls``) cannot be read and may be held by the span
        under a key that names no recording. Such a span is then served
        with every URL in it left out (``without_urls``), recording or not.
        """
        return self._organization is None and bool(self._withheld)

    def _links_of(self, span_attributes: Any, metadata: Any = None):
        cached = (
            self._links.get(id(span_attributes))
            if isinstance(span_attributes, dict)
            else None
        )
        if cached is not None and cached[0] is span_attributes:
            return cached[1], cached[2]
        return span_call_links(span_attributes, metadata=metadata)

    def _withheld_calls(
        self,
        span_attributes: Any = None,
        call_execution_id=None,
        provider_call_id=None,
        metadata: Any = None,
    ) -> set[str]:
        """The withheld calls a span names: by any of its links, by
        ``call_execution_id`` (one id, or several), or by its or the given
        provider call id."""
        if not self._withheld:
            return set()
        links, own_provider_call_id = self._links_of(span_attributes, metadata)
        candidates = set(links)
        given = (
            call_execution_id
            if isinstance(call_execution_id, (set, frozenset, list, tuple))
            else (call_execution_id,)
        )
        candidates.update(filter(None, map(_call_id, given)))
        for provider in (own_provider_call_id, provider_call_id):
            if provider_key := _stripped(provider):
                candidates.update(self._by_provider_id.get(provider_key, ()))
        return candidates & self._withheld

    def withholds(
        self,
        span_attributes: Any = None,
        call_execution_id=None,
        provider_call_id=None,
        metadata: Any = None,
    ) -> bool:
        """Whether the span with these attributes (and metadata), linked to
        this call, or pulled under this provider call id, is served without
        recordings."""
        return bool(
            self._withheld_calls(
                span_attributes, call_execution_id, provider_call_id, metadata
            )
        )

    def call_urls(self, call_ids: Iterable[str] | None = None) -> frozenset:
        """The recording URLs the withheld calls hold themselves, as keys.

        Of ``call_ids``, or of every withheld call of the page. Read once for
        the page, on first use (``linked_call_recording_urls``): the calls'
        own recording fields, the recordings of their provider data and
        metadata, and those of their rerun snapshots.
        """
        from simulate.utils import recording_visibility

        if not self._withheld:
            return frozenset()
        if self._call_urls is None:
            with recording_lookups():
                self._call_urls = recording_visibility.linked_call_recording_urls(
                    self._withheld, self._organization, self._memo
                )
        wanted = self._withheld if call_ids is None else call_ids
        return frozenset().union(
            *(self._call_urls.get(call_id, frozenset()) for call_id in wanted)
        )

    def _urls_of(self, span_attributes: Any) -> frozenset:
        """The recording URLs of a span's attributes, read once per object."""
        from simulate.utils.recording_visibility import recording_urls_in

        if span_attributes is None:
            return frozenset()
        cached = self._source_urls.get(id(span_attributes))
        # The object is held with its URLs, so its id is not reused meanwhile.
        if cached is None or cached[0] is not span_attributes:
            cached = (span_attributes, frozenset(recording_urls_in(span_attributes)))
            self._source_urls[id(span_attributes)] = cached
        return cached[1]

    def attributes(self, span_attributes: Any, metadata: Any = None) -> Any:
        """A span's attributes as served: without recordings where withheld,
        its linked calls' own recording URLs included.

        Read before any preview cuts them, so a raw provider payload held as
        text is still whole and can be read. Served with no URL at all where
        the organization is unknown (``withholds_every_url``).
        """
        from simulate.utils.recording_visibility import (
            without_recordings,
            without_urls,
        )

        if not isinstance(span_attributes, dict):
            return span_attributes
        withheld = self._withheld_calls(span_attributes, metadata=metadata)
        if not withheld:
            return span_attributes
        served = without_recordings(
            span_attributes,
            self._urls_of(span_attributes) | self.call_urls(withheld),
        )
        return without_urls(served) if self.withholds_every_url else served

    def payload(
        self,
        payload: dict,
        span_attributes: Any = None,
        call_execution_id=None,
        provider_call_id=None,
        metadata: Any = None,
    ) -> dict:
        """``payload``, built from the span, as served: without recordings
        where withheld (``withhold_span_payload``). Changes it in place.

        The recording URLs of ``span_attributes`` are read once, shared with
        ``attributes``, and joined to those still in ``payload`` and to those
        the withheld linked calls hold themselves (``call_urls``). Served
        with no URL at all where the organization is unknown
        (``withholds_every_url``).
        """
        from simulate.utils.recording_visibility import (
            recording_urls_in,
            withhold_every_url,
            withhold_span_payload,
        )

        withheld = self._withheld_calls(
            span_attributes, call_execution_id, provider_call_id, metadata
        )
        if withheld:
            urls = (
                recording_urls_in(payload)
                | self._urls_of(span_attributes)
                | self.call_urls(withheld)
            )
            withhold_span_payload(payload, urls=urls)
            if self.withholds_every_url:
                withhold_every_url(payload)
        return payload

    def withhold_all(self, payload: dict, source: Any = None) -> dict:
        """``payload``, one call's whole detail, without recordings.

        For a payload every span of which belongs to the one call the page
        is about: the recording URLs of ``payload``, of ``source`` and of
        every withheld call of the page are left out
        (``withhold_span_payload``), and every URL where the organization is
        unknown (``withholds_every_url``). Changes it in place.
        """
        from simulate.utils.recording_visibility import (
            recording_urls_in,
            withhold_every_url,
            withhold_span_payload,
        )

        urls = recording_urls_in(payload) | recording_urls_in(source)
        withhold_span_payload(payload, urls=urls | self.call_urls())
        if self.withholds_every_url:
            withhold_every_url(payload)
        return payload


# The columns of a span its links and recordings are read from: every column
# the link resolver reads (``_ordered_call_links``).
TRACE_LINK_COLUMNS = (
    "trace_id",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
    "attributes_extra",
    "metadata",
)


def trace_link_spans(trace_keys: Iterable[tuple[str, str]], execute) -> dict:
    """Every span of each trace, for its links and recordings.

    ``trace_keys`` are ``(project_id, trace_id)`` pairs. ``execute(sql,
    params, settings)`` runs one statement and returns its rows as dicts; the
    span list runs it under its own read deadline and settings. The spans are
    read in one query per project, their link-bearing columns only
    (``TRACE_LINK_COLUMNS``, attributes_extra included;
    ``CHSpanReader.trace_spans_query``), at most
    ``trace_detail_reads._MAX_PHYSICAL_SPANS`` + 1 spans per trace, so a trace
    over that bound can be told; each statement carries its own result row
    limit, sized for that many spans of each of its traces, to merge over the
    caller's settings. Returns, by pair, each span's attributes
    (``merged_row_span_attributes``) and its metadata as JSON text, in the
    order read. A trace with no span there is absent.
    """
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader
    from tracer.services.clickhouse.v2.span_selectors import merged_row_span_attributes

    by_project: dict[str, list[str]] = {}
    for project_id, trace_id in trace_keys:
        by_project.setdefault(str(project_id), []).append(str(trace_id))
    spans: dict[tuple[str, str], list[tuple[dict, Any]]] = {}
    for project_id, trace_ids in by_project.items():
        sql, params, settings = CHSpanReader.trace_spans_query(
            list(dict.fromkeys(trace_ids)),
            project_id=project_id,
            columns=list(TRACE_LINK_COLUMNS),
            # Read at call time, as the trace detail reads its bound.
            per_trace_limit=trace_detail_reads._MAX_PHYSICAL_SPANS + 1,
        )
        for row in execute(sql, params, settings):
            if row.get("trace_id") is None:
                continue
            spans.setdefault((project_id, str(row["trace_id"])), []).append(
                (merged_row_span_attributes(row), row.get("metadata"))
            )
    return spans


def spans_name_a_link(
    spans: Iterable[tuple[Any, Any]], links_of=None, *, provider_ids: bool = False
) -> bool:
    """Whether a span names a call or a simulation mark.

    ``spans`` are ``(attributes, metadata)`` pairs; the mark is read in the
    attributes and in the metadata. ``links_of(attributes, metadata)`` reads
    a span's links (``span_call_links`` unless given). A provider call id
    alone counts only with ``provider_ids``: it names a call only where the
    organization has one, which callers ask separately. Asks nothing.
    """
    from tracer.services.simulation_visibility import is_marked_span_attributes

    for attributes, meta in spans:
        links, provider_call_id = (
            links_of(attributes, meta)
            if links_of is not None
            else span_call_links(attributes, metadata=meta)
        )
        if (
            links
            or (provider_ids and _stripped(provider_call_id))
            or is_marked_span_attributes(attributes)
            or is_marked_span_attributes(span_metadata_object(meta))
        ):
            return True
    return False


def spans_may_link_a_call(
    organization,
    spans: Iterable[tuple[Any, Any]],
    memo: dict | None = None,
    links_of=None,
) -> bool:
    """Whether a span of a trace not read whole may link a call.

    ``True`` where one of ``spans``, ``(attributes, metadata)`` pairs, names
    a call or a simulation mark (``spans_name_a_link``), or else where the
    organization has any simulation call, or is unknown
    (``organization_has_calls``: one query, asked only then, and kept in
    ``memo``; one that fails raises ``RecordingLookupUnavailable``). A
    provider call id alone counts only in the latter case: every call lookup
    is scoped to the organization, so in a known organization with no
    simulation call a provider call id names none.
    """
    from simulate.utils import recording_visibility

    if spans_name_a_link(spans, links_of, provider_ids=False):
        return True
    with recording_lookups():
        return recording_visibility.organization_has_calls(organization, memo)


def _page_may_link_a_call(organization, sources, gate: PageRecordingGate) -> bool:
    """Whether a span of the page not read may link a call.

    As ``spans_may_link_a_call`` reads it, for a row of the page or a span
    read for it (in its attributes or its metadata), the organization asked
    once in the gate's memo, which the pages of one request share.
    """
    pairs = ((attributes, meta) for _, attributes, meta in sources)
    return spans_may_link_a_call(organization, pairs, gate._memo, gate._links_of)


class TracePageRecordingGate:
    """Which rows of one span page are served without recordings, by trace.

    A span is gated with its whole trace, as the trace detail gates it: where
    any span of a trace on the page links a withheld call, every row of that
    trace is served without recordings, a child span that links no call
    itself (a TTS span holding a copy of the call's audio) included, with the
    recording URLs of every span of the trace read and the withheld calls'
    own left out. Each row's trace is its ``(project_id, trace_id)`` key; a
    row with none is gated by its own links (``PageRecordingGate``).

    ``trace_spans`` holds every span of each trace on the page, read once for
    the page (``trace_link_spans``): its rows on the page, its root and its
    spans off the page. One gate is built from the page's rows and those
    spans, so the page asks each call, provider id, level and call URL once;
    ``memo``, shared by the pages of one request (``request_recording_memo``),
    answers those already asked. A trace read with more than
    ``trace_detail_reads._MAX_PHYSICAL_SPANS`` spans was not read whole, and a
    span not read may link a call: where the page may hold one
    (``_page_may_link_a_call``), its rows are served without recordings and
    with no URL at all (``without_urls``), as are those of a trace of which
    ``trace_spans``, when given, holds no span (no entry, or an empty one).
    Elsewhere such a trace is served as any other trace is. ``trace_spans``
    is not given where the span list did not read the page's traces (no row
    of the page names a call or a simulation mark, and the organization has
    no simulation call): each row is then gated by its own links.
    """

    def __init__(
        self,
        organization,
        span_attributes: Iterable[Any],
        trace_keys: Iterable[Any],
        *,
        span_metadata: Iterable[Any] | None = None,
        trace_spans: dict | None = None,
        memo: dict | None = None,
    ):
        from simulate.utils.recording_visibility import recording_urls_in
        from tracer.services.clickhouse.v2 import trace_detail_reads

        rows = list(span_attributes or ())
        keys = list(trace_keys)
        metadata = list(span_metadata) if span_metadata is not None else []
        metadata = (metadata + [None] * len(rows))[: len(rows)]
        read = dict(trace_spans or {})
        # Every span the page knows of, with its trace: the page's rows, then
        # every span of their traces read for the page.
        sources = [
            *zip(keys, rows, metadata, strict=True),
            *(
                (key, attributes, meta)
                for key, spans in read.items()
                for attributes, meta in spans
            ),
        ]
        gate = PageRecordingGate(
            organization,
            [attributes for _, attributes, _ in sources],
            span_metadata=[meta for _, _, meta in sources],
            memo=memo,
        )
        bound = trace_detail_reads._MAX_PHYSICAL_SPANS
        # A trace read with more spans than the bound, or with none, was not
        # read whole.
        over_bound = {
            key for key, spans in read.items() if not spans or len(spans) > bound
        }
        if trace_spans is not None:
            # A trace on the page of which the read found no span was not read
            # either: it is served as a trace over the bound is.
            over_bound.update(
                key for key in keys if key is not None and key not in read
            )
        # A span not read can link a call only where the page may hold one:
        # elsewhere a trace not read whole is served as any other trace is.
        if over_bound and not _page_may_link_a_call(organization, sources, gate):
            over_bound = set()
        self._over_bound = over_bound
        withheld = set(over_bound)
        withheld.update(
            key
            for key, attributes, meta in sources
            if key is not None and gate.withholds(attributes, metadata=meta)
        )
        self._gate = gate
        self._every_url = gate.withholds_every_url
        # Trace key -> the recording URLs (keys) its rows are served without:
        # the withheld calls' own and those of every span of the trace read.
        self._trace_urls: dict[Any, set] = {}
        if withheld:
            call_urls = gate.call_urls()
            for key in withheld:
                self._trace_urls[key] = set(call_urls)
            for key, attributes, meta in sources:
                if key in withheld:
                    self._trace_urls[key].update(recording_urls_in(attributes))
                    self._trace_urls[key].update(recording_urls_in(meta))

    def withholds_trace(self, trace_key: Any) -> bool:
        """Whether the rows of this trace are served without recordings."""
        return trace_key is not None and trace_key in self._trace_urls

    def _withholds_every_url(self, trace_key: Any) -> bool:
        return self._every_url or trace_key in self._over_bound

    def attributes(self, span_attributes: Any, trace_key: Any = None) -> Any:
        """A row's attributes as served: without recordings where its trace
        is withheld (``PageRecordingGate.attributes`` for a row with no
        trace). Read before any preview cuts them."""
        from simulate.utils.recording_visibility import (
            without_recordings,
            without_urls,
        )

        urls = self._trace_urls.get(trace_key) if trace_key is not None else None
        if urls is None or not isinstance(span_attributes, dict):
            return self._gate.attributes(span_attributes)
        served = without_recordings(span_attributes, urls)
        return without_urls(served) if self._withholds_every_url(trace_key) else served

    def payload(
        self, payload: dict, span_attributes: Any = None, trace_key: Any = None
    ) -> dict:
        """``payload``, built from the row, as served: without recordings
        where its trace is withheld (``withhold_span_payload``), the URLs
        still in ``payload`` included. Changes it in place."""
        from simulate.utils.recording_visibility import (
            recording_urls_in,
            withhold_every_url,
            withhold_span_payload,
        )

        urls = self._trace_urls.get(trace_key) if trace_key is not None else None
        if urls is None:
            return self._gate.payload(payload, span_attributes)
        withhold_span_payload(payload, urls=urls | recording_urls_in(payload))
        if self._withholds_every_url(trace_key):
            withhold_every_url(payload)
        return payload


def withhold_trace_spans(
    spans: Iterable[dict], extra_urls: Iterable[str] = (), *, every_url=False
) -> frozenset:
    """Serve every span of one trace without recordings.

    The recording URLs of all the spans are read once, before any span is
    changed, joined to ``extra_urls`` (the linked calls' own,
    ``PageRecordingGate.call_urls``), and each span is passed through
    ``withhold_span_payload`` with them, so the same URL held by another
    span under any key is left out too, at a cost linear in the size of the
    trace. With ``every_url``, every URL of every span is left out too
    (``withhold_every_url``): the trace detail and the shared trace pass it
    for every trace they withhold. Changes the spans in place and returns
    the URLs.
    """
    from simulate.utils.recording_visibility import (
        recording_urls_in,
        withhold_every_url,
        withhold_span_payload,
    )

    spans = [span for span in spans if isinstance(span, dict)]
    trace_urls = frozenset(extra_urls).union(
        *(recording_urls_in(span) for span in spans)
    )
    for span in spans:
        withhold_span_payload(span, urls=trace_urls)
        if every_url:
            withhold_every_url(span)
    return trace_urls


def _key_text(value) -> str:
    """``value`` as text, a UUID in its one canonical spelling."""
    text = str(value)
    try:
        return str(uuid.UUID(text))
    except (TypeError, ValueError):
        return text


def withhold_trace_headers(
    organization, headers: Iterable[Any], execute, memo: dict | None = None
) -> None:
    """Serve the trace rows of a page without recordings where their trace is
    withheld, as the trace detail serves its header.

    ``headers`` are serialized trace rows (``id``, ``project``, ``metadata``,
    ``input``, ``output``). A row's trace is decided by every span of it, read
    once for the page with ``execute`` (``trace_link_spans``), and by a link
    its own metadata holds (``TracePageRecordingGate``). The spans are read
    only where the organization has any simulation call, or is unknown, or a
    row's metadata names a call or a simulation mark
    (``spans_may_link_a_call``); elsewhere each row is gated by its own links.
    A row whose trace the read found no span of was not read whole: it is
    served without recordings and with no URL at all, as a trace over the
    bound is. A withheld row loses the recording URLs of every span of its
    trace, of the withheld calls and its own, under any key
    (``withhold_span_payload``), and every URL where the organization is
    unknown or its trace was not read whole. Changes the rows in place.
    """
    rows = [row for row in headers or () if isinstance(row, dict)]
    if not rows:
        return
    keys = [
        (
            (_key_text(row["project"]), _key_text(row["id"]))
            if row.get("project") and row.get("id")
            else None
        )
        for row in rows
    ]
    metadata = [row.get("metadata") for row in rows]
    # One attributes object per row: the gate keeps each row's links, those
    # of its metadata included, by the object's identity.
    attributes: list[dict] = [{} for _ in rows]
    trace_keys = list(dict.fromkeys(filter(None, keys)))
    trace_spans = None
    if trace_keys and spans_may_link_a_call(
        organization, list(zip(attributes, metadata, strict=True)), memo
    ):
        read = {
            (_key_text(project_id), _key_text(trace_id)): spans
            for (project_id, trace_id), spans in trace_link_spans(
                trace_keys, execute
            ).items()
        }
        # A trace the read found no span of is left out, so the gate takes
        # it for one not read whole.
        trace_spans = {key: read[key] for key in trace_keys if read.get(key)}
    gate = TracePageRecordingGate(
        organization,
        attributes,
        keys,
        span_metadata=metadata,
        trace_spans=trace_spans,
        memo=memo,
    )
    for row, row_attributes, key in zip(rows, attributes, keys, strict=True):
        gate.payload(row, row_attributes, key)


def trace_row_metadata(trace_id, project_id) -> Any:
    """The metadata of a trace's Postgres trace row, for the call link it may
    hold, as the trace detail reads it with its header.

    ``None`` where the trace has no such row in ``project_id``; where either
    id is not a UUID, as every trace row is keyed by one; and where the table
    is gone (traces kept in the trace store only), as the trace detail reads
    it. A lookup that fails otherwise raises ``RecordingLookupUnavailable``:
    no verdict is reached.
    """
    from django.db.utils import ProgrammingError

    from tracer.models.trace import Trace

    try:
        trace_key = uuid.UUID(str(trace_id))
        project_key = uuid.UUID(str(project_id))
    except (TypeError, ValueError):
        return None
    rows = Trace.no_workspace_objects.filter(id=trace_key, project_id=project_key)
    with recording_lookups():
        try:
            return rows.values_list("metadata", flat=True).first()
        except ProgrammingError:
            return None


def request_organization(request):
    """The organization a tracer request acts in."""
    return getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )


def request_recording_memo(request) -> dict:
    """The memo of the recording lookups of one request, kept on it.

    Shared by every page the request reads (the span CSV export reads
    several), so a lookup one page answered is not asked again.
    """
    memo = getattr(request, "_recording_memo", None)
    if not isinstance(memo, dict):
        memo = {}
        request._recording_memo = memo
    return memo
