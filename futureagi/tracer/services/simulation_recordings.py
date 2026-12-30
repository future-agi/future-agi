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

A trace-wide surface decides each trace of its page by every live span of the
trace, with one evidence read (``read_trace_evidence``): a size probe, then
the session list's evidence statement (``session_trace_evidence``), which
returns the fields of each distinct span that may name a link, a provider
call id or a simulation mark. TrajectDB keeps one state of a span, so what an
earlier state named is read from an append-only table written with the spans
(``PROVENANCE_TABLE``) and joined to it. The names are read by one
``PageRecordingGate`` for the page, each as one span (``SpanEvidence``), so
the gate's per-span rules apply unchanged (``TracePageRecordingGate``,
``withhold_trace_headers``). A trace over ``EVIDENCE_MAX_ROWS``, one the page
budget (``EVIDENCE_PAGE_ROWS``) sets aside, one whose own read overruns, one
with more than ``EVIDENCE_CAP`` distinct tuples and one whose recorded names
cannot be read are withheld. Every withheld trace is served in strict mode: no
URL at all
(``strict_mode_payload``). The read runs only where the organization has any
simulation call, or is unknown, or a row of the page names a call or a
simulation mark (``spans_may_link_a_call``); elsewhere each row is gated by
its own links. The trace row list, whose rows name nothing of their spans,
also starts it where one bounded probe finds a trace whose resource
attributes, or recorded names, may hold a mark
(``read_resource_marked_traces``), and so do the span
detail by physical reference and the eval playground's span context, which
serve one span of a trace. The AI trace explorer's span read and trace span
list (``ai_tools.tools.web.trace_explorer``) run the read for every trace
they serve, with no probe first, and add the trace's Postgres trace row and
a bounded scan of its Postgres span rows. A read or a
probe that fails or runs out of time raises ``TraceEvidenceUnavailable``: no
verdict is reached, and the read it serves is unavailable rather than served.

The trace detail, the span detail by its bare id and the voice call detail
gate the spans they serve themselves, and always look up what those named
before they were replaced (``read_detail_trace_evidence``). They read the
whole trace where they leave a live span of it out. A lookup or a read that
fails, runs out of time or finds no span leaves the detail unavailable.

Every Postgres lookup a gate asks runs in a transaction of its own, under its
own ``SET LOCAL statement_timeout`` (``simulate.utils.recording_visibility``).
A lookup that fails or runs out of time raises ``RecordingLookupUnavailable``
(``recording_lookups``): no verdict is reached, and the read it serves is
unavailable rather than served.
"""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

import structlog
from django.db import DatabaseError

from tracer.services.postgres_read_policy import ApplicationPostgresReadError

if TYPE_CHECKING:
    from tracer.services.read_deadlines import ReadDeadline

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
    (``(field, value)``, kept only where ``origin``). A ``PageRecordingGate``
    reads each as one span.
    """

    links: frozenset[str] = frozenset()
    provider_call_id: str | None = None
    origin: bool = False
    run_references: frozenset[tuple[str, str]] = frozenset()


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
# The largest reply of one statement. The client refuses a longer one.
EVIDENCE_MAX_RESULT_BYTES: int = 64 * 1024**2

# Why a trace is served in strict mode without a gate verdict.
STRICT_OVER_BOUND = "over_bound"
STRICT_PAGE_BUDGET = "page_budget"
STRICT_CAP_OVERRUN = "cap_overrun"
STRICT_OVERFLOW = "overflow"
STRICT_NO_ROWS = "no_rows"
STRICT_UNREADABLE = "unreadable"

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
    """A trace's key in ``TraceEvidence``: its project and trace ids, a UUID
    in its one canonical spelling, as the writers store both
    (``trajectdb.writers.adapter.trace_key``). TrajectDB compares ids as text,
    so another spelling of an id would find no row."""
    return (_key_text(project_id), _key_text(trace_id))


def _normal_key(key: Any) -> TraceKey | None:
    if key is None:
        return None
    project_id, trace_id = key
    return trace_evidence_key(project_id, trace_id)


