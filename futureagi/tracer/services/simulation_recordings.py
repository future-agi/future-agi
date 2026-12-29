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

A span that carries the simulation origin mark (``fi.simulation.origin``, in
its attributes, its metadata or its resource attributes) is checked by the
runs it names too (``_marked_runs``): a ``run_id`` (a hosted harness job's
run, or the test execution the hosted runner names its run by) or a
``run_test_id``. Where it matches no call, it keeps its recordings only where
every run it names is a run of the organization that keeps them
(``_recorded_runs``), and is otherwise served with no URL at all. Where it
matches a call, a run of the organization that keeps no recordings withholds
the call too.

A page builds one ``PageRecordingGate`` from the attributes (and metadata)
of all its rows: the provider ids are matched in the caller's organization
in one query, the linked ids are resolved there in one more, deleted calls
included, and the artifact levels of their run tests are asked at once, so a
page costs at most three queries however many rows it has (two without
provider ids), and none when no row is linked and none names a provider id
or a run. Where a row is withheld, the linked calls' own recording URLs are
read on first use, two more queries for the page (``call_urls``), and left
out of it under any key, and cut out of its free text where it quotes them.
Which linked calls are withheld is answered by
``simulate.utils.recording_visibility.withheld_linked_call_ids``. A span that
names no call id (no link, or a link that is not a call id) is served as it
is. A span whose call id names no call of the organization is served without
recordings and with no URL at all: the link cannot be checked, and the call's
own URLs cannot be read (``linked_call_recording_urls`` answers
``EVERY_URL_KEYS`` for it). So is a span that names a call where the
organization is unknown (``withholds_every_url``).

A trace-wide surface decides each trace of its page by every physical row of
the trace, superseded and deleted versions included, with one evidence read
(``read_trace_evidence``): a size probe, then statements that return one row
per trace, holding the number of its rows that name a link, a provider call
id or a simulation mark, and the distinct per-span tuples of what they name.
That output does not grow with the trace. The tuples are read by one
``PageRecordingGate`` for the page, each as one span (``SpanEvidence``), so
the gate's per-span rules apply unchanged (``TracePageRecordingGate``,
``withhold_trace_headers``). A trace over ``EVIDENCE_MAX_ROWS``, one the page
budget (``EVIDENCE_PAGE_ROWS``) sets aside, one whose own read overruns a
per-query cap, and one with more than ``EVIDENCE_CAP`` distinct tuples are
withheld. Every withheld trace is served in strict mode: no URL at all
(``strict_mode_payload``). The read runs only where the organization has any
simulation call, or is unknown, or a row of the page names a call or a
simulation mark (``spans_may_link_a_call``); elsewhere each row is gated by
its own links. The trace row list, whose rows name nothing of their spans,
also starts it where one bounded probe finds a span of its traces with a
resource mark path (``read_resource_marked_traces``), and so do the span
detail by physical reference and the eval playground's span context, which
serve one span of a trace. The AI trace explorer's span read and trace span
list (``ai_tools.tools.web.trace_explorer``) run the read for every trace
they serve, with no probe first, and add the trace's Postgres trace row and
a bounded scan of its Postgres span rows. A read or a
probe that fails or runs out of time raises ``TraceEvidenceUnavailable``: no
verdict is reached, and the read it serves is unavailable rather than served.

The trace detail, the span detail by its bare id and the voice call detail
read the evidence of their one trace only where the trace has a stored row
they do not serve (``read_detail_trace_evidence``). Where neither the rows
they serve nor the organization start the read (``spans_may_link_a_call``),
one statement over every stored row, older and deleted versions included,
asks first (``candidate_probe_statement``): the evidence read's own
candidate test (``evidence_candidate_aliases``), the number of rows, and a
read of every column the evidence statement reads (``EVIDENCE_COLUMNS``).
It is sent as the detail's other statements are, under the per-query caps
of that statement at half its memory cap
(``capped_candidate_probe_statement``), except on a client that keeps its
server's read-only mode, which sends it with none of them. It is meant to
read at least the bytes the statement reads, so that under those caps it
overruns the read cap wherever the statement would (see
``read_detail_trace_evidence``). A trace it finds a candidate in, one with more
rows than the read takes (which the read serves in strict mode), one whose
probe overruns its caps, one whose probe ran under an overflow mode other
than ``throw`` (so that one that may have stopped reading early is never
taken for one that found nothing), and one whose probe ran with ``final`` on
or with any table filter (``additional_table_filters``), either of which can
hide a stored row from it, are read; the read is skipped for any other. The
probe returns each of those settings as the server applies it. One that
neither its clause nor the read policy sets (the leaf overflow modes,
``final`` and the table filters) is the server profile's on any client, and
on a client that sends no settings every one of them is. A probe that fails,
runs out of time, finds no row of the trace or returns a row without one of
those settings leaves the detail unavailable.

Every Postgres lookup a gate asks runs in a transaction of its own, under its
own ``SET LOCAL statement_timeout`` (``simulate.utils.recording_visibility``).
A lookup that fails or runs out of time raises ``RecordingLookupUnavailable``
(``recording_lookups``): no verdict is reached, and the read it serves is
unavailable rather than served.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

import structlog
from django.db import DatabaseError

from tracer.services.postgres_read_policy import ApplicationPostgresReadError

if TYPE_CHECKING:
    from tracer.services.clickhouse.read_budget import ReadDeadline

logger = structlog.get_logger(__name__)

# Spellings of a span's link to its simulation call, in the order read.
SIMULATOR_CALL_EXECUTION_KEYS = (
    "fi.simulator.call_execution_id",
    "fi.simulator.callExecutionId",
    "call_execution_id",
    "callExecutionId",
)
# A link held as a nested object: ``{"fi": {"simulator": {<key>: <id>}}}``.
_NESTED_LINK_PARENT = ("fi", "simulator")
_NESTED_LINK_KEYS = ("call_execution_id", "callExecutionId")
_LINK_PREFIX = ".".join(_NESTED_LINK_PARENT) + "."

# The simulation origin mark and the runs a marked span names, read flat
# (``fi.simulation.origin``) or nested (``{"fi": {"simulation": {...}}}``).
_MARK_PARENT = ("fi", "simulation")
_MARK_PREFIX = ".".join(_MARK_PARENT) + "."
_MARK_ORIGIN = "origin"
_RUN_REFERENCE_FIELDS = ("run_id", "run_test_id")

# The containers of a span's attributes the link resolver looks inside.
_EVAL_ATTRIBUTES_KEY = "eval_attributes"
_RAW_LOG_KEY = "raw_log"
_METADATA_KEY = "metadata"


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