def evidence_execute(
    sql: str, params: dict[str, Any], settings: dict[str, Any], timeout_ms: int
) -> list[dict[str, Any]]:
    """Run one evidence statement on TrajectDB (``EvidenceExecute``), stopped
    at ``timeout_ms`` and refused past ``max_result_bytes`` of ``settings``."""
    from tracer.services.trajectdb.query_builders import session_trace_evidence

    return session_trace_evidence.evidence_execute(sql, params, settings, timeout_ms)


# --- What a trace's spans named before they were replaced ------------------------

# Append-only: one row for each stored state of a span that named a call, a
# provider's call or the origin mark. TrajectDB keeps one state of a span, so a
# later write that drops the name would otherwise free the recording.
PROVENANCE_TABLE = "simulation_recording_provenance"
_PROVENANCE_COLUMNS = (
    "call_links",
    "provider_call_id",
    "simulation_origin",
    *(f"{run_field}s" for run_field in _RUN_REFERENCE_FIELDS),
)
# Longest name kept. No id is near it, and a longer text names no call whether
# it is whole or cut.
_PROVENANCE_NAME_CHARS = 512
_KEY_FILTER = (
    "project_id IN {ev_key_projects:Array(String)} "
    "AND trace_id IN {ev_key_traces:Array(String)}"
)
_KEY_COLUMNS = "project_id AS ev_project_id, trace_id AS ev_trace_id"


def provenance_statement() -> str:
    """The distinct names recorded for each listed trace, at most
    ``EVIDENCE_CAP`` and one more."""
    return (
        f"SELECT DISTINCT {_KEY_COLUMNS}, {', '.join(_PROVENANCE_COLUMNS)} "  # noqa: S608
        f"FROM {PROVENANCE_TABLE} WHERE {_KEY_FILTER} "
        f"LIMIT {int(EVIDENCE_CAP) + 1} BY ev_project_id, ev_trace_id"
    )


def provenance_row(
    row: Mapping[str, Any], span: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The ``PROVENANCE_TABLE`` row of one stored span state, ``None`` where it
    names nothing.

    ``span`` holds the fields a writer has (``writers.adapter.SPAN_FIELDS``) and
    ``row`` the ``spans`` row made from them, whose ids are used as they are.
    TrajectDB lists the top-level keys of the metadata and of the resource
    attributes among a span's attributes, so a name is read from each of them
    as from the attributes. Must match ``Provenance`` in
    ``fi-collector/exporter/trajectdbexporter``.
    """
    attributes = _decoded_object(span.get("span_attributes"))
    sources = (
        attributes,
        span_metadata_object(span.get("metadata")),
        _decoded_object(attributes.get(_METADATA_KEY)),
        _decoded_object(span.get("resource_attributes")),
        {_EVAL_ATTRIBUTES_KEY: span.get("eval_attributes")},
    )
    links: set[str] = set()
    provider = ""
    for source in sources:
        found, provider_call_id = span_call_links(source)
        links |= found
        provider = provider or _stripped(provider_call_id) or ""
    origin, references = _mark_and_runs(*sources)
    if not (links or provider or origin or references):
        return None

    def names(values: Iterable[str]) -> list[str]:
        cut = (value.strip()[:_PROVENANCE_NAME_CHARS] for value in values)
        return sorted({value for value in cut if value})

    return {
        **{key: row[key] for key in ("project_id", "trace_id", "span_id")},
        "call_links": names(links),
        "provider_call_id": provider[:_PROVENANCE_NAME_CHARS],
        "simulation_origin": int(origin),
        **{
            f"{run_field}s": names(
                value for name, value in references if name == run_field
            )
            for run_field in _RUN_REFERENCE_FIELDS
        },
    }


def _provenance_element(row: Mapping[str, Any]) -> SpanEvidence | None:
    """What one recorded state named, ``None`` where the row does not say.

    TrajectDB answers a column its table lacks with NULL and no error, so a
    NULL is a row this code cannot read, not one that names nothing."""
    from simulate.utils.recording_visibility import canonical_call_id

    if any(row[column] is None for column in _PROVENANCE_COLUMNS):
        return None
    origin = bool(row["simulation_origin"])
    references = {
        (run_field, text)
        for run_field in _RUN_REFERENCE_FIELDS
        for value in row[f"{run_field}s"]
        if (text := _stripped(value)) is not None
    }
    return SpanEvidence(
        links=frozenset(
            call_id
            for link in row["call_links"]
            if (call_id := canonical_call_id(link)) is not None
        ),
        provider_call_id=_stripped(row["provider_call_id"]),
        origin=origin,
        run_references=frozenset(references) if origin else frozenset(),
    )


def _with_provenance(
    evidence: TraceEvidence,
    keys: Iterable[TraceKey],
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
) -> TraceEvidence:
    """``evidence`` joined to what earlier states of the spans of ``keys``
    named. A trace whose rows cannot be read, or that names more than
    ``EVIDENCE_CAP`` things in all, is served in strict mode."""
    todo = [key for key in dict.fromkeys(keys) if key not in evidence.strict]
    if not todo:
        return evidence
    rows, overrun = _run_batches(
        _batches(todo, {}),
        provenance_statement(),
        execute=execute,
        deadline=deadline,
        kind="provenance",
    )
    strict = {**evidence.strict, **dict.fromkeys(overrun, STRICT_CAP_OVERRUN)}
    named: dict[TraceKey, dict[SpanEvidence, None]] = {}
    wanted = set(todo)
    for row in rows:
        # Trace ids repeat across projects; only the asked pairs are decided.
        if (key := _row_key(row)) not in wanted:
            continue
        element = _provenance_element(row)
        if element is None:
            strict[key] = STRICT_UNREADABLE
        elif element.links or element.provider_call_id or element.origin:
            named.setdefault(key, {})[element] = None
    elements = {key: found for key, found in evidence.elements.items()}
    for key, found in named.items():
        elements[key] = tuple(dict.fromkeys((*elements.get(key, ()), *found)))
        if len(elements[key]) > EVIDENCE_CAP:
            strict.setdefault(key, STRICT_OVERFLOW)
    return replace(
        evidence,
        elements={key: found for key, found in elements.items() if key not in strict},
        strict=strict,
    )


# --- Evidence statements ---------------------------------------------------------


def probe_statement() -> str:
    """The size probe: ``ev_rows``, the live spans of each listed trace."""
    return (
        f"SELECT {_KEY_COLUMNS}, count() AS ev_rows "  # noqa: S608
        f"FROM spans WHERE {_KEY_FILTER} AND is_deleted = 0 "
        "GROUP BY project_id, trace_id"
    )


def resource_mark_statement() -> str:
    """The resource mark probe: ``ev_resource_mark``, whether the resource
    attributes of a live span of each listed trace hold a word every
    simulation link or mark has. It only starts the evidence read, so a word
    found elsewhere in them costs a read and decides nothing."""
    from tracer.services.trajectdb.query_builders import session_trace_evidence

    words = ", ".join(f"'{word}'" for word in session_trace_evidence._WORDS)
    found = f"multiSearchAny(ifNull(resource_attrs, ''), [{words}]) > 0"
    return (
        f"SELECT {_KEY_COLUMNS}, max(if({found}, 1, 0)) AS ev_resource_mark "  # noqa: S608
        f"FROM spans WHERE {_KEY_FILTER} AND is_deleted = 0 "
        "GROUP BY project_id, trace_id"
    )


def _key_params(keys: Sequence[TraceKey]) -> dict[str, Any]:
    return {
        "ev_key_projects": list(dict.fromkeys(project for project, _ in keys)),
        "ev_key_traces": list(dict.fromkeys(trace for _, trace in keys)),
    }


def _batches(
    keys: Sequence[TraceKey], counts: Mapping[TraceKey, int]
) -> list[list[TraceKey]]:
    """``keys`` in statements of at most ``EVIDENCE_BATCH_ROWS`` counted rows
    and ``INDEXED_IDS`` traces, in order. A longer id list leaves the index."""
    from tracer.services.trajectdb.query_builders.skill_runtime import INDEXED_IDS

    batches: list[list[TraceKey]] = []
    current: list[TraceKey] = []
    rows = 0
    for key in keys:
        key_rows = counts.get(key, 0)
        if current and (
            rows + key_rows > EVIDENCE_BATCH_ROWS or len(current) >= INDEXED_IDS
        ):
            batches.append(current)
            current, rows = [], 0
        current.append(key)
        rows += key_rows
    if current:
        batches.append(current)
    return batches


def _statement_overran(
    statement: str,
    keys: Sequence[TraceKey],
    rows: list[dict[str, Any]],
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    kind: str,
) -> bool:
    """Run ``statement`` over ``keys`` into ``rows``; ``True`` where it passed
    the server's memory limit or the largest reply (``is_evidence_overrun``).
    Any other failure is raised."""
    from tracer.services.trajectdb.query_builders.session_trace_evidence import (
        is_evidence_overrun,
    )

    settings = {"max_result_bytes": EVIDENCE_MAX_RESULT_BYTES}
    try:
        rows.extend(
            execute(statement, _key_params(keys), settings, deadline.remaining_ms())
        )
    except Exception as exc:  # noqa: BLE001 - only an overrun is kept
        if not is_evidence_overrun(exc):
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
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    kind: str,
) -> tuple[list[dict[str, Any]], set[TraceKey]]:
    """The rows of ``statement`` over each batch, and the keys whose own
    one-trace statement overran. A batch of several keys that overruns is read
    again one trace at a time, under the same deadline."""
    rows: list[dict[str, Any]] = []
    overrun: set[TraceKey] = set()
    for batch in batches:
        if not _statement_overran(
            statement, batch, rows, execute=execute, deadline=deadline, kind=kind
        ):
            continue
        if len(batch) == 1:
            overrun.add(batch[0])
            continue
        for key in batch:
            if _statement_overran(
                statement, [key], rows, execute=execute, deadline=deadline, kind=kind
            ):
                overrun.add(key)
    return rows, overrun


def _row_key(row: Mapping[str, Any]) -> TraceKey:
    return trace_evidence_key(row["ev_project_id"], row["ev_trace_id"])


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


def _read_counted_evidence(
    counts: Mapping[TraceKey, int],
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
) -> TraceEvidence:
    """The evidence of traces whose live spans are already counted
    (``counts``, by ``trace_evidence_key``), after the size rules (``_sized``).

    The statement and its verdict are the session list's
    (``session_trace_evidence``), so a trace is decided alike on every
    surface. A statement of several traces that overruns is read again one
    trace at a time, and a trace whose own statement overruns is served in
    strict mode. A trace that does not come back counted raises
    ``TraceEvidenceUnavailable``.
    """
    from tracer.services.trajectdb.query_builders import session_trace_evidence

    keys, strict = _sized(counts, page_budget=True)
    if strict:
        logger.info("trace_evidence_set_aside", keys=len(strict))
    # The text is one for any keys; ``_key_params`` binds them by its names.
    statement, _ = session_trace_evidence.SessionTraceEvidenceQuery(
        (), (), (0, 0)
    ).evidence(())
    rows, overrun = _run_batches(
        _batches(keys, counts),
        statement,
        execute=execute,
        deadline=deadline,
        kind="evidence",
    )
    strict.update(dict.fromkeys(overrun, STRICT_CAP_OVERRUN))
    elements: dict[TraceKey, tuple[SpanEvidence, ...]] = {}
    session_trace_evidence._decide(
        rows, [key for key in keys if key not in overrun], elements, strict
    )
    return _with_provenance(
        TraceEvidence(elements=elements, strict=strict),
        list(elements),
        execute=execute,
        deadline=deadline,
    )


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
        rows, overrun = _run_batches(
            _batches(todo, {}),
            probe_statement(),
            execute=execute,
            deadline=deadline,
            kind="probe",
        )
        wanted = set(todo)
        counts = {
            key: int(row["ev_rows"])
            for row in rows
            if (key := _row_key(row)) in wanted and key not in overrun
        }
        read = _read_counted_evidence(counts, execute=execute, deadline=deadline)
        strict.update(dict.fromkeys(overrun, STRICT_CAP_OVERRUN))
        strict.update(read.strict)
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
    (``EvidenceExecute``) and what is left of ``deadline``.

    A size probe counts each trace's live spans. A trace over
    ``EVIDENCE_MAX_ROWS``, or set aside by ``EVIDENCE_PAGE_ROWS``, is served
    in strict mode and not read; the rest are read whole, and each trace
    returns the distinct tuples of what its spans name (``SpanEvidence``), or
    none, joined to what they named before they were replaced
    (``_with_provenance``). A trace with more than ``EVIDENCE_CAP`` tuples, or
    whose own statement overruns, is served in strict mode too
    (``TraceEvidence`` ``strict``). A trace the probe returns no row of raises
    ``TraceEvidenceUnavailable``, or, with ``missing`` of ``"strict"`` (the
    trace headers), is served in strict mode. ``memo``, shared by the pages
    of one request, answers each trace already read.

    A deadline, a TrajectDB error or any other failure raises
    ``TraceEvidenceUnavailable``: no verdict is reached.
    Asks no Postgres lookup, so it may run off the request thread.
    """
    try:
        if isinstance(scope, SessionPageScope):
            evidence = scope.read_evidence(execute=execute, deadline=deadline)
            return _with_provenance(
                evidence, list(evidence.elements), execute=execute, deadline=deadline
            )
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
    """The traces among ``keys`` that may name a call in the resource
    attributes of a span (``resource_mark_statement``), or did before a span
    was replaced (``provenance_statement``).

    A trace whose statement overruns, or whose recorded names cannot be read,
    is answered as marked: it starts the evidence read, which decides it. A
    deadline, a TrajectDB error or any other failure raises
    ``TraceEvidenceUnavailable``: no answer is reached, and the page is never
    served as if no trace were marked. Asks no Postgres lookup.
    """
    todo = _scope_keys(keys)
    if not todo:
        return frozenset()
    try:
        rows, overrun = _run_batches(
            _batches(todo, {}),
            resource_mark_statement(),
            execute=execute,
            deadline=deadline,
            kind="resource_mark",
        )
        wanted = set(todo)
        marked = {
            key
            for row in rows
            if (key := _row_key(row)) in wanted and bool(row["ev_resource_mark"])
        }
        before = _with_provenance(
            TraceEvidence(), todo, execute=execute, deadline=deadline
        )
    except Exception as exc:  # noqa: BLE001 - no answer: the read is unavailable
        logger.warning("resource_mark_unavailable", error_type=type(exc).__name__)
        raise TraceEvidenceUnavailable("trace resource marks unavailable") from exc
    return frozenset(marked | overrun | set(before.elements) | set(before.strict))


@dataclass(frozen=True)
class DetailTraceEvidence:
    """What the evidence read decided for the one trace of a detail
    (``read_detail_trace_evidence``).

    ``elements`` are the distinct span tuples (``SpanEvidence``) of what the
    detail does not serve, none where that names nothing; ``strict`` is set
    where the trace is served in strict mode without a gate verdict.
    """

    elements: tuple[SpanEvidence, ...] = ()
    strict: bool = False


def read_detail_trace_evidence(
    project_id: Any,
    trace_id: Any,
    *,
    unserved_rows: bool,
    deadline: ReadDeadline | Callable[[], ReadDeadline],
) -> DetailTraceEvidence:
    """What one trace names beyond the spans its detail serves: the trace
    detail, the span detail by its bare id and the voice call detail.

    The gate reads the spans served itself. What they named before they were
    replaced is always looked up (``_with_provenance``), since no span served
    can tell. Where the detail leaves live spans out (``unserved_rows``), or
    does not say, the whole trace is read (``read_trace_evidence``).

    ``deadline`` is what is left of the detail's wall, or a function that
    starts it. A read that fails, runs out of time or finds no span of the
    trace raises ``TraceDetailReadUnavailable``
    (``recording_evidence_unavailable``): the detail is unavailable, never
    served without the verdict.
    """
    from tracer.services.trajectdb.trace_detail_reads import (
        TraceDetailReadUnavailable,
    )

    key = trace_evidence_key(project_id, trace_id)
    wall = deadline() if callable(deadline) else deadline
    try:
        if unserved_rows:
            evidence = read_trace_evidence(
                [key], execute=evidence_execute, deadline=wall
            )
        else:
            evidence = _with_provenance(
                TraceEvidence(), [key], execute=evidence_execute, deadline=wall
            )
    except Exception as exc:  # noqa: BLE001 - no verdict: the detail is unavailable
        logger.warning("detail_evidence_unavailable", error_type=type(exc).__name__)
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


def withhold_trace_headers(
    organization,
    headers: Iterable[Any],
    execute: EvidenceExecute,
    memo: dict | None = None,
    *,
    deadline: ReadDeadline,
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