def _nested(source: Any, path: Sequence[str]) -> Any:
    """The value at ``path`` of nested dicts, ``None`` where a step is not a
    dict."""
    value = source
    for part in path:
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _link_values(source: dict) -> Iterator[str]:
    """Every link ``source`` holds, in the order read: each spelling of
    ``SIMULATOR_CALL_EXECUTION_KEYS``, then a nested ``fi.simulator``."""
    for key in SIMULATOR_CALL_EXECUTION_KEYS:
        value = source.get(key)
        if value not in (None, ""):
            yield str(value)
    simulator = _nested(source, _NESTED_LINK_PARENT)
    if isinstance(simulator, dict):
        for key in _NESTED_LINK_KEYS:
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
        eval_attributes = attributes.get(_EVAL_ATTRIBUTES_KEY)
    if raw_log is None:
        raw_log = attributes.get(_RAW_LOG_KEY)
    raw_log = _decoded_object(raw_log)
    sources = (
        attributes,
        _decoded_object(eval_attributes),
        raw_log,
        span_metadata_object(metadata),
        processed_log,
        _decoded_object(attributes.get(_METADATA_KEY)),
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


def _mark_and_runs(*sources: Any) -> tuple[bool, set[tuple[str, str]]]:
    """Whether any of ``sources`` carries the simulation origin mark, and the
    run references they hold, flat or nested (``fi.simulation.*``).

    Each source is read as ``_decoded_object`` reads it: a dict, or JSON
    text, such as a typed JSON column read through ``toJSONString``.
    """
    marked = False
    refs: set[tuple[str, str]] = set()
    for source in sources:
        obj = _decoded_object(source)
        nested = _nested(obj, _MARK_PARENT)
        for values, prefix in ((obj, _MARK_PREFIX), (nested, "")):
            if not isinstance(values, dict):
                continue
            marked |= bool(values.get(prefix + _MARK_ORIGIN))
            for run_field in _RUN_REFERENCE_FIELDS:
                if value := values.get(prefix + run_field):
                    refs.add((run_field, str(value)))
    return marked, refs


def recording_resource_marks(source: Any) -> dict | None:
    """Keep only the flat and nested resource fields that contribute a mark or run."""

    def selected(values: dict, prefix: str) -> dict:
        return {
            prefix + name: value
            for name in (_MARK_ORIGIN, *_RUN_REFERENCE_FIELDS)
            if (value := values.get(prefix + name))
        }

    obj = _decoded_object(source)
    marks = selected(obj, _MARK_PREFIX)
    nested = _nested(obj, _MARK_PARENT)
    if isinstance(nested, dict) and (inner := selected(nested, "")):
        parent, group = _MARK_PARENT
        marks[parent] = {group: inner}
    return marks or None


def _marked_runs(*sources: Any) -> set[tuple[str, str]] | None:
    """Run references on an origin-marked span, including typed JSON paths.

    ``None`` where no source carries the origin mark."""
    marked, refs = _mark_and_runs(*sources)
    return refs if marked else None


# Memo key of a run reference a marked span names: whether its run keeps
# recordings, and whether it names a run of the organization at all.
_MARKED_RUN = "marked_run"


def _look_up_runs(
    organization_id: str, refs: set[tuple[str, str]]
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """``_recorded_runs`` of ``refs``, asked of Postgres, each lookup under
    ``recording_visibility._bounded_lookup``."""
    from simulate.models import HostedHarnessJob, RunTest, TestExecution
    from simulate.services.harness_evals import harness_artifact_levels, recordings_kept
    from simulate.utils.recording_visibility import _bounded_lookup

    parsed: dict[tuple[str, str], uuid.UUID] = {}
    for ref in refs:
        try:
            parsed[ref] = uuid.UUID(ref[1])
        except ValueError:
            continue
    run_ids = [value for (name, _), value in parsed.items() if name == "run_id"]
    test_refs = [value for (name, _), value in parsed.items() if name == "run_test_id"]
    with _bounded_lookup():
        jobs = {
            run: (test, level)
            for run, test, level in HostedHarnessJob._base_manager.filter(
                organization_id=organization_id,
                run_id__in=run_ids,
            ).values_list("run_id", "run_test_id", "artifact_level")
        }
        executions = dict(
            TestExecution._base_manager.filter(
                run_test__organization_id=organization_id,
                id__in=[run for run in run_ids if run not in jobs],
            ).values_list("id", "run_test_id")
        )
        tests = set(
            RunTest._base_manager.filter(
                organization_id=organization_id,
                id__in=test_refs,
            ).values_list("id", flat=True)
        )
        test_ids = (
            tests
            | {test for test, _ in jobs.values() if test}
            | {test for test in executions.values() if test}
        )
        levels = harness_artifact_levels(test_ids)
    kept = {
        ("run_test_id", test) for test in tests if recordings_kept(levels.get(test))
    }
    kept.update(
        ("run_id", run)
        for run, (test, level) in jobs.items()
        if recordings_kept(level) and recordings_kept(levels.get(test))
    )
    kept.update(
        ("run_id", execution)
        for execution, test in executions.items()
        if recordings_kept(levels.get(test))
    )
    resolved = {("run_test_id", test) for test in tests}
    resolved.update(("run_id", run) for run in (*jobs, *executions))
    return (
        {ref for ref, value in parsed.items() if (ref[0], value) in kept},
        {ref for ref, value in parsed.items() if (ref[0], value) in resolved},
    )


def _recorded_runs(
    organization: Any, refs: set[tuple[str, str]], memo: dict
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Resolve a page's marked runs in its organization, including deleted runs.

    Returns ``(kept, resolved)``: the references whose run keeps recordings,
    and every reference that names a run of the organization at all. A
    ``run_id`` names a hosted harness job's run, or else the test execution
    the hosted runner puts in its target's simulation header. Each reference
    is asked once per ``memo``; nothing is asked where the organization is
    unknown or no reference is given.
    """
    if organization is None or not refs:
        return set(), set()
    organization_id = str(getattr(organization, "id", organization))
    wanted = {ref for ref in refs if (_MARKED_RUN, organization_id, ref) not in memo}
    if wanted:
        kept, resolved = _look_up_runs(organization_id, wanted)
        for ref in wanted:
            memo[(_MARKED_RUN, organization_id, ref)] = (ref in kept, ref in resolved)
    answers = {ref: memo[(_MARKED_RUN, organization_id, ref)] for ref in refs}
    return (
        {ref for ref, (is_kept, _) in answers.items() if is_kept},
        {ref for ref, (_, is_resolved) in answers.items() if is_resolved},
    )


def _text_leaves_without(value: Any, urls) -> Any:
    """``value`` with every one of ``urls`` (keys) cut out of its free text.

    Each string leaf is read as ``text_without_recordings`` reads a cell, so
    a recording URL quoted inside a note under a key that names no recording
    is cut out of it, while the rest of the text and any other URL are kept.
    Walked with an explicit stack; key and list order are kept.
    """
    from simulate.utils.recording_visibility import text_without_recordings

    if not urls:
        return value
    urls = frozenset(urls)
    if isinstance(value, str):
        return text_without_recordings(value, urls)
    if not isinstance(value, (dict, list, tuple)):
        return value
    root: Any = {} if isinstance(value, dict) else []
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        is_dict = isinstance(source, dict)
        entries: Iterable[tuple[Any, Any]] = (
            source.items() if isinstance(source, dict) else enumerate(source)
        )
        for key, child in entries:
            if isinstance(child, (dict, list, tuple)):
                copy: Any = {} if isinstance(child, dict) else []
                stack.append((child, copy))
            else:
                copy = text_without_recordings(child, urls)
            if is_dict:
                target[key] = copy
            else:
                target.append(copy)
    return root


def _payload_text_without(payload: dict, urls) -> dict:
    """``payload`` with ``urls`` cut out of its free text, in place."""
    if urls:
        for key, value in list(payload.items()):
            payload[key] = _text_leaves_without(value, urls)
    return payload


class RecordingLookupUnavailable(ApplicationPostgresReadError):
    """A recording lookup failed or ran out of time, so no verdict was reached.

    The read it serves is unavailable: a caller answers it with no payload,
    never with the payload as it would be without the gate.
    """

    def __init__(
        self,
        *args: object,
        clear_trace_keys: frozenset[TraceKey] = frozenset(),
    ) -> None:
        super().__init__(*args)
        self.clear_trace_keys: frozenset[TraceKey] = clear_trace_keys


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


@dataclass(frozen=True)
class SpanEvidence:
    """What one span of a trace names, as the evidence read extracts it.

    ``links`` are its call ids as ``canonical_call_id`` reads them,
    ``provider_call_id`` its provider's call id, ``origin`` whether it carries
    the simulation origin mark, and ``run_references`` the runs it names
    (``(field, value)``, kept only where ``origin``). ``from_text`` is set
    where a value the store could not read as JSON was decided by the link
    resolver here from its text. A ``PageRecordingGate`` reads each as one
    span.
    """

    links: frozenset[str] = frozenset()
    provider_call_id: str | None = None
    origin: bool = False
    run_references: frozenset[tuple[str, str]] = frozenset()
    from_text: bool = False


class PageRecordingGate:
    """Which spans of one page are served without recordings, asked once.

    ``span_metadata``, when given, holds each row's span metadata in the
    order of ``span_attributes``, and ``span_resources`` each row's resource
    attributes (read for the simulation origin mark and the runs it names
    only). ``span_evidence`` holds spans the page has no row of, as the
    evidence read extracts them (``SpanEvidence``): each is read as one span
    more. ``memo``, shared by several gates, answers every call, provider id,
    run, level and call URL already asked, so a gate built for one more span
    of a primed page asks nothing.
    """

    def __init__(
        self,
        organization,
        span_attributes: Iterable[Any],
        extra_call_ids: Iterable[Any] = (),
        provider_call_ids: Iterable[Any] = (),
        *,
        span_metadata: Iterable[Any] | None = None,
        span_resources: Iterable[Any] = (),
        span_evidence: Iterable[SpanEvidence] = (),
        memo: dict | None = None,
    ):
        # Looked up on the module, so a stand-in for a lookup is seen here.
        from simulate.utils import recording_visibility

        self._organization = organization
        self._memo = {} if memo is None else memo
        rows = list(span_attributes or ())
        metadata = list(span_metadata) if span_metadata is not None else []
        resources = list(span_resources or ())
        # Held, so the id of each is not reused while the gate is.
        self._evidence = list(span_evidence or ())
        # The links of each attributes object, read once per page; the
        # object is held with them, so its id is not reused meanwhile.
        self._links: dict[int, tuple[Any, frozenset, Any]] = {}
        call_ids: set[str] = set()
        provider_ids: set[str] = set()
        # Each origin-marked span: its identity, the runs it names, its
        # links and its provider call id.
        marked: list[tuple[int, set[tuple[str, str]], frozenset, str | None]] = []
        for index, attributes in enumerate(rows):
            row_metadata = metadata[index] if index < len(metadata) else None
            links, provider_call_id = span_call_links(attributes, metadata=row_metadata)
            refs = _marked_runs(
                attributes,
                row_metadata,
                resources[index] if index < len(resources) else None,
            )
            if refs is not None:
                marked.append(
                    (id(attributes), refs, links, _stripped(provider_call_id))
                )
            if isinstance(attributes, dict):
                # Its metadata's links included, so a later call that passes
                # the attributes alone still reads them.
                self._links[id(attributes)] = (attributes, links, provider_call_id)
            call_ids.update(links)
            if provider := _stripped(provider_call_id):
                provider_ids.add(provider)
        for element in self._evidence:
            call_ids.update(element.links)
            provider = _stripped(element.provider_call_id)
            if provider:
                provider_ids.add(provider)
            if element.origin:
                marked.append(
                    (id(element), set(element.run_references), element.links, provider)
                )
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
            self._withheld: set[str] = (
                recording_visibility.withheld_linked_call_ids(
                    call_ids, organization, self._memo
                )
                if call_ids
                else set()
            )
            kept, resolved = _recorded_runs(
                organization,
                {ref for _, refs, _, _ in marked for ref in refs},
                self._memo,
            )
        # Run references are checked on every marked span. Without a matched
        # call, the origin alone cannot establish a level; a scoped run
        # reference can, and conflicting references must all allow it. With a
        # matched call, an origin with no reference, or a reference naming no
        # run of the organization, leaves the call to decide, but a run of the
        # organization that keeps no recordings withholds the span and its
        # matched calls, so the calls' own recording URLs are left out too.
        self._withheld_marks: set[int] = set()
        for identity, refs, links, provider in marked:
            matched = set(self._by_provider_id.get(provider or "") or ())
            matched.update(
                link
                for link in links
                if self._memo.get(recording_visibility._linked_key(link, organization))
            )
            if not matched:
                if not refs or not refs <= kept:
                    self._withheld_marks.add(identity)
            elif refs & (resolved - kept):
                self._withheld.update(matched)
        # The recording URLs of each attributes object, read once per page.
        self._source_urls: dict[int, tuple[Any, frozenset]] = {}
        # The withheld calls' own recording URLs, read on first use.
        self._call_urls: dict[str, frozenset] | None = None

    @property
    def withholds_any(self) -> bool:
        """Whether any span of the page is served without recordings."""
        return bool(self._withheld or self._withheld_marks)

    @property
    def withholds_every_url(self) -> bool:
        """Whether a span withheld on the page is served with no URL at all.

        Where the organization is unknown, a span that names a call is
        withheld, but the call cannot be looked up, so its own recording
        URLs (``call_urls``) cannot be read and may be held by the span
        under a key that names no recording. Such a span is then served
        with every URL in it left out (``without_urls``), recording or not.
        So is a marked span no call of the organization matches: its
        recordings cannot be told from its other URLs.
        """
        return bool(self._withheld_marks) or (
            self._organization is None and self.withholds_any
        )

    def _omit_all_urls(self, attributes: Any) -> bool:
        # With no attributable call, its recording aliases cannot be resolved.
        return self._organization is None or id(attributes) in self._withheld_marks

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
        return id(span_attributes) in self._withheld_marks or bool(
            self._withheld_calls(
                span_attributes, call_execution_id, provider_call_id, metadata
            )
        )

    def evidence_withholds(self, element: SpanEvidence) -> bool:
        """Whether a span read as ``element`` (one of ``span_evidence``) is
        served without recordings: by its mark, by any of its links, or by
        its provider call id."""
        if id(element) in self._withheld_marks:
            return True
        return bool(self._withheld_calls(None, element.links, element.provider_call_id))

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
        its linked calls' own recording URLs included, and those cut out of
        its free text where it quotes them.

        Read before any preview cuts them, so a raw provider payload held as
        text is still whole and can be read. Served with no URL at all where
        the organization is unknown, or where a marked span matches no call
        (``withholds_every_url``).
        """
        from simulate.utils.recording_visibility import (
            without_recordings,
            without_urls,
        )

        if not isinstance(span_attributes, dict):
            return span_attributes
        withheld = self._withheld_calls(span_attributes, metadata=metadata)
        if not withheld and id(span_attributes) not in self._withheld_marks:
            return span_attributes
        urls = self._urls_of(span_attributes) | self.call_urls(withheld)
        served = _text_leaves_without(without_recordings(span_attributes, urls), urls)
        return without_urls(served) if self._omit_all_urls(span_attributes) else served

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
        the withheld linked calls hold themselves (``call_urls``), and cut
        out of the payload's free text too. Served with no URL at all where
        the organization is unknown, or where a marked span matches no call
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
        if withheld or id(span_attributes) in self._withheld_marks:
            urls = (
                recording_urls_in(payload)
                | self._urls_of(span_attributes)
                | self.call_urls(withheld)
            )
            withhold_span_payload(payload, urls=urls)
            _payload_text_without(payload, urls)
            if self._omit_all_urls(span_attributes):
                withhold_every_url(payload)
        return payload

    def withhold_all(self, payload: dict, source: Any = None) -> dict:
        """``payload``, one call's whole detail, without recordings.

        For a payload every span of which belongs to the one call the page
        is about: the recording URLs of ``payload``, of ``source`` and of
        every withheld call of the page are left out
        (``withhold_span_payload``) and cut out of its free text, and every
        URL where the organization is unknown or a marked span matches no
        call (``withholds_every_url``). Changes it in place.
        """
        from simulate.utils.recording_visibility import (
            recording_urls_in,
            withhold_every_url,
            withhold_span_payload,
        )

        urls = recording_urls_in(payload) | recording_urls_in(source)
        urls |= self.call_urls()
        withhold_span_payload(payload, urls=urls)
        _payload_text_without(payload, urls)
        if self.withholds_every_url:
            withhold_every_url(payload)
        return payload


def strict_mode_value(value: Any) -> Any:
    """``value`` as a withheld trace serves it, in strict mode: every entry
    that names a recording and holds a URL left out, and every other URL
    left out too, recording or not (``without_urls``). The one strict-mode
    rule of every trace-wide surface."""
    from simulate.utils.recording_visibility import EVERY_URL_KEYS, without_recordings

    return without_recordings(value, EVERY_URL_KEYS)


def strict_mode_payload(payload: dict) -> dict:
    """``payload`` as a withheld trace serves it, in strict mode: its
    recording fields read empty (``withhold_span_payload``) and no URL is
    left in it at all (``withhold_every_url``). The one strict-mode rule of
    every trace-wide surface. Changes it in place and returns it."""
    from simulate.utils.recording_visibility import (
        EVERY_URL_KEYS,
        recording_urls_in,
        withhold_every_url,
        withhold_span_payload,
    )

    withhold_span_payload(payload, urls=EVERY_URL_KEYS | recording_urls_in(payload))
    return withhold_every_url(payload)


def served_alike_in_strict_mode(value: Any) -> bool:
    """Whether strict mode leaves ``value`` as it is: ``strict_mode_payload``
    of a copy of a dict, ``strict_mode_value`` of a copy of anything else,
    equals it. Such a value is served the same whatever its trace's
    recording verdict, so it needs none. A value too deep to copy or compare
    needs one."""
    try:
        if isinstance(value, dict):
            return bool(strict_mode_payload(copy.deepcopy(value)) == value)
        return bool(strict_mode_value(copy.deepcopy(value)) == value)
    except RecursionError:
        return False


def verdict_free_trace_keys(
    rows: Iterable[tuple[TraceKey | None, bool]],
) -> tuple[frozenset[TraceKey], bool]:
    """From each row's ``(trace key, needs a verdict)``: the traces no row of
    which needs a verdict, and whether any row needs one. A row with no trace
    key always needs one: it is gated by its own links."""
    free: set[TraceKey] = set()
    held: set[TraceKey] = set()
    any_needed = False
    for key, needs_verdict in rows:
        if key is None or needs_verdict:
            any_needed = True
            if key is not None:
                held.add(key)
        else:
            free.add(key)
    return frozenset(free - held), any_needed


# --- The evidence read -----------------------------------------------------------

# Bounds of the evidence read, set from a run that measured the read at these
# bounds. Each is read when a read runs, so a test can set it low.
#
# The most distinct span tuples a trace's evidence may hold; more withholds
# the trace.
EVIDENCE_CAP: int = 256
# The most physical rows of one trace the read counts and reads; a trace over
# it is served in strict mode and not read.
EVIDENCE_MAX_ROWS: int = 100_100
# The most rows the evidence statements of one read take together; the
# largest traces are set aside in strict mode until the rest fits.
EVIDENCE_PAGE_ROWS: int = 100_100
# The most rows one evidence statement takes; at least EVIDENCE_MAX_ROWS, so a
# trace within the bound always fits one statement.
EVIDENCE_BATCH_ROWS: int = 100_100
# The session list's page probe read cap (``max_rows_to_read``).
EVIDENCE_PROBE_READ_ROWS: int = 25_000_000
# The per-query caps of every probe and evidence statement; a detail's
# candidate probe is sent at half the memory cap
# (``capped_candidate_probe_statement``).
EVIDENCE_MAX_BYTES_TO_READ: int = 4 * 1024**3
EVIDENCE_MAX_MEMORY_USAGE: int = 2 * 1024**3
EVIDENCE_MAX_RESULT_BYTES: int = 64 * 1024**2
# The most bytes of one statement's text, its inlined keys included: well
# below ClickHouse's max_query_size (256 KiB).
EVIDENCE_STATEMENT_BYTES: int = 128 * 1024

# Why a trace is served in strict mode without a gate verdict.
STRICT_OVER_BOUND = "over_bound"
STRICT_PAGE_BUDGET = "page_budget"
STRICT_CAP_OVERRUN = "cap_overrun"
STRICT_OVERFLOW = "overflow"
STRICT_NO_ROWS = "no_rows"

# How ClickHouse names a statement's own memory limit in a
# MEMORY_LIMIT_EXCEEDED error: "Query memory limit exceeded" on the servers this
# runs on (measured), "Memory limit (for query) exceeded" on older ones. The
# server's total and a user's limit share the code but are named otherwise.
_PER_QUERY_MEMORY_LIMITS = (
    "Query memory limit exceeded",
    "Memory limit (for query) exceeded",
)

# A trace by its ``(project_id, trace_id)``, as ``trace_evidence_key`` reads it.
TraceKey = tuple[str, str]

# ``execute(sql, params, settings, timeout_ms)`` runs one statement and
# returns its rows as dicts. It sends ``settings`` as they are, merged with no
# setting of its caller, and stops the statement at ``timeout_ms``
# (``evidence_execute``).
EvidenceExecute = Callable[
    [str, dict[str, Any], dict[str, Any], int], list[dict[str, Any]]
]


class TraceEvidenceUnavailable(RuntimeError):
    """The evidence read failed, ran out of time, or found no row of a trace
    the page holds, so no verdict was reached.

    The read it serves is unavailable: a caller answers it with its
    unavailable path, never with the rows as they would be without the gate.
    """


class TraceEvidenceLaneDeclined(TraceEvidenceUnavailable):
    """No evidence read was sent: the client's server keeps its own read-only
    mode, which drops the statement's caps. A standing lane setting, not a
    transient failure, so a retry would be refused the same way.
    """


@dataclass(frozen=True)
class TraceEvidence:
    """What the evidence read decided for each trace of its scope.

    ``elements`` holds, by ``TraceKey``, each trace read within the bounds:
    its distinct span tuples (``SpanEvidence``), none where no row of it
    names anything. ``strict`` holds each trace served in strict mode with
    no gate verdict, with its reason (``STRICT_*``). A session page scope
    (``SessionPageScope``) also fills ``session_traces``, the traces of each
    session of the page, and ``strict_sessions``, the sessions served in
    strict mode as a whole.
    """

    elements: Mapping[TraceKey, tuple[SpanEvidence, ...]] = field(default_factory=dict)
    strict: Mapping[TraceKey, str] = field(default_factory=dict)
    session_traces: Mapping[str, frozenset[TraceKey]] = field(default_factory=dict)
    strict_sessions: frozenset[str] = frozenset()


@runtime_checkable
class SessionPageScope(Protocol):
    """The scope of a session list page, whose trace keys are derived inside
    its own statements (built by the session list). ``read_trace_evidence``
    hands it the caller's executor and deadline."""

    def read_evidence(
        self, *, execute: EvidenceExecute, deadline: ReadDeadline
    ) -> TraceEvidence: ...


def _key_text(value) -> str:
    """``value`` as text, a UUID in its one canonical spelling."""
    text = str(value)
    try:
        return str(uuid.UUID(text))
    except (TypeError, ValueError):
        return text


def trace_evidence_key(project_id: Any, trace_id: Any) -> TraceKey:
    """A trace's key in ``TraceEvidence``: its project id in its canonical
    UUID spelling, and its trace id as stored."""
    return (_key_text(project_id), str(trace_id))


def _normal_key(key: Any) -> TraceKey | None:
    if key is None:
        return None
    project_id, trace_id = key
    return trace_evidence_key(project_id, trace_id)


def is_cap_overrun(exc: BaseException) -> bool:
    """Whether ``exc`` is a statement's own per-query cap overrun.

    Only ``TOO_MANY_BYTES``, ``TOO_MANY_ROWS`` and ``TOO_MANY_ROWS_OR_BYTES``,
    and ``MEMORY_LIMIT_EXCEEDED`` where its text names the per-query limit
    (``Query memory limit exceeded``, or ``Memory limit (for query) exceeded``
    on older servers). The server's total or a user's
    memory limit, a deadline and every other error are not: they take the
    surface's unavailable path.
    """
    from clickhouse_driver.errors import ErrorCodes

    from tracer.services.clickhouse.read_budget import _clickhouse_error_code

    if not isinstance(exc, Exception):
        return False
    code = _clickhouse_error_code(exc)
    if code in (
        int(ErrorCodes.TOO_MANY_BYTES),
        int(ErrorCodes.TOO_MANY_ROWS),
        int(ErrorCodes.TOO_MANY_ROWS_OR_BYTES),
    ):
        return True
    if code != int(ErrorCodes.MEMORY_LIMIT_EXCEEDED):
        return False
    text = str(exc)
    return any(wording in text for wording in _PER_QUERY_MEMORY_LIMITS)


def evidence_statement_settings(result_rows: int) -> dict[str, Any]:
    """The settings of one probe or evidence statement: its own, merged with
    no setting of the caller. One thread, its own read, memory and result
    caps, ``max_result_rows`` of ``result_rows`` (the keys it lists),
    ``throw`` for the read, leaf-read, result and timeout overflow modes, and
    ``final`` off so every stored version is read regardless of the server
    profile."""
    return {
        "max_threads": 1,
        "max_bytes_to_read": EVIDENCE_MAX_BYTES_TO_READ,
        "max_memory_usage": EVIDENCE_MAX_MEMORY_USAGE,
        "max_result_bytes": EVIDENCE_MAX_RESULT_BYTES,
        "max_result_rows": max(1, int(result_rows)),
        "read_overflow_mode": "throw",
        "read_overflow_mode_leaf": "throw",
        "result_overflow_mode": "throw",
        "timeout_overflow_mode": "throw",
        "timeout_overflow_mode_leaf": "throw",
        "final": 0,
        # One JSON parser for the validity check and every extraction.
        "allow_simdjson": 1,
        # A row that names nothing is not decoded.
        "short_circuit_function_evaluation": "force_enable",
    }


def probe_statement_settings(
    result_rows: int, *, max_rows_to_read: int | None = None
) -> dict[str, Any]:
    """``evidence_statement_settings`` of a probe, with its read cap where
    it has one (the session list's page probe)."""
    settings = evidence_statement_settings(result_rows)
    if max_rows_to_read is not None:
        settings["max_rows_to_read"] = int(max_rows_to_read)
    return settings


# Settings the read path keeps itself, which a statement's own clause never
# carries: the read-only mode and the statement's time limit.
_READ_PATH_SETTINGS = frozenset({"readonly", "max_execution_time"})


def _setting_word(text: str) -> bool:
    """Whether ``text`` is a setting name or a word value: lower-case ASCII
    letters and underscores only."""
    return (
        bool(text)
        and text.isascii()
        and text == text.lower()
        and text.replace("_", "").isalpha()
    )


def _settings_clause(settings: Mapping[str, Any]) -> str:
    """``settings`` as a statement's own ``SETTINGS`` clause, each verbatim.

    Only setting names and whole-number or word values are written, so the
    clause holds nothing a caller typed; anything else, and the read path's
    own read-only mode or time limit, raises."""
    parts: list[str] = []
    for name, raw in settings.items():
        if not isinstance(name, str) or not _setting_word(name):
            raise ValueError("unexpected evidence setting")
        if name in _READ_PATH_SETTINGS:
            raise ValueError("evidence setting kept by the read path")
        value = int(raw) if isinstance(raw, bool) else raw
        if isinstance(value, int):
            parts.append(f"{name} = {value}")
        elif isinstance(value, str) and _setting_word(value):
            parts.append(f"{name} = '{value}'")
        else:
            raise ValueError("unexpected evidence setting value")
    if not parts:
        raise ValueError("evidence statement without settings")
    return "SETTINGS " + ", ".join(parts)


@lru_cache(maxsize=64)
def _holds_settings_clause(sql: str) -> bool:
    """Whether ``sql`` holds a top-level ``SETTINGS`` clause of its own.
    Asked once per statement text: the statements are built from a few
    templates, and the scan reads every character."""
    from tracer.services.clickhouse.server_readonly import without_query_settings

    return without_query_settings(sql) != sql


def _require_own_settings_honoured(client: Any) -> None:
    """Raise ``TraceEvidenceLaneDeclined`` (a ``TraceEvidenceUnavailable``)
    where ``client`` keeps its server's read-only mode, which drops a
    statement's own settings."""
    if getattr(client, "server_enforced_readonly", False):
        logger.warning("trace_evidence_read_lane_declined")
        raise TraceEvidenceLaneDeclined("evidence caps need a client that sends them")


def evidence_execute(
    sql: str, params: dict[str, Any], settings: dict[str, Any], timeout_ms: int
) -> list[dict[str, Any]]:
    """Run one probe or evidence statement on the trace store.

    Outside the application read policy, which drops a statement's own read
    and result caps (``application_read_settings``), on the client's guarded
    read: its admission and transport wall, ``readonly`` 2, and
    ``timeout_ms`` as the statement's ``max_execution_time``, under the
    client's ceiling. That read drops ``max_rows_to_read`` and holds every
    other cap to the client's own ceiling, so ``settings`` also travel
    verbatim in the statement's own ``SETTINGS`` clause
    (``_settings_clause``), which the server applies over them. Keys stay
    bound parameters. A statement that holds a clause of its own is
    refused. Returns its rows as dicts.

    A client whose server keeps the read-only mode itself drops a statement's
    own settings, so the evidence caps would not apply: nothing is sent and
    ``TraceEvidenceUnavailable`` is raised. The ClickHouse user running
    evidence statements must not have any row policy attached to the spans
    table, as row policies filter rows without appearing in query settings.
    """
    from tracer.services.clickhouse.application_read_policy import (
        application_read_context,
    )
    from tracer.services.clickhouse.v2.query_service import get_v2_query_client

    if _holds_settings_clause(sql):
        raise ValueError("evidence statement holds its own settings")
    statement = f"{sql}\n{_settings_clause(settings)}"
    client = get_v2_query_client()
    _require_own_settings_honoured(client)
    with application_read_context(False):
        rows, columns, _ = client.execute_read(
            statement, params, timeout_ms=timeout_ms, settings=settings
        )
        names = [
            column[0] if isinstance(column, tuple) else column for column in columns
        ]
        result = [dict(zip(names, row, strict=False)) for row in rows]
        reports_settings = "ev_read_overflow" in sql
        if not reports_settings:
            return result
        if result:
            for row_dict in result:
                _require_row_settings_safe(row_dict, require_present=True)
            return result
        check_sql = (
            f"SELECT {_statement_setting_scalar_columns_sql()}\n"
            f"{_settings_clause(settings)}"
        )
        check_rows, check_cols, _ = client.execute_read(
            check_sql, {}, timeout_ms=timeout_ms, settings=settings
        )
    check_names = [
        column[0] if isinstance(column, tuple) else column for column in check_cols
    ]
    if not check_rows:
        raise TraceEvidenceUnavailable("trace evidence setting check returned no rows")
    for check_row in check_rows:
        _require_row_settings_safe(
            dict(zip(check_names, check_row, strict=False)), require_present=True
        )
    return result


# --- Evidence SQL, generated from the link resolver's constants ------------------


def _sql_text(value: str) -> str:
    """``value`` as a ClickHouse string literal."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _sql_array(values: Iterable[str]) -> str:
    return "[" + ", ".join(_sql_text(value) for value in values) + "]"


def _json_raw(doc: str, path: Sequence[str]) -> str:
    """The trimmed raw JSON token at ``path`` of ``doc``, ``''`` where absent."""
    if not path:
        return f"trimBoth(JSONExtractRaw({doc}))"
    args = doc + ", " + ", ".join(_sql_text(part) for part in path)
    return f"trimBoth(JSONExtractRaw({args}))"


def _raw_to_text(raw: str) -> str:
    """A trimmed raw JSON token as ``str(value)`` reads it, ``''`` for absent
    or null."""
    return (
        f"multiIf({raw} IN ('', 'null'), '', "
        f"{raw} = 'true', 'True', "
        f"{raw} = 'false', 'False', "
        f"startsWith({raw}, '\"'), JSONExtractString({raw}), "
        f"{raw})"
    )


def _raw_truthy(raw: str) -> str:
    """Whether a trimmed raw JSON token is truthy, as ``bool(value)`` reads it."""
    return (
        f"multiIf({raw} IN ('', 'null', 'false', '\"\"'), toUInt8(0), "
        f"{raw} = 'true', toUInt8(1), "
        f"startsWith({raw}, '\"'), toUInt8(1), "
        f"startsWith({raw}, '[') OR startsWith({raw}, '{{'), "
        f"toUInt8(JSONLength({raw}) > 0), "
        f"toUInt8(toFloat64OrZero({raw}) != 0))"
    )


def _raw_truthy_text(raw: str) -> str:
    """A trimmed raw JSON token as ``str(value)`` when truthy, else ``''``."""
    return (
        f"multiIf({raw} IN ('', 'null', 'false', '\"\"'), '', "
        f"{raw} = 'true', 'True', "
        f"startsWith({raw}, '\"'), JSONExtractString({raw}), "
        f"startsWith({raw}, '[') OR startsWith({raw}, '{{'), "
        f"if(JSONLength({raw}) > 0, {raw}, ''), "
        f"if(toFloat64OrZero({raw}) != 0, {raw}, ''))"
    )


def _attr_map_text(key: str) -> str:
    """The typed-map value of ``key`` as ``str(value)`` reads it:
    ``attrs_bool`` over ``attrs_number`` over ``attrs_string``."""
    k = _sql_text(key)
    return (
        f"multiIf(mapContains(attrs_bool, {k}), "
        f"if(attrs_bool[{k}] != 0, 'True', 'False'), "
        f"mapContains(attrs_number, {k}), toString(attrs_number[{k}]), "
        f"attrs_string[{k}])"
    )


def _attr_map_truthy(key: str) -> str:
    """Whether the typed-map value of ``key`` is truthy."""
    k = _sql_text(key)
    return (
        f"multiIf(mapContains(attrs_bool, {k}), attrs_bool[{k}] != 0, "
        f"mapContains(attrs_number, {k}), attrs_number[{k}] != 0, "
        f"attrs_string[{k}] != '')"
    )


def _attr_map_truthy_text(key: str) -> str:
    """The typed-map value of ``key`` as ``str(value)`` when truthy, else ``''``."""
    k = _sql_text(key)
    return (
        f"multiIf(mapContains(attrs_bool, {k}), "
        f"if(attrs_bool[{k}] != 0, 'True', ''), "
        f"mapContains(attrs_number, {k}), "
        f"if(attrs_number[{k}] != 0, toString(attrs_number[{k}]), ''), "
        f"attrs_string[{k}])"
    )


def _container_pair_sql(xo_expr: str, key: str, flag: str) -> str:
    """``(raw_from_extra, map_text)`` for one container attribute ``key``."""
    k = _sql_text(key)
    map_text = (
        f"if(mapContains(attrs_bool, {k}) OR mapContains(attrs_number, {k}), "
        f"'', if({flag}, attrs_string[{k}], ''))"
    )
    return f"tuple({_json_raw(xo_expr, (key,))}, {map_text})"


def _named(name: str) -> str:
    """Whether the key or JSON path ``name`` is a link spelling or a
    ``fi.simulator.`` or ``fi.simulation.`` key."""
    return (
        f"(has({_sql_array(SIMULATOR_CALL_EXECUTION_KEYS)}, {name}) "
        f"OR startsWith({name}, {_sql_text(_LINK_PREFIX)}) "
        f"OR startsWith({name}, {_sql_text(_MARK_PREFIX)}))"
    )


def recording_resource_path_sql() -> str:
    """Whether a resource path selects this span's resource attributes to read."""
    return f"arrayExists(ev_path -> {_named('ev_path')}, JSONAllPaths(resource_attrs))"


# Tokens that select a JSON text value to decode: each link spelling, bare,
# and the nested ``"simulator"`` and ``"simulation"`` object keys.
_TEXT_TOKENS = tuple(
    dict.fromkeys(
        (
            *SIMULATOR_CALL_EXECUTION_KEYS,
            *_NESTED_LINK_KEYS,
            f'"{_NESTED_LINK_PARENT[-1]}"',
            f'"{_MARK_PARENT[-1]}"',
        )
    )
)
# ``attributes_extra`` also holds the flat marks and the raw provider log.
_EXTRA_TOKENS_WITHOUT_RAW_LOG = (*_TEXT_TOKENS, _MARK_PREFIX)
_EXTRA_TOKENS = (*_EXTRA_TOKENS_WITHOUT_RAW_LOG, f'"{_RAW_LOG_KEY}"')
# The top-level span attributes the resolver reads; a row decided from its
# text hands these over with its ``attributes_extra``.
_ATTRIBUTE_KEYS = tuple(
    dict.fromkeys(
        (
            *SIMULATOR_CALL_EXECUTION_KEYS,
            _EVAL_ATTRIBUTES_KEY,
            _RAW_LOG_KEY,
            _METADATA_KEY,
            _MARK_PREFIX + _MARK_ORIGIN,
            *(_MARK_PREFIX + run_field for run_field in _RUN_REFERENCE_FIELDS),
        )
    )
)
# Trajectory READY-mode surface contract: simulation_recordings SQL reads only
# these non-content metadata/link keys from ``attributes_extra``, never the
# promoted LLM input/output payload keys compacted into ``trajectory_items``.
TRAJECTORY_ATTRIBUTES_EXTRA_KEYS: tuple[str, ...] = _ATTRIBUTE_KEYS


def assert_recording_attributes_not_promoted(promoted_keys: Iterable[str]) -> None:
    """Verify none of the ``attributes_extra`` keys read by recording SQL are
    compacted by trajectory promotion; fail closed with a non-retryable
    ``TrajectoryHydrationUnavailable`` if any key ever overlaps."""
    overlap = set(TRAJECTORY_ATTRIBUTES_EXTRA_KEYS).intersection(promoted_keys)
    if overlap:
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        raise TrajectoryHydrationUnavailable("logical_recording_attributes_unsupported")


# The containers decoded, by the alias suffix of their columns.
_CONTAINERS = (
    ("eval", _EVAL_ATTRIBUTES_KEY, "ev_c_s_eval"),
    ("raw", _RAW_LOG_KEY, "ev_c_s_raw"),
    ("meta", _METADATA_KEY, "ev_c_s_meta"),
)
# One element of a trace's evidence: links, provider call id, origin, run
# references, then, for a row decided from its text, a flag and its typed
# attributes and ``attributes_extra`` text.
_ELEMENT_TYPE = (
    "Tuple(Array(String), String, UInt8, Array(Tuple(String, String)), UInt8, "
    "Array(Tuple(String, String)), Array(Tuple(String, Float64)), "
    "Array(Tuple(String, UInt8)), String)"
)
_ELEMENT_FIELDS = 9
_REFERENCE_ARRAY = "Array(Tuple(String, String))"


def _fallback_pairs(column: str, value_type: str) -> str:
    """The entries of a typed map the link resolver reads, for a row decided
    from its text (``ev_fb``); none for any other row."""
    keys = _sql_array(_ATTRIBUTE_KEYS)
    pairs = (
        f"arrayFilter(ev_kv -> has({keys}, tupleElement(ev_kv, 1)), "
        f"arrayZip(mapKeys({column}), mapValues({column})))"
    )
    array_type = f"Array(Tuple(String, {value_type}))"
    return f"if(ev_fb, CAST({pairs}, '{array_type}'), CAST([], '{array_type}'))"


def _trim_json_sql(expression: str) -> str:
    """Remove the four JSON whitespace characters before testing a token prefix."""
    return f"trim(BOTH ' \\t\\n\\r' FROM {expression})"


def _ev_x_dec_sql() -> str:
    """For ``ev_x``, ``(object, rejected)``: the JSON object it holds
    (``'{}'`` for none) and whether invalid text holds a ``{``."""
    return (
        "multiIf("
        "ev_x = '', tuple('{}', toUInt8(0)), "
        "NOT isValidJSON(ev_x), tuple('{}', toUInt8(position(ev_x, '{') > 0)), "
        "startsWith(ev_x, '{'), tuple(ev_x, toUInt8(0)), "
        "tuple('{}', toUInt8(0)))"
    )


def _ev_dec1_sql(xo_expr: str) -> str:
    """First-pass decode of the three container attributes into
    ``Array(Tuple(object, inner_string, rejected))``."""
    pairs = ", ".join(
        _container_pair_sql(xo_expr, key, flag) for _, key, flag in _CONTAINERS
    )
    container = (
        "multiIf(tupleElement(ev_p, 1) != '', "
        "multiIf(startsWith(tupleElement(ev_p, 1), '{'), tupleElement(ev_p, 1), "
        "startsWith(tupleElement(ev_p, 1), '\"') AND ev_c_x, "
        "JSONExtractString(tupleElement(ev_p, 1)), ''), "
        "tupleElement(ev_p, 2))"
    )
    raw_text = f"arrayMap(ev_p -> {_trim_json_sql(container)}, [{pairs}])"
    inner = _trim_json_sql("JSONExtractString(ev_c)")
    first_pass = (
        "arrayMap(ev_c -> multiIf("
        "ev_c = '', tuple('{}', '', toUInt8(0)), "
        "NOT isValidJSON(ev_c), tuple('{}', '', toUInt8(position(ev_c, '{') > 0)), "
        "startsWith(ev_c, '{'), tuple(ev_c, '', toUInt8(0)), "
        "startsWith(ev_c, '\"'), "
        f"tuple('{{}}', {inner}, toUInt8(0)), "
        f"tuple('{{}}', '', toUInt8(0))), {raw_text})"
    )
    empty = ", ".join("tuple('{}', '', toUInt8(0))" for _ in _CONTAINERS)
    return f"if(ev_a_cand, {first_pass}, [{empty}])"


def _ev_dec2_sql() -> str:
    """Second-pass decode of ``ev_dec1`` into ``Array(Tuple(object, rejected))``."""
    second_pass = (
        "arrayMap(ev_p -> multiIf("
        "tupleElement(ev_p, 2) = '', "
        "tuple(tupleElement(ev_p, 1), tupleElement(ev_p, 3)), "
        "NOT isValidJSON(tupleElement(ev_p, 2)), "
        "tuple('{}', toUInt8(position(tupleElement(ev_p, 2), '{') > 0)), "
        "startsWith(tupleElement(ev_p, 2), '{'), "
        "tuple(tupleElement(ev_p, 2), toUInt8(0)), "
        "tuple('{}', toUInt8(0))), ev_dec1)"
    )
    empty = ", ".join("tuple('{}', toUInt8(0))" for _ in _CONTAINERS)
    return f"if(ev_a_cand, {second_pass}, [{empty}])"


def _ev_fb_sql() -> str:
    rejected = " OR ".join(
        f"tupleElement(arrayElement(ev_dec, {index}), 2)"
        for index in range(1, len(_CONTAINERS) + 1)
    )
    return f"toUInt8(ev_a_cand AND (ev_xbad OR {rejected}))"


def _ev_links_sql() -> str:
    """Distinct sorted links from attributes, containers, and metadata."""
    attr_flat = ", ".join(
        f"tuple({_json_raw('ev_xo', (key,))}, {_attr_map_text(key)})"
        for key in SIMULATOR_CALL_EXECUTION_KEYS
    )
    doc_flat_items = ", ".join(
        f"tuple({_json_raw('ev_doc', (key,))}, '')"
        for key in SIMULATOR_CALL_EXECUTION_KEYS
    )
    flat_pairs = (
        f"arrayConcat(if(ev_fb, CAST([], '{_REFERENCE_ARRAY}'), [{attr_flat}]), "
        f"arrayFlatten(arrayMap(ev_doc -> [{doc_flat_items}], "
        "if(ev_fb, [ev_m], [ev_o_eval, ev_o_raw, ev_o_meta, ev_m]))))"
    )
    flat_links = (
        "arrayMap(ev_p -> if(tupleElement(ev_p, 1) != '', "
        f"{_raw_to_text('tupleElement(ev_p, 1)')}, tupleElement(ev_p, 2)), "
        f"{flat_pairs})"
    )
    nested_items = ", ".join(
        _json_raw("ev_doc", (*_NESTED_LINK_PARENT, key)) for key in _NESTED_LINK_KEYS
    )
    nested_links = (
        f"arrayMap(ev_v -> {_raw_truthy_text('ev_v')}, "
        f"arrayFlatten(arrayMap(ev_doc -> [{nested_items}], "
        "if(ev_fb, [ev_m], [ev_xo, ev_o_eval, ev_o_raw, ev_o_meta, ev_m]))))"
    )
    links = (
        "arraySort(arrayDistinct(arrayFilter(ev_link -> ev_link != '', "
        f"arrayConcat({flat_links}, {nested_links}))))"
    )
    return f"if(ev_cand, {links}, emptyArrayString())"


def _ev_provider_sql() -> str:
    """First non-empty provider call id from ``ev_o_raw``, or ``''``."""
    raw_items = ", ".join(
        _json_raw("ev_o_raw", (key,)) for key in PROVIDER_CALL_ID_KEYS
    )
    provider = (
        "arrayFirst(ev_id -> ev_id != '', "
        f"arrayMap(ev_v -> {_raw_to_text('ev_v')}, [{raw_items}]))"
    )
    return f"if(ev_cand AND NOT ev_fb, {provider}, '')"


def _ev_origin_sql() -> str:
    """Whether attributes, metadata, or resource_attrs carry the origin mark."""
    origin_key = _MARK_PREFIX + _MARK_ORIGIN
    nested_origin = (*_MARK_PARENT, _MARK_ORIGIN)
    map_origin = (
        f"if({_json_raw('ev_xo', (origin_key,))} != '', toUInt8(0), "
        f"{_attr_map_truthy(origin_key)})"
    )
    xo_origins = (
        f"[{_json_raw('ev_xo', (origin_key,))}, {_json_raw('ev_xo', nested_origin)}]"
    )
    doc_origins = (
        f"[{_json_raw('ev_doc', (origin_key,))}, {_json_raw('ev_doc', nested_origin)}]"
    )
    json_origin = (
        f"arrayExists(ev_v -> {_raw_truthy('ev_v')}, "
        f"arrayConcat(if(ev_fb, emptyArrayString(), {xo_origins}), "
        f"arrayFlatten(arrayMap(ev_doc -> {doc_origins}, [ev_m, ev_r]))))"
    )
    return f"toUInt8(ev_cand AND ((NOT ev_fb AND {map_origin}) OR {json_origin}))"


def _ev_refs_sql() -> str:
    """Distinct sorted run references when ``ev_origin`` or ``ev_fb`` is set."""
    attr_items = []
    doc_items = []
    for run_field in _RUN_REFERENCE_FIELDS:
        field_lit = _sql_text(run_field)
        flat = _MARK_PREFIX + run_field
        nested = (*_MARK_PARENT, run_field)
        attr_items.append(
            f"tuple({field_lit}, {_json_raw('ev_xo', (flat,))}, "
            f"{_attr_map_truthy_text(flat)})"
        )
        attr_items.append(f"tuple({field_lit}, {_json_raw('ev_xo', nested)}, '')")
        doc_items.append(f"tuple({field_lit}, {_json_raw('ev_doc', (flat,))}, '')")
        doc_items.append(f"tuple({field_lit}, {_json_raw('ev_doc', nested)}, '')")
    triple_array = "Array(Tuple(String, String, String))"
    all_items = (
        f"arrayConcat(if(ev_fb, CAST([], '{triple_array}'), "
        f"[{', '.join(attr_items)}]), "
        f"arrayFlatten(arrayMap(ev_doc -> [{', '.join(doc_items)}], [ev_m, ev_r])))"
    )
    resolved = (
        "arrayMap(ev_p -> tuple(tupleElement(ev_p, 1), "
        "if(tupleElement(ev_p, 2) != '', "
        f"{_raw_truthy_text('tupleElement(ev_p, 2)')}, tupleElement(ev_p, 3))), "
        f"{all_items})"
    )
    empty_refs = f"CAST([], '{_REFERENCE_ARRAY}')"
    return (
        "if(ev_cand AND (ev_origin OR ev_fb), "
        "arraySort(arrayDistinct(arrayFilter("
        f"ev_ref -> tupleElement(ev_ref, 2) != '', {resolved}))), {empty_refs})"
    )


def _ev_e_sql() -> str:
    return (
        "toUInt8(ev_cand AND "
        "(ev_fb OR notEmpty(ev_links) OR ev_provider != '' OR ev_origin))"
    )


def _ev_element_sql() -> str:
    empty = f"CAST(tuple([], '', 0, [], 0, [], [], [], ''), '{_ELEMENT_TYPE}')"
    element = (
        "CAST(tuple(ev_links, ev_provider, ev_origin, "
        f"{_ev_refs_sql()}, ev_fb, "
        f"{_fallback_pairs('attrs_string', 'String')}, "
        f"{_fallback_pairs('attrs_number', 'Float64')}, "
        f"{_fallback_pairs('attrs_bool', 'UInt8')}, "
        f"if(ev_fb, attributes_extra, '')), '{_ELEMENT_TYPE}')"
    )
    return f"if(ev_cand, {element}, {empty})"


def _select_stage(columns: Sequence[str], source: str) -> str:
    projected = ",\n    ".join(columns)
    return "\n".join(("SELECT", f"    {projected}", source))


def evidence_row_select_sql(source_sql: str) -> str:
    """Staged ``SELECT`` projecting ``(project_id, trace_id, ev_e, ev_element)``
    over ``source_sql``, computing each intermediate column once rather than
    re-expanding ``WITH`` aliases across aggregates and lambdas."""
    base_cols = (
        "project_id",
        "trace_id",
        "attrs_string",
        "attrs_number",
        "attrs_bool",
        "attributes_extra",
    )
    container_flags = ("ev_c_x", "ev_c_s_eval", "ev_c_s_meta", "ev_c_s_raw")
    candidates = evidence_candidate_aliases()
    candidate_map = dict(candidates)
    leaf_candidates = [
        (name, expr)
        for name, expr in candidates
        if name not in ("ev_a_cand", "ev_cand")
    ]
    cand_expr = candidate_map["ev_cand"]
    a_cand_expr = candidate_map.get("ev_a_cand", cand_expr)
    cand_carry = [
        name
        for name, _ in leaf_candidates
        if name not in container_flags
        and re.search(rf"\b{re.escape(name)}\b", cand_expr)
    ]

    stage = _select_stage(
        [
            *base_cols,
            "metadata",
            "resource_attrs",
            *(f"{expr} AS {name}" for name, expr in leaf_candidates),
        ],
        source_sql,
    )
    stage = _select_stage(
        [
            *base_cols,
            *container_flags,
            *cand_carry,
            f"toUInt8({a_cand_expr}) AS ev_a_cand",
            f"if({a_cand_expr}, {_trim_json_sql('attributes_extra')}, '') AS ev_x",
            "if(ev_c_m, toJSONString(metadata), '{}') AS ev_m",
            "if(ev_c_r, toJSONString(resource_attrs), '{}') AS ev_r",
        ],
        f"FROM (\n{stage}\n)",
    )
    stage = _select_stage(
        [
            *base_cols,
            *container_flags,
            "ev_a_cand",
            f"toUInt8({cand_expr}) AS ev_cand",
            "ev_m",
            "ev_r",
            f"{_ev_x_dec_sql()} AS ev_x_dec",
        ],
        f"FROM (\n{stage}\n)",
    )
    stage = _select_stage(
        [
            *base_cols,
            "ev_a_cand",
            "ev_cand",
            "ev_m",
            "ev_r",
            "tupleElement(ev_x_dec, 1) AS ev_xo",
            "tupleElement(ev_x_dec, 2) AS ev_xbad",
            f"{_ev_dec1_sql('tupleElement(ev_x_dec, 1)')} AS ev_dec1",
        ],
        f"FROM (\n{stage}\n)",
    )
    stage = _select_stage(
        [
            *base_cols,
            "ev_a_cand",
            "ev_cand",
            "ev_m",
            "ev_r",
            "ev_xo",
            "ev_xbad",
            f"{_ev_dec2_sql()} AS ev_dec",
        ],
        f"FROM (\n{stage}\n)",
    )
    stage = _select_stage(
        [
            *base_cols,
            "ev_cand",
            "ev_m",
            "ev_r",
            "ev_xo",
            *(
                f"tupleElement(arrayElement(ev_dec, {index}), 1) AS ev_o_{suffix}"
                for index, (suffix, _, _) in enumerate(_CONTAINERS, start=1)
            ),
            f"{_ev_fb_sql()} AS ev_fb",
        ],
        f"FROM (\n{stage}\n)",
    )
    stage = _select_stage(
        [
            *base_cols,
            "ev_cand",
            "ev_fb",
            "ev_xo",
            "ev_m",
            "ev_r",
            f"{_ev_links_sql()} AS ev_links",
            f"{_ev_provider_sql()} AS ev_provider",
            f"{_ev_origin_sql()} AS ev_origin",
        ],
        f"FROM (\n{stage}\n)",
    )
    return _select_stage(
        [
            "project_id",
            "trace_id",
            f"{_ev_e_sql()} AS ev_e",
            f"{_ev_element_sql()} AS ev_element",
        ],
        f"FROM (\n{stage}\n)",
    )


def _let(names: Sequence[str], values: Sequence[str], body: str) -> str:
    """``body`` with each of ``names`` bound to its value, computed once."""
    head = names[0] if len(names) == 1 else "(" + ", ".join(names) + ")"
    arrays = ", ".join(f"[{value}]" for value in values)
    return f"arrayElement(arrayMap({head} -> {body}, {arrays}), 1)"


def _alias_row_sql() -> str:
    """Bounded single-SELECT row tuple ``(ev_e, ev_element)`` for callers of
    ``evidence_aliases_sql`` (avoids recursive ``WITH`` alias expansion)."""
    leaf = f"tuple({_ev_e_sql()}, {_ev_element_sql()})"
    with_fields = _let(
        ["ev_links", "ev_provider", "ev_origin"],
        [_ev_links_sql(), _ev_provider_sql(), _ev_origin_sql()],
        leaf,
    )
    with_unpacked = _let(
        [*(f"ev_o_{suffix}" for suffix, _, _ in _CONTAINERS), "ev_fb"],
        [
            *(
                f"tupleElement(arrayElement(ev_dec, {index}), 1)"
                for index in range(1, len(_CONTAINERS) + 1)
            ),
            _ev_fb_sql(),
        ],
        with_fields,
    )
    with_dec2 = _let(["ev_dec"], [_ev_dec2_sql()], with_unpacked)
    with_dec1 = _let(["ev_dec1"], [_ev_dec1_sql("ev_xo")], with_dec2)
    with_xo = _let(
        ["ev_xo", "ev_xbad"],
        ["tupleElement(ev_x_dec, 1)", "tupleElement(ev_x_dec, 2)"],
        with_dec1,
    )
    with_x_dec = _let(["ev_x_dec"], [_ev_x_dec_sql()], with_xo)
    return _let(
        ["ev_x", "ev_m", "ev_r"],
        [
            f"if(ev_a_cand, {_trim_json_sql('attributes_extra')}, '')",
            "if(ev_c_m, toJSONString(metadata), '{}')",
            "if(ev_c_r, toJSONString(resource_attrs), '{}')",
        ],
        with_x_dec,
    )


# Every column of ``spans`` the evidence statement reads (``evidence_statement``):
# its keys, the typed attribute maps, ``attributes_extra``, ``metadata`` and
# ``resource_attrs``. The detail's candidate probe reads each of them whole
# (``candidate_probe_statement``), so it reads at least the bytes that
# statement reads.
EVIDENCE_COLUMNS: tuple[str, ...] = (
    "project_id",
    "trace_id",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
    "attributes_extra",
    "metadata",
    "resource_attrs",
)


def evidence_candidate_aliases(
    *, provider_ids: bool = True
) -> tuple[tuple[str, str], ...]:
    """The candidate test of the evidence read: ``WITH`` aliases as
    ``(name, expression)`` pairs, in order, ending in ``ev_cand``, whether a
    row is one the read decodes.

    A row is a candidate where a typed map key is a link spelling or a
    ``fi.simulator.``/``fi.simulation.`` key; a ``metadata`` or
    ``resource_attrs`` path is one; ``attributes_extra``, or the
    ``eval_attributes`` or ``metadata`` attribute text, holds a token; or,
    when ``provider_ids`` is true, it has a ``raw_log`` attribute (when
    ``provider_ids`` is false, ``raw_log`` selects a row only where its text
    holds a direct link or simulation-mark token). The one source of the
    test: the staged evidence statement (``evidence_row_select_sql``), the
    alias form (``evidence_aliases_sql``), and the detail's candidate probe
    (``candidate_probe_statement``) are all built from it.
    """
    key_test = _named("ev_key")
    text_tokens = _sql_array(_TEXT_TOKENS)
    extra_tokens = _EXTRA_TOKENS if provider_ids else _EXTRA_TOKENS_WITHOUT_RAW_LOG
    raw_test = (
        f"mapContains(attrs_string, {_sql_text(_RAW_LOG_KEY)})"
        if provider_ids
        else f"multiSearchAny(attrs_string[{_sql_text(_RAW_LOG_KEY)}], {text_tokens})"
    )
    path_test = _named("ev_path")
    return (
        (
            "ev_c_keys",
            " OR ".join(
                f"arrayExists(ev_key -> {key_test}, mapKeys({column}))"
                for column in ("attrs_string", "attrs_number", "attrs_bool")
            ),
        ),
        ("ev_c_x", f"multiSearchAny(attributes_extra, {_sql_array(extra_tokens)})"),
        (
            "ev_c_s_eval",
            f"multiSearchAny(attrs_string[{_sql_text(_EVAL_ATTRIBUTES_KEY)}], "
            f"{text_tokens})",
        ),
        (
            "ev_c_s_meta",
            f"multiSearchAny(attrs_string[{_sql_text(_METADATA_KEY)}], {text_tokens})",
        ),
        ("ev_c_s_raw", raw_test),
        ("ev_c_m", f"arrayExists(ev_path -> {path_test}, JSONAllPaths(metadata))"),
        ("ev_c_r", recording_resource_path_sql()),
        (
            "ev_a_cand",
            "ev_c_keys OR ev_c_x OR ev_c_s_eval OR ev_c_s_meta OR ev_c_s_raw",
        ),
        ("ev_cand", "ev_a_cand OR ev_c_m OR ev_c_r"),
    )


def _aliases_sql(aliases: Iterable[tuple[str, str]]) -> str:
    """``aliases``, ``(name, expression)`` pairs, as the ``WITH`` list of a
    statement, in order."""
    return ",\n    ".join(f"{expression} AS {name}" for name, expression in aliases)


@lru_cache(maxsize=1)
def evidence_aliases_sql() -> str:
    """Test-only ``WITH`` aliases for comparing the two evidence query forms.

    Production trace and session reads use ``evidence_row_select_sql``.
    The candidate test of the read (``evidence_candidate_aliases``), then
    ``ev_e`` (whether the row names a link, a provider call id or the origin
    mark, or holds a value the store cannot read as JSON) and ``ev_element``
    (its tuple, ``_ELEMENT_TYPE``). A row is decoded only where the candidate
    test selects it (``ev_cand``).
    """
    empty = f"CAST(tuple([], '', 0, [], 0, [], [], [], ''), '{_ELEMENT_TYPE}')"
    # The texts of a row are read and decoded only where a candidate selects
    # it; every value used more than once is bound once (``_let``).
    aliases = (
        *evidence_candidate_aliases(),
        ("ev_out", f"if(ev_cand, {_alias_row_sql()}, tuple(toUInt8(0), {empty}))"),
        ("ev_e", "tupleElement(ev_out, 1) = 1"),
        ("ev_element", "tupleElement(ev_out, 2)"),
    )
    return _aliases_sql(aliases)


def evidence_aggregates_sql(cap: int) -> str:
    """The evidence columns of a statement grouped by trace, over ``ev_e`` and
    ``ev_element``: ``evidence_rows`` (the rows that name anything) and
    ``evidence`` (at most ``cap`` + 1 distinct tuples)."""
    return (
        "countIf(ev_e) AS evidence_rows, "
        f"groupUniqArrayIf({int(cap) + 1})(ev_element, ev_e) AS evidence"
    )


# The keys a probe or evidence statement lists: the project and trace ids
# for the bloom and primary indexes, then the exact pairs. A pair no trace
# can have keeps the pair list a list of pairs whatever its length.
_KEY_FILTER = (
    "FROM spans\n"
    "PREWHERE project_id IN %(ev_projects)s AND trace_id IN %(ev_traces)s\n"
    "WHERE (toString(project_id), trace_id) IN %(ev_pairs)s\n"
    "GROUP BY project_id, trace_id"
)
# Keep the grouped template as the registered reader. The staged scan must
# stop exactly before its grouping clause.
_KEY_SCAN, _KEY_GROUP, _KEY_TAIL = _KEY_FILTER.partition("\nGROUP BY ")
if not _KEY_GROUP or _KEY_TAIL != "project_id, trace_id":
    raise ValueError("unexpected trace evidence grouping clause")
_KEY_COLUMNS = "toString(project_id) AS ev_project_id, trace_id AS ev_trace_id"


def _statement_setting_columns_sql() -> str:
    """Effective overflow and row-visibility setting columns reported by every
    grouped evidence statement (``PROBE_OVERFLOW_SETTINGS`` and
    ``PROBE_ROW_SETTINGS``)."""
    modes = (
        f"any(getSetting({_sql_text(setting)})) AS {name}"
        for name, setting in PROBE_OVERFLOW_SETTINGS
    )
    row_settings = (
        f"any({expression}) AS {name}" for name, expression in PROBE_ROW_SETTINGS
    )
    return ", ".join((*modes, *row_settings))


def _statement_setting_scalar_columns_sql() -> str:
    """Scalar form of ``_statement_setting_columns_sql`` for non-grouped
    evidence statements and empty-result setting verification."""
    modes = (
        f"getSetting({_sql_text(setting)}) AS {name}"
        for name, setting in PROBE_OVERFLOW_SETTINGS
    )
    row_settings = (
        f"{expression} AS {name}" for name, expression in PROBE_ROW_SETTINGS
    )
    return ", ".join((*modes, *row_settings))


def probe_statement() -> str:
    """The size probe: ``ev_rows``, the physical rows of each listed trace,
    every version included, read from the key columns only, along with the
    effective overflow and row-visibility settings."""
    return (
        f"SELECT {_KEY_COLUMNS}, count() AS ev_rows, "
        f"{_statement_setting_columns_sql()}\n{_KEY_FILTER}"
    )


def resource_mark_statement() -> str:
    """The resource mark probe: ``ev_resource_mark``, whether any physical
    row of each listed trace, every version included, has a resource path
    that is a simulation mark or link key (``recording_resource_path_sql``),
    read from the resource attribute column only, along with the effective
    overflow and row-visibility settings."""
    return (
        f"SELECT {_KEY_COLUMNS}, "
        f"max({recording_resource_path_sql()}) AS ev_resource_mark, "
        f"{_statement_setting_columns_sql()}\n{_KEY_FILTER}"
    )


# The overflow modes the candidate probe returns, each as ``(column,
# setting)``: those of the read limits, of the leaf read limits and of the
# time limit it runs under. Under any mode but ``throw``, a statement that
# reaches such a limit stops reading early and answers the rows it has read.
PROBE_OVERFLOW_SETTINGS: tuple[tuple[str, str], ...] = (
    ("ev_read_overflow", "read_overflow_mode"),
    ("ev_leaf_overflow", "read_overflow_mode_leaf"),
    ("ev_timeout_overflow", "timeout_overflow_mode"),
    ("ev_timeout_leaf_overflow", "timeout_overflow_mode_leaf"),
    ("ev_set_overflow", "set_overflow_mode"),
    ("ev_group_by_overflow", "group_by_overflow_mode"),
    ("ev_result_overflow", "result_overflow_mode"),
    ("ev_distinct_overflow", "distinct_overflow_mode"),
)


# The settings the candidate probe returns that can hide a stored row from a
# read, each as ``(column, expression)``: ``final``, under which a read sees
# only the latest version of each row, and ``additional_table_filters``, as
# text, under which it sees only the rows a filter keeps. Kept apart from the
# overflow modes, which are compared to ``throw``: each of these is compared
# to the value under which it hides no row (``_probe_rows_hidden``).
PROBE_ROW_SETTINGS: tuple[tuple[str, str], ...] = (
    ("ev_final", "getSetting('final')"),
    ("ev_table_filters", "toString(getSetting('additional_table_filters'))"),
    ("ev_limit", "getSetting('limit')"),
    ("ev_offset", "getSetting('offset')"),
    ("ev_result_filter", "toString(getSetting('additional_result_filter'))"),
)


@lru_cache(maxsize=2)
def candidate_probe_statement(*, provider_ids: bool = True) -> str:
    """The candidate probe of a detail: ``ev_candidate``, whether any
    physical row of each listed trace, every version included, is a
    candidate of the evidence read, by the read's own candidate test
    (``evidence_candidate_aliases``); ``ev_rows``, its physical rows, as the
    size probe counts them (``probe_statement``); ``ev_read``, a read of
    every column the evidence statement reads, each whole
    (``EVIDENCE_COLUMNS``), so the probe reads at least the bytes that
    statement reads; the overflow modes the probe runs under, each as the
    server applies it (``PROBE_OVERFLOW_SETTINGS``); and ``final`` and the
    table filters it runs under, each as the server applies it
    (``PROBE_ROW_SETTINGS``). One row per trace, every physical row of it
    read, with no row limit, time window or version collapse; no row is
    decoded."""
    # ``ignore`` reads its arguments and answers 0: each column is read, and
    # nothing of it is decoded or returned.
    read = ", ".join(EVIDENCE_COLUMNS)
    modes = ", ".join(
        f"any(getSetting({_sql_text(setting)})) AS {name}"
        for name, setting in PROBE_OVERFLOW_SETTINGS
    )
    row_settings = ", ".join(
        f"any({expression}) AS {name}" for name, expression in PROBE_ROW_SETTINGS
    )
    aliases = (
        evidence_candidate_aliases()
        if provider_ids
        else evidence_candidate_aliases(provider_ids=False)
    )
    return (
        f"WITH\n    {_aliases_sql(aliases)}\n"
        f"SELECT {_KEY_COLUMNS}, max(ev_cand) AS ev_candidate, "
        f"count() AS ev_rows, max(ignore({read})) AS ev_read, {modes}, "
        f"{row_settings}\n"
        f"{_KEY_FILTER}"
    )


def capped_candidate_probe_statement(*, provider_ids: bool = True) -> str:
    """``candidate_probe_statement`` as a detail sends it: under the settings
    of the evidence statement of one trace (``evidence_statement_settings``),
    its read and result caps included, at half its memory cap, written in
    its own ``SETTINGS`` clause (``_settings_clause``). The probe reads every
    column that statement reads, so it is meant to overrun the read cap
    wherever the statement would (see ``read_detail_trace_evidence``). An
    overrun of the probe's caps starts the read, so the
    lower memory cap only sends more traces to the read. The application
    read policy drops a statement's caps from the settings it is sent with
    (``application_read_settings``), not from its text, so the server
    applies the clause. A client that keeps its server's read-only mode
    drops the clause (``without_query_settings``) and sends the probe
    without it. Built at each call, so the caps are read as it is sent."""
    settings = {
        **evidence_statement_settings(1),
        "max_memory_usage": EVIDENCE_MAX_MEMORY_USAGE // 2,
    }
    return (
        f"{candidate_probe_statement(provider_ids=provider_ids)}\n"
        f"{_settings_clause(settings)}"
    )


def evidence_statement(cap: int) -> str:
    """The evidence statement over the listed traces: one row per trace,
    every physical row of it read, with no row limit, time window or
    version collapse, along with the effective overflow and row-visibility
    settings."""
    aggregates = evidence_aggregates_sql(cap)
    rows = evidence_row_select_sql(_KEY_SCAN)
    return "\n".join(
        (
            f"SELECT {_KEY_COLUMNS}, {aggregates}, {_statement_setting_columns_sql()}",
            f"FROM (\n{rows}\n)",
            "GROUP BY project_id, trace_id",
        )
    )


def _key_params(keys: Sequence[TraceKey]) -> dict[str, Any]:
    return {
        "ev_projects": tuple(dict.fromkeys(project for project, _ in keys)),
        "ev_traces": tuple(dict.fromkeys(trace for _, trace in keys)),
        "ev_pairs": (*keys, ("", "")),
    }


def _key_bytes(key: TraceKey) -> int:
    """At most the bytes ``key`` adds to a statement's text, inlined."""
    project_id, trace_id = key
    return 2 * (len(project_id.encode()) + len(trace_id.encode())) + 16


def _batches(
    keys: Sequence[TraceKey], counts: Mapping[TraceKey, int], statement: str
) -> list[list[TraceKey]]:
    """``keys`` in statements of at most ``EVIDENCE_BATCH_ROWS`` counted rows
    and ``EVIDENCE_STATEMENT_BYTES`` of text, in order."""
    room = EVIDENCE_STATEMENT_BYTES - len(statement.encode())
    batches: list[list[TraceKey]] = []
    current: list[TraceKey] = []
    rows = size = 0
    for key in keys:
        key_rows, key_size = counts.get(key, 0), _key_bytes(key)
        if current and (
            rows + key_rows > EVIDENCE_BATCH_ROWS or size + key_size > room
        ):
            batches.append(current)
            current, rows, size = [], 0, 0
        current.append(key)
        rows += key_rows
        size += key_size
    if current:
        batches.append(current)
    return batches


def _statement_overran(
    statement: str,
    keys: Sequence[TraceKey],
    settings: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    kind: str,
) -> bool:
    """Run ``statement`` over ``keys`` into ``rows``; ``True`` where it
    overran a per-query cap (``is_cap_overrun``). Any other failure is
    raised."""
    try:
        rows.extend(
            execute(statement, _key_params(keys), settings, deadline.remaining_ms())
        )
    except Exception as exc:  # noqa: BLE001 - only a cap overrun is kept
        if not is_cap_overrun(exc):
            raise
        logger.info(
            "trace_evidence_cap_overrun",
            statement=kind,
            keys=len(keys),
            error_type=type(exc).__name__,
        )
        return True
    return False


def _run_batches(
    batches: Sequence[Sequence[TraceKey]],
    statement: str,
    settings_of: Callable[[int], dict[str, Any]],
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    kind: str,
) -> tuple[list[dict[str, Any]], set[TraceKey]]:
    """The rows of ``statement`` over each batch, and the keys whose own
    one-trace statement overran a per-query cap. A batch of several keys
    that overruns one is read again one trace at a time, under the same
    deadline."""
    rows: list[dict[str, Any]] = []
    overrun: set[TraceKey] = set()
    for batch in batches:
        if not _statement_overran(
            statement,
            batch,
            settings_of(len(batch)),
            rows,
            execute=execute,
            deadline=deadline,
            kind=kind,
        ):
            continue
        if len(batch) == 1:
            overrun.add(batch[0])
            continue
        for key in batch:
            if _statement_overran(
                statement,
                [key],
                settings_of(1),
                rows,
                execute=execute,
                deadline=deadline,
                kind=kind,
            ):
                overrun.add(key)
    return rows, overrun


def _row_key(row: Mapping[str, Any]) -> TraceKey:
    return trace_evidence_key(row["ev_project_id"], row["ev_trace_id"])


def span_evidence_of(item: Any) -> SpanEvidence:
    """One element of a trace's ``evidence`` (``_ELEMENT_TYPE``) as a span.

    A row the store decoded hands over what it names. A row holding a value
    the store cannot read as JSON is decided here, by the link resolver, from
    its typed attributes and ``attributes_extra`` text, as
    ``merged_row_span_attributes`` merges them, joined to what its metadata
    and resource attributes name.
    """
    from simulate.utils.recording_visibility import canonical_call_id
    from tracer.services.clickhouse.v2.span_reader import merge_span_attributes

    values = list(item.values()) if isinstance(item, Mapping) else list(item)
    if len(values) != _ELEMENT_FIELDS:
        raise ValueError("unexpected evidence element")
    (
        links,
        provider,
        origin,
        references,
        from_text,
        strings,
        numbers,
        flags,
        extra,
    ) = values
    found = {
        call_id
        for link in links or ()
        if (call_id := canonical_call_id(link)) is not None
    }
    provider_call_id = _stripped(provider)
    marked = bool(origin)
    refs = {(str(name), str(value)) for name, value in references or ()}
    if from_text:
        attributes = merge_span_attributes(
            dict(strings or ()), dict(numbers or ()), dict(flags or ()), extra or ""
        )
        text_links, text_provider = span_call_links(attributes)
        text_marked, text_refs = _mark_and_runs(attributes)
        found.update(text_links)
        provider_call_id = _stripped(text_provider)
        marked = marked or text_marked
        refs.update(text_refs)
    return SpanEvidence(
        links=frozenset(found),
        provider_call_id=provider_call_id,
        origin=marked,
        run_references=frozenset(refs) if marked else frozenset(),
        from_text=bool(from_text),
    )


def evidence_row_elements(row: Mapping[str, Any]) -> tuple[SpanEvidence, ...] | str:
    """The evidence of one trace's row (``evidence_rows``, ``evidence``): its
    span tuples, none where no row of it names anything, or
    ``STRICT_OVERFLOW`` where it holds more than ``EVIDENCE_CAP``. A row
    without either column raises: it decides nothing."""
    rows, items = int(row["evidence_rows"]), list(row["evidence"])
    if rows == 0 and not items:
        return ()
    if not items or len(items) > EVIDENCE_CAP:
        return STRICT_OVERFLOW
    return tuple(span_evidence_of(item) for item in items)


def _sized(
    counts: Mapping[TraceKey, int], *, page_budget: bool
) -> tuple[list[TraceKey], dict[TraceKey, str]]:
    """The keys to read, in order, and those set aside in strict mode: each
    over ``EVIDENCE_MAX_ROWS``, then, with ``page_budget``, the largest until
    the rest fit ``EVIDENCE_PAGE_ROWS`` (most rows first, ties by key), so
    every retry of a page sets aside the same keys."""
    strict = {
        key: STRICT_OVER_BOUND
        for key, rows in counts.items()
        if rows > EVIDENCE_MAX_ROWS
    }
    rest = sorted(
        (key for key in counts if key not in strict),
        key=lambda key: (-counts[key], key),
    )
    if page_budget:
        total = sum(counts[key] for key in rest)
        while rest and total > EVIDENCE_PAGE_ROWS:
            key = rest.pop(0)
            strict[key] = STRICT_PAGE_BUDGET
            total -= counts[key]
    return sorted(rest), strict


def _with_missing(
    elements: dict[TraceKey, tuple[SpanEvidence, ...]],
    strict: dict[TraceKey, str],
    missing_keys: Sequence[TraceKey],
    missing: Literal["unavailable", "strict"],
) -> TraceEvidence:
    if missing_keys:
        logger.warning("trace_evidence_row_missing", keys=len(missing_keys))
        if missing != "strict":
            raise TraceEvidenceUnavailable("trace evidence row missing")
        strict.update(dict.fromkeys(missing_keys, STRICT_NO_ROWS))
    return TraceEvidence(elements=elements, strict=strict)


def read_counted_trace_evidence(
    counts: Mapping[TraceKey, int],
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    missing: Literal["unavailable", "strict"] = "unavailable",
    page_budget: bool = True,
) -> TraceEvidence:
    """The evidence of traces whose physical rows are already counted
    (``counts``, by ``trace_evidence_key``), after the size rules (``_sized``;
    the page budget only with ``page_budget``).

    The keys are read in statements of at most ``EVIDENCE_BATCH_ROWS``
    counted rows; a statement of several traces that overruns a per-query
    cap is read again one trace at a time, and a trace whose own statement
    overruns one is served in strict mode. A trace the statements return no
    row of raises ``TraceEvidenceUnavailable``, or, with ``missing`` of
    ``"strict"``, is served in strict mode.
    """
    keys, strict = _sized(counts, page_budget=page_budget)
    if strict:
        logger.info("trace_evidence_set_aside", keys=len(strict))
    cap = EVIDENCE_CAP
    statement = evidence_statement(cap)
    rows, overrun = _run_batches(
        _batches(keys, counts, statement),
        statement,
        evidence_statement_settings,
        execute=execute,
        deadline=deadline,
        kind="evidence",
    )
    strict.update(dict.fromkeys(overrun, STRICT_CAP_OVERRUN))
    elements: dict[TraceKey, tuple[SpanEvidence, ...]] = {}
    wanted = set(keys)
    for row in rows:
        _require_row_settings_safe(row)
        key = _row_key(row)
        if key not in wanted or key in strict:
            continue
        found = evidence_row_elements(row)
        if isinstance(found, str):
            strict[key] = found
        else:
            elements[key] = found
    missing_keys = [key for key in keys if key not in elements and key not in strict]
    return _with_missing(elements, strict, missing_keys, missing)


def _scope_keys(scope: Iterable[Any]) -> list[TraceKey]:
    keys = (_normal_key(item) for item in scope)
    return list(dict.fromkeys(key for key in keys if key is not None))


def _read_key_evidence(
    scope: Iterable[Any],
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    missing: Literal["unavailable", "strict"],
    memo: dict | None,
) -> TraceEvidence:
    elements: dict[TraceKey, tuple[SpanEvidence, ...]] = {}
    strict: dict[TraceKey, str] = {}
    todo: list[TraceKey] = []
    for key in _scope_keys(scope):
        known = memo.get(("trace_evidence", key)) if memo is not None else None
        if isinstance(known, str):
            strict[key] = known
        elif isinstance(known, tuple):
            elements[key] = known
        else:
            todo.append(key)
    if todo:
        probe = probe_statement()
        rows, overrun = _run_batches(
            _batches(todo, {}, probe),
            probe,
            probe_statement_settings,
            execute=execute,
            deadline=deadline,
            kind="probe",
        )
        wanted = set(todo)
        for row in rows:
            _require_row_settings_safe(row)
        counts = {
            key: int(row["ev_rows"])
            for row in rows
            if (key := _row_key(row)) in wanted and key not in overrun
        }
        read = read_counted_trace_evidence(
            counts, execute=execute, deadline=deadline, missing="strict"
        )
        found_strict = {**dict.fromkeys(overrun, STRICT_CAP_OVERRUN), **read.strict}
        for key, reason in found_strict.items():
            if reason != STRICT_NO_ROWS:
                strict[key] = reason
        elements.update(read.elements)
        if memo is not None:
            for key in todo:
                if key in read.elements:
                    memo[("trace_evidence", key)] = read.elements[key]
                elif key in strict:
                    memo[("trace_evidence", key)] = strict[key]
    missing_keys = [key for key in todo if key not in elements and key not in strict]
    return _with_missing(elements, strict, missing_keys, missing)


def read_trace_evidence(
    scope: Iterable[Any] | SessionPageScope,
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    missing: Literal["unavailable", "strict"] = "unavailable",
    memo: dict | None = None,
) -> TraceEvidence:
    """The evidence of every trace of ``scope``, for its recording verdict.

    ``scope`` is the ``(project_id, trace_id)`` keys of a page (span-derived
    surfaces and trace headers), or a session page scope
    (``SessionPageScope``), which reads itself with ``execute`` and
    ``deadline``. Every statement runs with ``execute``
    (``EvidenceExecute``), under its own settings
    (``evidence_statement_settings``), each sent with what is left of
    ``deadline``.

    A size probe counts each trace's physical rows. A trace over
    ``EVIDENCE_MAX_ROWS``, or set aside by ``EVIDENCE_PAGE_ROWS``, is served
    in strict mode and not read; the rest are read whole, every version of
    every row, and each trace returns the distinct tuples of what its rows
    name (``SpanEvidence``), or none. A trace with more than ``EVIDENCE_CAP``
    tuples, or whose own statement overruns a per-query cap
    (``is_cap_overrun``), is served in strict mode too (``TraceEvidence``
    ``strict``). A trace the probe or the statements return no row of raises
    ``TraceEvidenceUnavailable``, or, with ``missing`` of ``"strict"`` (the
    trace headers), is served in strict mode. ``memo``, shared by the pages
    of one request, answers each trace already read.

    A deadline, a server-wide limit, a ClickHouse error or any other
    failure raises ``TraceEvidenceUnavailable``: no verdict is reached.
    Asks no Postgres lookup, so it may run off the request thread.
    """
    try:
        if isinstance(scope, SessionPageScope):
            return scope.read_evidence(execute=execute, deadline=deadline)
        return _read_key_evidence(
            scope, execute=execute, deadline=deadline, missing=missing, memo=memo
        )
    except TraceEvidenceUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - no verdict: the read is unavailable
        logger.warning("trace_evidence_unavailable", error_type=type(exc).__name__)
        raise TraceEvidenceUnavailable("trace evidence unavailable") from exc


def _names_a_call(evidence: TraceEvidence) -> bool:
    return any(
        element.links or _stripped(element.provider_call_id) or element.origin
        for found in evidence.elements.values()
        for element in found
    )


def read_page_trace_evidence(
    spans: Iterable[tuple[Any, ...]],
    page_keys: Iterable[Any],
    verdict_free_keys: Iterable[Any] = (),
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    missing: Literal["unavailable", "strict"] = "unavailable",
    memo: dict | None = None,
) -> TraceEvidence:
    """The evidence of a page's traces (``read_trace_evidence``), leaving
    out, where it can, the traces no row of which needs a verdict.

    ``spans`` are the page's own rows, as ``spans_name_a_link`` reads them,
    ``page_keys`` its traces and ``verdict_free_keys`` those every row of
    which strict mode leaves as it is (``served_alike_in_strict_mode``).
    Where a row of the page names a call or a mark, every trace is read in
    one read, as without them. Otherwise the other traces are read first,
    and the verdict-free ones in a second read, under the same deadline and
    memo, only where the first names a call, a provider call id or an origin
    mark: a mark on a verdict-free trace may then withhold a call another
    row's trace names. A verdict-free trace left unread has no verdict, so
    the gate serves its rows in strict mode, which leaves them as they are.
    """
    keys = _scope_keys(page_keys)
    free = set(_scope_keys(verdict_free_keys))

    def read(scope: list[TraceKey]) -> TraceEvidence:
        return read_trace_evidence(
            scope, execute=execute, deadline=deadline, missing=missing, memo=memo
        )

    if not free or spans_name_a_link(spans, provider_ids=True):
        return read(keys)
    first = read([key for key in keys if key not in free])
    rest = [key for key in keys if key in free]
    if not rest or not _names_a_call(first):
        return first
    second = read(rest)
    return TraceEvidence(
        elements={**first.elements, **second.elements},
        strict={**first.strict, **second.strict},
    )


def read_resource_marked_traces(
    keys: Iterable[Any], *, execute: EvidenceExecute, deadline: ReadDeadline
) -> frozenset[TraceKey]:
    """The traces among ``keys`` that any physical row of which has a
    resource path that is a simulation mark or link key.

    One bounded statement per batch of keys (``resource_mark_statement``),
    under the settings of a probe (``probe_statement_settings``) and what is
    left of ``deadline``, as the size probe of the evidence read is sent. A
    trace whose statement overruns a per-query cap is answered as marked: it
    starts the evidence read, which sets it aside in strict mode. A deadline,
    a ClickHouse error or any other failure raises
    ``TraceEvidenceUnavailable``: no answer is reached, and the page is never
    served as if no trace were marked. Asks no Postgres lookup.
    """
    todo = _scope_keys(keys)
    if not todo:
        return frozenset()
    statement = resource_mark_statement()
    try:
        rows, overrun = _run_batches(
            _batches(todo, {}, statement),
            statement,
            probe_statement_settings,
            execute=execute,
            deadline=deadline,
            kind="resource_mark",
        )
        wanted = set(todo)
        for row in rows:
            _require_row_settings_safe(row)
        marked = {
            key
            for row in rows
            if (key := _row_key(row)) in wanted and bool(row["ev_resource_mark"])
        }
    except Exception as exc:  # noqa: BLE001 - no answer: the read is unavailable
        logger.warning("resource_mark_unavailable", error_type=type(exc).__name__)
        raise TraceEvidenceUnavailable("trace resource marks unavailable") from exc
    return frozenset(marked | overrun)


@dataclass(frozen=True)
class DetailTraceEvidence:
    """What the evidence read decided for the one trace of a detail
    (``read_detail_trace_evidence``).

    ``elements`` are the distinct span tuples of every stored row of the trace
    (``SpanEvidence``), none where the read did not run or no row names
    anything; ``strict`` is set where the trace is served in strict mode
    without a gate verdict (over the evidence bounds, a cap overrun, or more
    tuples than the read keeps).
    """

    elements: tuple[SpanEvidence, ...] = ()
    strict: bool = False


def _probe_may_stop_early(row: Mapping[str, Any]) -> bool:
    """Whether the candidate probe's ``row`` says it ran under an overflow
    mode other than ``throw`` (``PROBE_OVERFLOW_SETTINGS``), under which it
    may have stopped reading before it read every row of the trace. Every
    mode is read first, so a row without one of them raises ``KeyError``."""
    modes = [str(row[name]) for name, _ in PROBE_OVERFLOW_SETTINGS]
    return any(mode != "throw" for mode in modes)


# The texts of no table filter: the empty map as ``toString`` writes it
# (``{}``), and the empty text, the setting's default as it is declared.
_NO_TABLE_FILTERS = ("{}", "")


def _final_is_off(value: Any) -> bool:
    """Whether ``value``, ``final`` as the probe returns it, is off: ``False``,
    ``0``, ``"0"`` or ``"false"``, each of its own type, as the driver may
    return the setting (a bool or an integer) or its text. No other value is,
    so ``0.0``, ``None`` and ``"False"`` are not."""
    if type(value) is bool:
        return value is False
    if type(value) is int:
        return value == 0
    return type(value) is str and value in ("0", "false")


def _zero_setting(value: Any) -> bool:
    """Whether ``value``, a numeric limit or offset setting as the probe
    returns it, is zero: ``0`` or ``"0"``, each of its own type. No other
    value is, so ``False``, ``0.0`` and ``None`` are not."""
    if type(value) is int:
        return value == 0
    return type(value) is str and value == "0"


def _probe_rows_hidden(row: Mapping[str, Any]) -> bool:
    """Whether the candidate probe's ``row`` says it ran with a setting that
    can hide a stored row of the trace from it (``PROBE_ROW_SETTINGS``):
    ``final`` other than off (``_final_is_off``), any table filter other than
    none (``_NO_TABLE_FILTERS``), a non-zero ``limit`` or ``offset``
    (``_zero_setting``), or a non-empty ``additional_result_filter``. Every
    setting is read first, so a row without one of them raises ``KeyError``."""
    final, filters, limit, offset, result_filter = [
        row[name] for name, _ in PROBE_ROW_SETTINGS
    ]
    no_filters = type(filters) is str and filters in _NO_TABLE_FILTERS
    no_result_filter = type(result_filter) is str and result_filter == ""
    return not (
        _final_is_off(final)
        and no_filters
        and _zero_setting(limit)
        and _zero_setting(offset)
        and no_result_filter
    )


_EFFECTIVE_SETTING_COLUMNS: frozenset[str] = frozenset(
    name for name, _ in (*PROBE_OVERFLOW_SETTINGS, *PROBE_ROW_SETTINGS)
)


def _require_row_settings_safe(
    row: Mapping[str, Any], *, require_present: bool = False
) -> None:
    """Raise ``TraceEvidenceUnavailable`` when a statement row reports an
    overflow mode other than ``throw`` or a row-hiding setting (``final``,
    ``additional_table_filters``, ``limit``, ``offset``,
    ``additional_result_filter``), or omits any of those columns."""
    if not require_present and not any(
        name in row for name in _EFFECTIVE_SETTING_COLUMNS
    ):
        return
    try:
        unsafe = _probe_may_stop_early(row) or _probe_rows_hidden(row)
    except KeyError as exc:
        logger.warning("trace_evidence_setting_column_missing", column=str(exc))
        raise TraceEvidenceUnavailable("trace evidence setting column missing") from exc
    if unsafe:
        logger.warning("trace_evidence_unsafe_server_settings")
        raise TraceEvidenceUnavailable(
            "trace evidence ran under hiding or stopping settings"
        )


def _detail_trace_needs_read(
    analytics: Any,
    key: TraceKey,
    deadline: ReadDeadline,
    *,
    provider_ids: bool = False,
) -> bool:
    """Whether the evidence read of the trace ``key`` runs, by one probe of
    every stored row of it, older and deleted versions included
    (``capped_candidate_probe_statement``): where a row is a candidate of the
    read; where the trace has more rows than the read takes, by the read's
    own size rules (``_sized``), so that the read serves it in strict mode
    unread; where the probe ran under an overflow mode other than ``throw``
    (``_probe_may_stop_early``), so that it may have stopped reading early;
    where it ran with ``final`` on or with any table filter
    (``_probe_rows_hidden``), so that a stored row may have been hidden from
    it; or where the probe, which reads every column of the read's
    statement (``EVIDENCE_COLUMNS``), overruns its own per-query caps, those
    of that statement at half its memory cap (``is_cap_overrun``), so that
    the read runs and serves it in strict mode where its own statement
    overruns its caps too. Each of those settings is read as the server
    applied it: one that neither the probe's clause nor the read policy sets
    (the leaf overflow modes, ``final`` and the table filters) is the server
    profile's on any client, and on a client that sends no settings every
    one of them is.

    Sent as a detail sends its other statements (``read_trace_detail``):
    through ``analytics.execute_ch_query``, with the detail's read settings,
    after the wall is checked, and with what is left of ``deadline`` as the
    time the server is asked to stop it at (``server_execution_cap_ms``). A
    client that keeps its server's read-only mode runs it too, without its
    settings, its caps or that limit. A probe that fails, runs out of time,
    hits any other budget, or returns no row of the trace (which has stored
    rows) or a row without its count, one of its overflow modes, ``final``
    or the table filters raises ``TraceDetailReadUnavailable``
    (``recording_evidence_unavailable``): no answer is reached, and the read
    is never skipped for it. Asks no Postgres lookup.
    """
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        _QUERY_TIMEOUT_MS,
        _READ_SETTINGS,
        TraceDetailReadUnavailable,
    )

    try:
        remaining_ms = deadline.remaining_ms(_QUERY_TIMEOUT_MS)
        result = analytics.execute_ch_query(
            capped_candidate_probe_statement(provider_ids=provider_ids),
            _key_params([key]),
            timeout_ms=remaining_ms,
            settings={**_READ_SETTINGS, "max_result_rows": 2},
            server_execution_cap_ms=remaining_ms,
        )
        # Every value of a row is read, none skipped for another's answer, so
        # a row without one of them never answers.
        found = [
            (
                bool(row["ev_candidate"]),
                int(row["ev_rows"]),
                _probe_may_stop_early(row),
                _probe_rows_hidden(row),
            )
            for row in result.data or []
            if _row_key(row) == key
        ]
    except Exception as exc:  # noqa: BLE001 - only a cap overrun is an answer
        if is_cap_overrun(exc):
            # The read's own statement may overrun its own caps: it runs,
            # and serves the trace in strict mode where it does.
            logger.info(
                "detail_candidate_probe_cap_overrun", error_type=type(exc).__name__
            )
            return True
        logger.warning(
            "detail_candidate_probe_unavailable", error_type=type(exc).__name__
        )
        raise TraceDetailReadUnavailable("recording_evidence_unavailable") from exc
    if not found:
        # The trace has stored rows: a probe that returns none of them
        # reached no answer.
        logger.warning("detail_candidate_probe_found_no_row")
        raise TraceDetailReadUnavailable("recording_evidence_unavailable")
    # A trace over the read's bounds is served in strict mode by the read.
    counted = sum(rows for _, rows, _, _ in found)
    _, set_aside = _sized({key: counted}, page_budget=True)
    # A probe that may have stopped reading early, or from which a stored row
    # may have been hidden, cannot tell that no row is a candidate: the read
    # runs.
    stopped = any(early for _, _, early, _ in found)
    hidden = any(rows_hidden for _, _, _, rows_hidden in found)
    candidate = any(is_candidate for is_candidate, _, _, _ in found)
    return candidate or stopped or hidden or bool(set_aside)


def read_detail_trace_evidence(
    organization,
    spans: Iterable[tuple[Any, ...]],
    project_id: Any,
    trace_id: Any,
    *,
    unserved_rows: bool,
    deadline: ReadDeadline | Callable[[], ReadDeadline],
    analytics: Any,
    memo: dict | None = None,
) -> DetailTraceEvidence:
    """The evidence of every stored row of one trace, for a detail that serves
    only the latest version of each span: the trace detail, the span detail by
    its bare id and the voice call detail.

    The read runs only where the trace has a superseded or deleted stored row
    (``unserved_rows``), and is skipped only where neither the rows served,
    the organization nor a probe of every stored row starts it. ``spans`` are
    the ``(attributes, metadata)`` pairs or ``(attributes, metadata,
    resources)`` triples of the rows the detail serves, with the trace row's
    metadata where it adds one. Where one of them names a call or a
    simulation mark, or the organization has any simulation run or hosted
    job, or is unknown (``spans_may_link_a_call``, as the trace lists gate
    their read; its one query is kept in ``memo``), the read runs. Elsewhere
    the served rows cannot tell: they are the latest versions only, and an
    older or deleted row may still name a call or carry a mark, which the
    read withholds. One probe of every stored row of the trace, sent through
    ``analytics`` as the detail's other statements are, asks first
    (``_detail_trace_needs_read``). The read runs where a stored row, older
    and deleted versions included, is a candidate of it (its own candidate
    test, ``evidence_candidate_aliases``), where the trace has more rows than
    the read takes (``_sized``), where the probe overruns its own per-query
    caps, those of the read's statement at half its memory cap, which it is
    sent under except on a client that keeps its server's read-only mode,
    which sends it with none of them, where the probe ran under an overflow
    mode other than ``throw`` (which it returns, ``PROBE_OVERFLOW_SETTINGS``),
    so that a probe that may have stopped reading early is never taken for
    one that found nothing, and where it ran with ``final`` on or with any
    table filter (which it returns too, ``PROBE_ROW_SETTINGS``), either of
    which can hide a stored row from it; elsewhere it is skipped, nothing
    returned. The probe returns each of those settings as the server applies
    it: one that neither its clause nor the read policy sets (the leaf
    overflow modes, ``final`` and the table filters) is the server profile's
    on any client, and on a client that sends no settings every one of them
    is. The probe's byte and memory use is meant to be at least the read's
    (it reads every column the read's statement reads, ``EVIDENCE_COLUMNS``,
    under the read's byte cap and half its memory cap), so a trace the read
    would set aside for a cap is read; that this holds on every server is not
    shown.

    ``deadline`` is what is left of the detail's wall, or a function that
    starts it, called at most once and only where a statement (the probe or
    the read) is sent; the probe and the read share it. The wall is checked
    before the probe is sent, and the server is asked to stop the probe at
    what is left of it. A probe that fails, runs out of time or returns no
    row of the trace, and a read that fails, runs out of time or finds no
    row of the trace, raise ``TraceDetailReadUnavailable``
    (``recording_evidence_unavailable``). The read refuses a client that
    keeps its server's read-only mode (``evidence_execute``), so on such a
    store a trace the probe does not skip is unavailable too. A lookup of
    the organization's runs that fails raises ``RecordingLookupUnavailable``:
    the detail is unavailable either way, never served without the verdict.
    """
    if not unserved_rows:
        return DetailTraceEvidence()
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailReadUnavailable,
    )

    key = trace_evidence_key(project_id, trace_id)
    started: list[ReadDeadline] = []

    def wall() -> ReadDeadline:
        # The detail's wall starts once, at the first statement sent.
        if not started:
            started.append(deadline() if callable(deadline) else deadline)
        return started[0]

    # The rows served are the latest versions only: where they and the
    # organization start no read, one probe of every stored row checks first
    # for a candidate row, the row count against the read's bounds, an
    # overflow mode under which it may have stopped reading early, ``final``
    # or a table filter that may have hidden a row from it, and an overrun of
    # its own caps.
    linked = spans_may_link_a_call(organization, list(spans), memo)
    if not linked and not _detail_trace_needs_read(
        analytics, key, wall(), provider_ids=False
    ):
        return DetailTraceEvidence()
    try:
        evidence = read_trace_evidence([key], execute=evidence_execute, deadline=wall())
    except TraceEvidenceUnavailable as exc:
        raise TraceDetailReadUnavailable("recording_evidence_unavailable") from exc
    if key in evidence.strict:
        return DetailTraceEvidence(strict=True)
    return DetailTraceEvidence(elements=tuple(evidence.elements.get(key, ())))


def spans_name_a_link(
    spans: Iterable[tuple[Any, ...]], links_of=None, *, provider_ids: bool = False
) -> bool:
    """Whether a span names a call or a simulation mark.

    ``spans`` are ``(attributes, metadata)`` pairs or ``(attributes, metadata,
    resources)`` triples; the mark is read in the attributes and in the
    metadata, the origin mark with the runs it names included
    (``_marked_runs``), which reads the resource attributes too where a triple
    gives them. ``links_of(attributes, metadata)`` reads a
    span's links (``span_call_links`` unless given). A provider call id
    alone counts only with ``provider_ids``: it names a call only where the
    organization has one, which callers ask separately. Asks nothing.
    """
    from tracer.services.simulation_visibility import is_marked_span_attributes

    for attributes, meta, *rest in spans:
        resources = rest[0] if rest else None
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
            or _marked_runs(attributes, meta, resources) is not None
        ):
            return True
    return False


def spans_may_link_a_call(
    organization,
    spans: Iterable[tuple[Any, ...]],
    memo: dict | None = None,
    links_of=None,
) -> bool:
    """Whether the evidence read of a page's traces runs: whether a span of
    them, read or not, may link a call.

    ``True`` where one of ``spans``, ``(attributes, metadata)`` pairs or
    ``(attributes, metadata, resources)`` triples, names a call or a
    simulation mark (``spans_name_a_link``), or else where the organization
    has any simulation run, or is unknown (``organization_has_calls``: one
    query, asked only then, and kept in ``memo``; one that fails raises
    ``RecordingLookupUnavailable``). A provider call id alone counts only in
    the latter case: every call lookup is scoped to the organization, so in a
    known organization with no simulation run a provider call id names none.
    Never a verdict.
    """
    from simulate.utils import recording_visibility

    if spans_name_a_link(spans, links_of, provider_ids=False):
        return True
    with recording_lookups():
        return recording_visibility.organization_has_calls(organization, memo)


class TracePageRecordingGate:
    """Which rows of one span page are served without recordings, by trace.

    A span is gated with its whole trace, as the trace detail gates it: where
    any span of a trace on the page links a withheld call, or carries a mark
    that withholds it, every row of that trace is served in strict mode
    (``strict_mode_payload``), a child span that links no call itself (a TTS
    span holding a copy of the call's audio) included. Each row's trace is
    its ``(project_id, trace_id)`` key; a row with none is gated by its own
    links (``PageRecordingGate``).

    ``evidence`` is the page's evidence read (``read_trace_evidence``): the
    span tuples of every trace on the page, its rows on the page, its root
    and its spans off the page included. One gate is built from the page's
    rows and those tuples, so the page asks each call, provider id, run,
    level and call URL once; ``memo``, shared by the pages of one request
    (``request_recording_memo``), answers those already asked. A trace the
    read serves in strict mode (over the evidence bounds, set aside by the
    page budget, a cap overrun, more tuples than ``EVIDENCE_CAP``, or no
    row) is withheld, as is a trace of the page the read decided nothing
    of, and, where the organization is unknown, a trace with any evidence.
    ``evidence`` is not given where the read did not run (no row of the page
    names a call or a simulation mark, and the organization has no
    simulation run): each row is then gated by its own links.
    """

    def __init__(
        self,
        organization,
        span_attributes: Iterable[Any],
        trace_keys: Iterable[Any],
        *,
        span_metadata: Iterable[Any] | None = None,
        span_resources: Iterable[Any] = (),
        evidence: TraceEvidence | None = None,
        memo: dict | None = None,
    ):
        rows = list(span_attributes or ())
        keys = [_normal_key(key) for key in trace_keys]
        metadata = list(span_metadata) if span_metadata is not None else []
        metadata = (metadata + [None] * len(rows))[: len(rows)]
        resources = (list(span_resources or ()) + [None] * len(rows))[: len(rows)]
        by_trace: Mapping[TraceKey, tuple[SpanEvidence, ...]] = (
            evidence.elements if evidence is not None else {}
        )
        elements = [
            (key, element) for key, found in by_trace.items() for element in found
        ]
        gate = PageRecordingGate(
            organization,
            rows,
            span_metadata=metadata,
            span_resources=resources,
            span_evidence=[element for _, element in elements],
            memo=memo,
        )
        withheld: set[TraceKey] = set()
        if evidence is not None:
            withheld.update(evidence.strict)
            withheld.update(
                key for key, element in elements if gate.evidence_withholds(element)
            )
            # A trace of the page the read decided nothing of has no verdict.
            withheld.update(
                key
                for key in keys
                if key is not None
                and key not in evidence.elements
                and key not in evidence.strict
            )
            if organization is None:
                # No link can be checked: any evidence withholds the trace.
                withheld.update(
                    key for key, found in evidence.elements.items() if found
                )
        withheld.update(
            key
            for key, attributes, meta in zip(keys, rows, metadata, strict=True)
            if key is not None and gate.withholds(attributes, metadata=meta)
        )
        self._gate = gate
        self._withheld = frozenset(withheld)

    def withholds_trace(self, trace_key: Any) -> bool:
        """Whether the rows of this trace are served in strict mode."""
        key = _normal_key(trace_key)
        return key is not None and key in self._withheld

    def withholds(self, span_attributes: Any, trace_key: Any = None) -> bool:
        """Whether a row is served without recordings: by its trace, or by
        its own links where it has no trace."""
        if trace_key is not None:
            return self.withholds_trace(trace_key)
        return self._gate.withholds(span_attributes)

    def attributes(self, span_attributes: Any, trace_key: Any = None) -> Any:
        """A row's attributes as served: in strict mode where its trace is
        withheld (``PageRecordingGate.attributes`` for any other row). Read
        before any preview cuts them."""
        if not self.withholds_trace(trace_key):
            return self._gate.attributes(span_attributes)
        return strict_mode_value(span_attributes)

    def payload(
        self, payload: dict, span_attributes: Any = None, trace_key: Any = None
    ) -> dict:
        """``payload``, built from the row, as served: in strict mode where
        its trace is withheld (``strict_mode_payload``;
        ``PageRecordingGate.payload`` for any other row). Changes it in
        place."""
        if not self.withholds_trace(trace_key):
            return self._gate.payload(payload, span_attributes)
        return strict_mode_payload(payload)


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


def _proven_clear_trace_keys(
    evidence: TraceEvidence,
    keys: Sequence[TraceKey | None],
    metadata: Sequence[Any],
) -> frozenset[TraceKey]:
    """Traces whose ClickHouse evidence proved no simulation link or mark and
    whose own row metadata names none either."""
    linked_keys = {
        key
        for key, row_metadata in zip(keys, metadata, strict=True)
        if key is not None
        and spans_name_a_link([({}, row_metadata)], provider_ids=True)
    }
    return frozenset(
        key
        for key in keys
        if key is not None
        and key not in linked_keys
        and key not in evidence.strict
        and key in evidence.elements
        and not evidence.elements[key]
    )


def withhold_trace_headers(
    organization,
    headers: Iterable[Any],
    execute: EvidenceExecute,
    memo: dict | None = None,
    *,
    deadline: ReadDeadline,
    before_read: Callable[[], None] | None = None,
) -> None:
    """Serve the trace rows of a page in strict mode where their trace is
    withheld, as the trace detail serves its header.

    ``headers`` are serialized trace rows (``id``, ``project``, ``metadata``,
    ``input``, ``output``). A row's trace is decided by every physical row of
    it, read once for the page with ``execute`` under ``deadline``
    (``read_trace_evidence``), and by a link or a mark its own metadata holds
    (``TracePageRecordingGate``). The trace is read only where the
    organization has any simulation run, or is unknown, or a row's metadata
    names a call or a simulation mark (``spans_may_link_a_call``), or a span
    of one of the page's traces has a resource mark path
    (``read_resource_marked_traces``, one bounded probe asked only where the
    others do not start the read); elsewhere each row is gated by its own
    links. Where it is read, a row whose trace has no row in the trace store
    is served in strict mode. A withheld row is served with no URL at all
    (``strict_mode_payload``). A row strict mode leaves as it is
    (``served_alike_in_strict_mode``) needs no verdict: where every row is
    one, nothing is read or asked, and elsewhere its trace is read only as
    ``read_page_trace_evidence`` says. A read or a probe that fails raises
    ``TraceEvidenceUnavailable``. Changes the rows in place.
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
    # A row strict mode leaves as it is is served alike whatever its trace's
    # verdict.
    verdict_free, any_needed = verdict_free_trace_keys(
        (key, key is None or not served_alike_in_strict_mode(row))
        for row, key in zip(rows, keys, strict=True)
    )
    if not any_needed:
        return
    if before_read is not None:
        before_read()
    metadata = [row.get("metadata") for row in rows]
    # One attributes object per row: the gate keeps each row's links, those
    # of its metadata included, by the object's identity.
    attributes: list[dict] = [{} for _ in rows]
    trace_keys = list(dict.fromkeys(key for key in keys if key is not None))
    evidence: TraceEvidence | None = None
    # A trace marked only in the resource attributes of its spans names
    # nothing in its row: one bounded probe of the page's traces finds it, and
    # is asked only where nothing else starts the read.
    if trace_keys and (
        spans_may_link_a_call(
            organization, list(zip(attributes, metadata, strict=True)), memo
        )
        or read_resource_marked_traces(trace_keys, execute=execute, deadline=deadline)
    ):
        evidence = read_page_trace_evidence(
            list(zip(attributes, metadata, strict=True)),
            trace_keys,
            verdict_free,
            execute=execute,
            deadline=deadline,
            missing="strict",
        )
    try:
        gate = TracePageRecordingGate(
            organization,
            attributes,
            keys,
            span_metadata=metadata,
            evidence=evidence,
            memo=memo,
        )
        for row, row_attributes, key in zip(rows, attributes, keys, strict=True):
            gate.payload(row, row_attributes, key)
    except RecordingLookupUnavailable as exc:
        if evidence is not None:
            raise RecordingLookupUnavailable(
                *exc.args,
                clear_trace_keys=_proven_clear_trace_keys(evidence, keys, metadata),
            ) from exc
        raise


def trace_header_is_withheld(
    organization,
    header: Mapping[str, Any],
    execute: EvidenceExecute,
    memo: dict | None = None,
    *,
    deadline: ReadDeadline,
) -> bool:
    """Return True when a single trace row ``header`` is known to be withheld
    under the same evidence and metadata rules as ``withhold_trace_headers``.

    A write uses this to leave URLs out of the stored row, which cannot be
    undone, so a trace the read set aside with no verdict (``strict``) is
    decided by the row's own metadata alone. Every read still serves such a
    trace in strict mode.
    """
    row = dict(header)
    key = (
        (_key_text(row["project"]), _key_text(row["id"]))
        if row.get("project") and row.get("id")
        else None
    )
    metadata = [row.get("metadata")]
    attributes: list[dict] = [{}]
    trace_keys = [key] if key is not None else []
    evidence: TraceEvidence | None = None
    if trace_keys and (
        spans_may_link_a_call(
            organization, list(zip(attributes, metadata, strict=True)), memo
        )
        or read_resource_marked_traces(trace_keys, execute=execute, deadline=deadline)
    ):
        evidence = read_trace_evidence(
            trace_keys, execute=execute, deadline=deadline, missing="strict"
        )
    gate = TracePageRecordingGate(
        organization,
        attributes,
        [key],
        span_metadata=metadata,
        evidence=evidence,
        memo=memo,
    )
    no_verdict = evidence is not None and key in evidence.strict
    if gate.withholds_trace(key) and not no_verdict:
        return True
    return gate._gate.withholds(attributes[0], metadata=metadata[0])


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
