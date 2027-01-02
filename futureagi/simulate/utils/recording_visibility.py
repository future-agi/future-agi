"""Recording URLs on read paths, for runs whose environment keeps none.

A hosted harness environment's artifact level decides whether its runs keep
call recordings (``simulate.services.harness_evals.recordings_kept``). Where it
keeps none, a read path serves no recording URL of the run's calls: the call's
own recording fields read empty, and every entry of its provider data or
metadata that names a recording and holds a URL is left out of the response.
A run no environment owns keeps its recordings, as it always has.

A run that cannot be resolved keeps none: a call or test execution looked up
by its id and not found, and a span's call id that names no call of the
organization, read as ``UNRESOLVED_RUN_TEST``, which
``run_test_recordings_kept`` answers ``False``. No run test at all (no id
to look up) is not unresolved, and keeps its recordings as before. Every
lookup here runs under its own statement timeout (``_bounded_lookup``); one
that fails or runs past it raises, and the read that asked serves none of
the recordings it was asking about.

The answer is asked once per run test and kept in a memo dict a list page
shares across its rows (``RECORDINGS_KEPT_CONTEXT_KEY`` in serializer context),
so a page costs the same number of queries however many rows it has.

A recording URL is withheld by the key it is held under and by its value: any
string equal to one of the payload's own recording URLs, compared as
``recording_url_key`` reads them, is left out under whatever key holds it. A
URL is recognised as ``normalised_text`` reads it, so one written with escaped
slashes or percent-encoded once or more is withheld as a plain one is.

Spans pulled from a voice provider are linked to their simulation call by the
``fi.simulator.call_execution_id`` span attribute (or any spelling
``tracer.services.simulation_recordings.span_call_links`` reads), and a voice
call also by its provider call id (``resolve_provider_call_ids``). A tracer
read path serving a page of such spans asks ``withheld_linked_call_ids`` once
for the page and serves the linked rows it names through
``withhold_span_payload``, with the linked calls' own recording URLs
(``linked_call_recording_urls``) left out too.

Where the organization a read acts in is unknown, a span that names a call
is served without recordings: the link cannot be checked, so it is not
trusted (``linked_call_recordings_kept``, ``withheld_linked_call_ids``). The
call's own recording URLs cannot be read then either, so such a span is
served with no URL at all (``without_urls``). So is a span whose call id
names no call of a known organization: ``linked_call_recording_urls``
answers ``EVERY_URL_KEYS`` for that id, and a payload withheld with it is
served with no URL at all.

A call id is matched as ``canonical_call_id`` reads it, so two spellings of
one call (case, hyphens) are one call in every lookup and memo key.

A payload served without recordings carries no attachment reference either,
by every walk below (``withhold_span_payload``, ``without_recordings``,
``without_urls``, ``withhold_every_url``): an entry under a key of the
attachment namespace (``names_attachment``) is left out, as is a reference
held in message content (``is_attachment_reference``: the reference scheme as
text, an object whose ``uri`` holds it, or such an object held as JSON text),
and a reference inside other text is cut out of it. A JSON object or list
held as text that holds either is read too.

Lists, exports and raw reads serve no attachment reference on any trace,
withheld or not (``without_attachment_attributes`` for span attributes,
``without_attachment_references`` for span content); only the detail reads
serve them, once the recording gate has passed the whole trace.

Every walk over a payload uses an explicit stack, so no nesting depth raises
``RecursionError``; text that looks like a JSON object or list holding a URL
but cannot be read has every URL in it blanked on a withheld row.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from typing import Any, cast
from urllib.parse import unquote, urlsplit

from simulate.utils.recording_sources import RECORDING_URL_FIELDS

# Serializer context key holding the memo the helpers below fill.
RECORDINGS_KEPT_CONTEXT_KEY = "_recordings_kept"

# The run test of a call, test execution or linked call id that a lookup
# could not resolve: looked up and not found. Read as keeping no recordings
# (``run_test_recordings_kept``), unlike no run test at all.
UNRESOLVED_RUN_TEST = object()

# The longest one recording lookup may run on PostgreSQL, in milliseconds
# (``_bounded_lookup``).
RECORDING_LOOKUP_TIMEOUT_MS = 5_000

# The recording URL key that stands for every URL. ``linked_call_recording_urls``
# answers it for a linked call id it looked up and did not find: that call's
# own recording URLs cannot be read. A payload withheld with it among its keys
# (``without_recordings``, ``withhold_span_payload``,
# ``text_without_recordings``) is served with no URL at all (``without_urls``).
# Upper case, so no key ``recording_url_key`` reads (each is casefolded) is
# ever equal to it.
EVERY_URL_KEY = "EVERY URL"
EVERY_URL_KEYS = frozenset({EVERY_URL_KEY})

# The recording fields of a serialized call or snapshot, read empty where the
# run keeps no recordings.
_CALL_RECORDING_FIELDS = ("recording_url", "stereo_recording_url", "audio_url")

_RUN_TEST = "run_test"
_TEST_EXECUTION = "test_execution"


def _as_uuid(value):
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


@contextmanager
def _bounded_lookup():
    """Run one recording lookup read-only, in ``transaction.atomic()``, under
    its own ``SET LOCAL statement_timeout`` of ``RECORDING_LOOKUP_TIMEOUT_MS``.

    The setting is installed and put back as every bounded PostgreSQL read
    of the app does it (``application_postgres_reads``), lazily, so a lookup
    that asks nothing opens nothing. Inside a transaction already open, the
    lookup runs in a savepoint of its own, so one that fails or runs past
    the timeout is rolled back alone: the error is raised to the read that
    asked, and the transaction around it stays usable.
    """
    from django.db import connection, transaction

    from tracer.services.postgres_read_policy import application_postgres_reads

    with application_postgres_reads(
        connection=connection,
        atomic=transaction.atomic,
        statement_timeout_ms=lambda: RECORDING_LOOKUP_TIMEOUT_MS,
        read_only=True,
    ):
        yield


def _resolved(run_test_id):
    """``run_test_id`` as a lookup found it, ``UNRESOLVED_RUN_TEST`` for none."""
    return UNRESOLVED_RUN_TEST if run_test_id is None else run_test_id


def canonical_call_id(value) -> str | None:
    """A simulation call id as every lookup and memo key reads it.

    Stripped, and a UUID in any spelling (any case, with or without hyphens
    or braces) written in its one canonical form, so two spellings of the
    same call on one page are one call: neither is left out of the memo,
    and both are withheld or neither is. Text that is not a UUID is kept as
    it is (it names no call). ``None`` for no id at all.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    parsed = _as_uuid(text)
    return str(parsed) if parsed is not None else text


def _cached_test_execution(call: Any):
    """The call's test execution when it is already loaded, else ``None``."""
    from simulate.models import CallExecution

    if isinstance(call, CallExecution) and CallExecution.test_execution.is_cached(call):
        return call.test_execution
    return None


def _test_execution_id_of(call: Any):
    if isinstance(call, dict):
        return call.get("test_execution_id")
    return getattr(call, "test_execution_id", None)


def _run_test_id_of(call: Any, memo: dict):
    """The run test a call belongs to, without a query when it is known.

    ``None`` for no call, or a call that names no test execution (no run
    test at all); ``UNRESOLVED_RUN_TEST`` where the test execution it names
    is not found.
    """
    if call is None:
        return None
    if isinstance(call, dict) and call.get("run_test_id"):
        return call.get("run_test_id")
    test_execution = _cached_test_execution(call)
    if test_execution is not None:
        return test_execution.run_test_id
    test_execution_id = _test_execution_id_of(call)
    if not test_execution_id:
        return None
    key = (_TEST_EXECUTION, str(test_execution_id))
    if key not in memo:
        from simulate.models import TestExecution

        with _bounded_lookup():
            # The plain manager: a deleted run still belongs to its run test.
            run_test_id = (
                TestExecution._base_manager.filter(id=test_execution_id)
                .values_list("run_test_id", flat=True)
                .first()
            )
        memo[key] = _resolved(run_test_id)
    return memo[key]


def run_test_recordings_kept(run_test_id, memo: dict | None = None) -> bool:
    """Whether the run test's environment keeps call recordings.

    ``True`` for a run test no environment owns, and for no run test at all
    (no id), as ``harness_artifact_level`` reads them. ``False`` for
    ``UNRESOLVED_RUN_TEST``, a run test a lookup could not resolve. The level
    is read under ``_bounded_lookup``. Asked once per run test per memo.
    """
    if run_test_id is UNRESOLVED_RUN_TEST:
        return False
    if not run_test_id:
        return True
    memo = {} if memo is None else memo
    key = (_RUN_TEST, str(run_test_id))
    if key not in memo:
        # Looked up on the module, so a stand-in for the level is seen here.
        from simulate.services import harness_evals

        with _bounded_lookup():
            level = harness_evals.harness_artifact_level(run_test_id)
        memo[key] = harness_evals.recordings_kept(level)
    return cast(bool, memo[key])


def call_recordings_kept(call: Any, memo: dict | None = None) -> bool:
    """Whether the run a call (or a serialized call) belongs to keeps recordings."""
    memo = {} if memo is None else memo
    return run_test_recordings_kept(_run_test_id_of(call, memo), memo)


def prime_recordings_kept(calls: Iterable[Any], memo: dict | None = None) -> dict:
    """Answer ``call_recordings_kept`` for a page of calls up front.

    At most one query for the test executions not already loaded and one for
    the artifact levels of every run test on the page, however many rows and
    run tests it has. A test execution not found reads as
    ``UNRESOLVED_RUN_TEST``, and its rows as keeping no recordings. Returns
    the memo, for ``RECORDINGS_KEPT_CONTEXT_KEY``.
    """
    from simulate.models import TestExecution

    memo = {} if memo is None else memo
    calls = [call for call in (calls or ()) if call is not None]
    unloaded = {
        str(test_execution_id)
        for call in calls
        if not (isinstance(call, dict) and call.get("run_test_id"))
        and _cached_test_execution(call) is None
        and (test_execution_id := _test_execution_id_of(call))
        and (_TEST_EXECUTION, str(test_execution_id)) not in memo
    }
    if unloaded:
        with _bounded_lookup():
            found = dict(
                TestExecution._base_manager.filter(id__in=unloaded).values_list(
                    "id", "run_test_id"
                )
            )
        for test_execution_id in unloaded:
            run_test_id = found.get(_as_uuid(test_execution_id))
            memo[(_TEST_EXECUTION, test_execution_id)] = _resolved(run_test_id)
    run_test_ids = {
        str(run_test_id)
        for call in calls
        if (run_test_id := _run_test_id_of(call, memo))
        and run_test_id is not UNRESOLVED_RUN_TEST
        and (_RUN_TEST, str(run_test_id)) not in memo
    }
    if run_test_ids:
        _ask_levels_at_once(run_test_ids, memo)
    return memo


def _linked_key(call_execution_id, organization) -> tuple:
    organization_id = getattr(organization, "id", organization)
    return ("linked_call", str(organization_id), canonical_call_id(call_execution_id))


def _resolve_linked_calls(
    call_execution_ids: Iterable[Any], organization, memo: dict
) -> set:
    """The run test of each linked call, into ``memo``, in one query.

    A span pulled from a voice provider is linked to its simulation call by
    the ``fi.simulator.call_execution_id`` span attribute, which ingestion
    sets only from its organization-scoped lookup of the provider call id
    (``tracer.utils.observability_provider._lookup_simulated_call_executions``).
    Each id is looked up again here in ``organization`` only, deleted calls
    included, since a deleted call's run keeps its level; an id that is not
    a call id links nothing. A call id that names no call there is entered
    as ``UNRESOLVED_RUN_TEST``: the link cannot be checked, so the span is
    served without recordings, and with no URL at all
    (``linked_call_recording_urls`` answers ``EVERY_URL_KEYS`` for it). Each
    id is read as ``canonical_call_id`` reads it, so two spellings of one
    call share one key. Returns the memo keys.
    """
    from simulate.models import CallExecution

    keys = {
        _linked_key(call_execution_id, organization)
        for call_execution_id in call_execution_ids
        if canonical_call_id(call_execution_id) is not None
    }
    wanted = {}
    for key in keys - set(memo):
        parsed = _as_uuid(key[2])
        if parsed is None:
            memo[key] = None
        else:
            wanted[parsed] = key
    if wanted:
        with _bounded_lookup():
            found = dict(
                CallExecution._base_manager.filter(
                    id__in=list(wanted),
                    test_execution__run_test__organization=organization,
                ).values_list("id", "test_execution__run_test_id")
            )
        for call_uuid, key in wanted.items():
            memo[key] = _resolved(found.get(call_uuid))
    return keys


def _ask_levels_at_once(run_test_ids: set[str], memo: dict) -> None:
    """Answer ``run_test_recordings_kept`` into ``memo`` for every one of
    ``run_test_ids``, in one query (``harness_artifact_levels``) under
    ``_bounded_lookup``."""
    from simulate.services import harness_evals

    with _bounded_lookup():
        levels = harness_evals.harness_artifact_levels(run_test_ids)
    for run_test_id in run_test_ids:
        memo[(_RUN_TEST, run_test_id)] = harness_evals.recordings_kept(
            levels.get(run_test_id)
        )


def _ask_levels(run_test_ids: Iterable[Any], memo: dict) -> None:
    """Answer ``run_test_recordings_kept`` into ``memo`` for each run test not
    yet in it.

    A single run test is asked as ``run_test_recordings_kept`` asks it, several
    at once (``harness_artifact_levels``); both read the same job rows, in one
    query. ``UNRESOLVED_RUN_TEST`` asks nothing: it keeps no recordings.
    """
    wanted = {
        str(run_test_id)
        for run_test_id in run_test_ids
        if run_test_id
        and run_test_id is not UNRESOLVED_RUN_TEST
        and (_RUN_TEST, str(run_test_id)) not in memo
    }
    if len(wanted) == 1:
        run_test_recordings_kept(next(iter(wanted)), memo)
    elif wanted:
        _ask_levels_at_once(wanted, memo)


def linked_call_recordings_kept(
    call_execution_id, organization, memo: dict | None = None
) -> bool:
    """Whether the run of the simulation call a span is linked to keeps recordings.

    ``True`` where the span names no call (no id, or an id that is not a call
    id): such a span is left as it is. ``False`` where it names a call id
    that names no call in ``organization`` (``_resolve_linked_calls``), and
    where ``organization`` is unknown: the link cannot be checked, so the
    span is served without recordings.
    """
    if not call_execution_id or not str(call_execution_id).strip():
        return True
    if organization is None:
        return False
    memo = {} if memo is None else memo
    key = _linked_key(call_execution_id, organization)
    if key not in memo:
        _resolve_linked_calls([call_execution_id], organization, memo)
    return run_test_recordings_kept(memo.get(key), memo)


def recordings_kept_context(calls: Iterable[Any]) -> dict:
    """Serializer context with ``prime_recordings_kept`` answered for ``calls``."""
    return {RECORDINGS_KEPT_CONTEXT_KEY: prime_recordings_kept(calls)}


def recordings_kept_context_for_test_executions(test_executions) -> dict:
    """Serializer context for a page of test executions and their nested calls.

    Each run's run test is known from the row, so the page asks one query for
    the artifact levels of all its run tests and nothing more per row or per
    nested call.
    """
    memo: dict = {}
    rows = []
    for test_execution in test_executions or ():
        if test_execution is None:
            continue
        run_test_id = getattr(test_execution, "run_test_id", None)
        memo[(_TEST_EXECUTION, str(test_execution.id))] = run_test_id
        rows.append({"run_test_id": run_test_id})
    return {RECORDINGS_KEPT_CONTEXT_KEY: prime_recordings_kept(rows, memo)}


def withheld_linked_call_ids(
    call_execution_ids: Iterable[Any], organization, memo: dict | None = None
) -> set[str]:
    """Of the simulation calls a page of spans links to, those served without
    recordings.

    Each id is resolved in ``organization`` only, deleted calls included
    (``_resolve_linked_calls``), and the artifact levels of every run test
    found are asked at once: at most two queries for the page, however many
    rows it has, and none for ids already in ``memo``. Returns the ids, as
    ``canonical_call_id`` reads them, whose run keeps no recordings, and
    those that name no call there (``UNRESOLVED_RUN_TEST``); an id that is
    not a call id is never in it.

    Where ``organization`` is unknown no link can be checked, so every id
    given is returned: the spans that name a call are served without
    recordings rather than trusted.
    """
    if organization is None:
        return {
            call_id
            for call_execution_id in call_execution_ids
            if (call_id := canonical_call_id(call_execution_id)) is not None
        }
    memo = {} if memo is None else memo
    keys = _resolve_linked_calls(call_execution_ids, organization, memo)
    _ask_levels((memo.get(key) for key in keys), memo)
    return {key[2] for key in keys if not run_test_recordings_kept(memo.get(key), memo)}


def execution_recordings_kept(
    test_execution_id, organization, memo: dict | None = None
) -> bool:
    """Whether the run a read names by its test execution keeps recordings.

    The test execution is looked up in ``organization`` only, deleted ones
    included. No id at all, or an id that is not a test execution id, is
    ``True`` (it names nothing). An id that names no test execution there is
    ``False`` (``UNRESOLVED_RUN_TEST``), as is an id given where
    ``organization`` is unknown.
    """
    if test_execution_id is None or not str(test_execution_id).strip():
        return True
    if organization is None:
        return False
    parsed = _as_uuid(test_execution_id)
    if parsed is None:
        return True
    memo = {} if memo is None else memo
    organization_id = str(getattr(organization, "id", organization))
    key = (_TEST_EXECUTION, organization_id, str(parsed))
    if key not in memo:
        from simulate.models import TestExecution

        with _bounded_lookup():
            run_test_id = (
                TestExecution._base_manager.filter(
                    id=parsed, run_test__organization=organization
                )
                .values_list("run_test_id", flat=True)
                .first()
            )
        memo[key] = _resolved(run_test_id)
    return run_test_recordings_kept(memo[key], memo)


def _linked_urls_key(call_execution_id, organization) -> tuple:
    organization_id = getattr(organization, "id", organization)
    return (
        "linked_call_urls",
        str(organization_id),
        canonical_call_id(call_execution_id),
    )


def linked_call_recording_urls(
    call_execution_ids: Iterable[Any], organization, memo: dict | None = None
) -> dict[str, frozenset]:
    """The recording URLs each linked simulation call holds itself, as
    ``recording_url_key`` reads them.

    For a span served without recordings: its call's own recording fields,
    the recordings of its provider data and metadata (as ``recording_urls_in``
    reads ``call_recording_source``), and those of every rerun snapshot of
    the call, so the same recording under a key of the span that names none
    is left out too. Each call is looked up in ``organization`` only, deleted
    calls and snapshots included: one query for the calls and one for their
    snapshots, however many there are, and none for calls already in
    ``memo``. Returns the URL keys by call id, as ``canonical_call_id`` reads
    it, so two spellings of one call ask and answer once. A call found there
    that holds no recording, and an id that is not a call id, map to
    nothing. A call id that names no call there maps to ``EVERY_URL_KEYS``:
    its own recording URLs cannot be read, so a span withheld with them is
    served with no URL at all (``without_urls``), as a span is where
    ``organization`` is unknown. Where ``organization`` is unknown nothing is
    returned; a caller serves such a span with no URL at all itself
    (``PageRecordingGate.withholds_every_url``). Each query runs under
    ``_bounded_lookup``.
    """
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot

    if organization is None:
        return {}
    memo = {} if memo is None else memo
    ids = {
        call_id
        for call_execution_id in call_execution_ids
        if (call_id := canonical_call_id(call_execution_id)) is not None
    }
    wanted = {}
    for call_id in ids:
        key = _linked_urls_key(call_id, organization)
        if key in memo:
            continue
        parsed = _as_uuid(call_id)
        if parsed is None:
            memo[key] = frozenset()
        else:
            wanted[parsed] = call_id
    if wanted:
        found: dict[str, set[str]] = {}
        with _bounded_lookup():
            rows = list(
                CallExecution._base_manager.filter(
                    id__in=list(wanted),
                    test_execution__run_test__organization=organization,
                ).values_list(
                    "id",
                    "recording_url",
                    "stereo_recording_url",
                    "provider_call_data",
                    "call_metadata",
                )
            )
        for call_uuid, recording, stereo, provider_data, metadata in rows:
            found[wanted[call_uuid]] = recording_urls_in(
                {
                    "recording_url": recording,
                    "stereo_recording_url": stereo,
                    "provider_call_data": provider_data,
                    "call_metadata": metadata,
                }
            )
        if found:
            by_uuid = {_as_uuid(call_id): call_id for call_id in found}
            with _bounded_lookup():
                snapshots = list(
                    CallExecutionSnapshot._base_manager.filter(
                        call_execution_id__in=list(by_uuid)
                    ).values_list(
                        "call_execution_id",
                        "recording_url",
                        "stereo_recording_url",
                        "provider_call_data",
                    )
                )
            for call_uuid, recording, stereo, provider_data in snapshots:
                found[by_uuid[call_uuid]] |= recording_urls_in(
                    {
                        "recording_url": recording,
                        "stereo_recording_url": stereo,
                        "provider_call_data": provider_data,
                    }
                )
        for call_id in wanted.values():
            # A call found keeps its own URL keys, none included; one not
            # found there stands for every URL.
            memo[_linked_urls_key(call_id, organization)] = (
                frozenset(found[call_id]) if call_id in found else EVERY_URL_KEYS
            )
    return {
        call_id: memo.get(_linked_urls_key(call_id, organization), frozenset())
        for call_id in ids
    }


def resolve_provider_call_ids(
    provider_call_ids: Iterable[Any], organization, memo: dict
) -> dict[str, set[str]]:
    """The simulation calls of ``organization`` that each provider call id names.

    A voice call pulled from a provider is matched to its simulation call by
    the provider's call id too (``customer_call_id`` or
    ``service_provider_call_id``), as the voice-call detail matches it. One
    query for the page, none when no id is given, deleted calls included;
    each call found is entered in ``memo`` with its run test, so
    ``withheld_linked_call_ids`` asks nothing more for it. Each provider id
    asked is entered in ``memo`` too, found or not, so a later page sharing
    the memo asks nothing for it again. Returns the call ids found by
    stripped provider id; an id that names no call there is not in it.

    A provider id alone is not taken for a link where ``organization`` is
    unknown: every pulled voice call carries one, production calls included,
    and it names no call until it is looked up. Nothing is returned then.

    Neither provider id column of ``CallExecution`` is indexed, so the one
    query cannot seek by provider id: its cost grows with the calls it has
    to read (the organization's, at best), as the voice-call detail's own
    lookup by provider id does. It runs once per page that names any
    provider id not yet in ``memo``, under ``_bounded_lookup``.
    """
    from django.db.models import Q

    from simulate.models import CallExecution

    if organization is None:
        return {}
    organization_id = str(getattr(organization, "id", organization))
    wanted = {
        str(provider_call_id).strip()
        for provider_call_id in provider_call_ids
        if provider_call_id is not None and str(provider_call_id).strip()
    }
    if not wanted:
        return {}
    unknown = {
        provider_call_id
        for provider_call_id in wanted
        if ("provider_call", organization_id, provider_call_id) not in memo
    }
    if unknown:
        calls = CallExecution._base_manager.filter(
            Q(customer_call_id__in=unknown) | Q(service_provider_call_id__in=unknown),
            test_execution__run_test__organization=organization,
        )
        with _bounded_lookup():
            rows = list(
                calls.values_list(
                    "id",
                    "customer_call_id",
                    "service_provider_call_id",
                    "test_execution__run_test_id",
                )
            )
        looked_up: dict[str, set[str]] = {}
        for call_id, customer_call_id, service_call_id, run_test_id in rows:
            memo[_linked_key(call_id, organization)] = run_test_id
            for provider_call_id in unknown & {customer_call_id, service_call_id}:
                looked_up.setdefault(provider_call_id, set()).add(str(call_id))
        for provider_call_id in unknown:
            memo[("provider_call", organization_id, provider_call_id)] = frozenset(
                looked_up.get(provider_call_id, ())
            )
    found: dict[str, set[str]] = {}
    for provider_call_id in wanted:
        call_ids = memo[("provider_call", organization_id, provider_call_id)]
        if call_ids:
            found[provider_call_id] = set(call_ids)
    return found


def organization_has_calls(organization, memo: dict | None = None) -> bool:
    """Whether ``organization`` has any simulation run or hosted harness job,
    deleted ones included.

    Any call belongs to a run, so the evidence read runs wherever a simulation
    mark or run reference could name one of the organization's runs, as well
    as wherever it has a call. A hosted harness job may have no run test, so
    an organization with a job and no run is counted too. Up to two ``EXISTS``
    queries under ``_bounded_lookup``, run tests first and hosted harness jobs
    only where it has none, answered into ``memo``, so a request sharing the
    memo asks them once. ``True`` where ``organization`` is unknown: no run
    can be ruled out then. The queries filter by the organization's id, so an
    organization given as any object with an ``id`` (or as the id itself) is
    asked as the model is.
    """
    from simulate.models import HostedHarnessJob, RunTest

    if organization is None:
        return True
    memo = {} if memo is None else memo
    organization_id = getattr(organization, "id", organization)
    key = ("organization_runs", str(organization_id))
    if key not in memo:
        with _bounded_lookup():
            memo[key] = (
                RunTest._base_manager.filter(organization_id=organization_id).exists()
                or HostedHarnessJob._base_manager.filter(
                    organization_id=organization_id
                ).exists()
            )
    return cast(bool, memo[key])


# --- Recording URLs -------------------------------------------------------------

# Escaped slashes and printable ASCII ``\u00XX`` escapes a JSON encoder may write.
_ESCAPED_SLASHES = ("\\/", "\\u002f", "\\u002F")
_ASCII_UNICODE_ESCAPE = re.compile(r"\\u00([2-6][0-9a-fA-F]|7[0-9a-eA-E])")

# One slash of a URL in free text: ``/`` or ``%2f`` (percent-encoded once or
# more), behind any number of backslashes or encoded backslashes, or
# ``u002f`` behind at least one, so each slash may be spelt its own way.
_SLASH_IN_TEXT = (
    r"(?:(?:\\|%(?:25)*5[Cc])*(?:/|%(?:25)*2[Ff])"
    r"|(?:\\|%(?:25)*5[Cc])+u002[Ff])"
)

# A URL inside free text: a scheme, then ``:`` as written or percent-encoded
# once or more, then two slashes (``_SLASH_IN_TEXT``), then everything up to a
# quote, a space, an angle bracket or a backslash that escapes neither a
# slash nor a percent sign. The scheme is bounded, so a long run of letters
# and digits is not scanned again from every position. Groups do not
# capture: ``findall`` reads whole matches. A spelling this misses but
# ``_is_url_text`` reads (a scheme letter percent-encoded, say) is caught by
# ``_blank_url_text``, which then serves the text empty.
_URL_IN_TEXT = re.compile(
    r"[A-Za-z][A-Za-z0-9+.\-]{0,31}(?::|%(?:25)*3[Aa])"
    rf"{_SLASH_IN_TEXT}{{2}}"
    r"(?:\\+(?:/|u002[Ff]|(?=%))|[^\s\"'<>\\])*"
)

# Levels of JSON held as text inside JSON held as text that are read; deeper
# text has every URL in it blanked instead.
_MAX_TEXT_DEPTH = 16

# ``_parsed_json_text`` of text that looks like a JSON object or list holding
# a URL but cannot be read: malformed, or nested too deep to parse.
_UNPARSABLE = object()


def normalised_text(text: str) -> str:
    """``text`` as recording URLs and attachment markers are matched in it.

    Escaped slashes (``\\/``, ``\\u002f``), printable ASCII ``\\u00XX`` JSON
    escapes, and percent-encoding are undone a few rounds until the text stops
    changing so a doubly encoded spelling reads as a plain one, and the whole
    text is casefolded. Casefolding all of it, not only the scheme and host, is
    the stricter choice: a path that differs only in case is taken for the same
    recording.
    """
    for _ in range(4):
        decoded = text
        for escaped in _ESCAPED_SLASHES:
            decoded = decoded.replace(escaped, "/")
        decoded = _ASCII_UNICODE_ESCAPE.sub(
            lambda match: chr(int(match.group(1), 16)),
            decoded,
        )
        decoded = unquote(decoded)
        if decoded == text:
            break
        text = decoded
    return text.casefold()


def recording_url_key(url: str) -> str:
    """What a recording URL is recognised by: its normalised host and path.

    The scheme, user info, query string and fragment are left out, so an
    ``http`` spelling or a re-signed query of the same recording still
    matches. A URL with no host or no path is matched whole, so a bare
    mention of a recording host is not taken for a recording.
    """
    text = normalised_text(url.strip())
    try:
        parts = urlsplit(text)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return text
    if not host or not parts.path.strip("/"):
        return text
    return f"{host}:{port}{parts.path}" if port else f"{host}{parts.path}"


def names_recording(key: Any) -> bool:
    """Whether a key of a call's data names a recording."""
    name = str(key)
    return name in RECORDING_URL_FIELDS or "recording" in name.lower()


_BASE64_AUDIO_IN_TEXT = re.compile(
    r"data:audio/[A-Za-z0-9.+\-]+(?:;[A-Za-z0-9.+\-=]+)*;base64,[A-Za-z0-9+/=_-]+",
    re.IGNORECASE,
)


def _holds_base64_audio(text: str) -> bool:
    """Whether ``text`` holds a base64 audio data URI (plain or encoded)."""
    lowered = text.casefold()
    if "data:audio/" in lowered and "base64," in lowered:
        return True
    if "%" not in text and "\\" not in text:
        return False
    norm = normalised_text(text).casefold()
    return "data:audio/" in norm and "base64," in norm


def _is_url_text(text: str) -> bool:
    """Whether ``text`` holds a URL or base64 audio data URI.

    So a URL with its slashes escaped (``https:\\/\\/``, ``\\u002f``) or
    percent-encoded once or more (``%3a%2f%2f``, ``%253a%252f%252f``), in any
    case, is one. Text with no ``%`` and no backslash is read as it is.
    """
    if "://" in text or _holds_base64_audio(text):
        return True
    if "%" not in text and "\\" not in text:
        return False
    return "://" in normalised_text(text)


def _holds_url(value: Any) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _is_url_text(item):
                return True
        elif isinstance(item, dict):
            # A key holding a URL counts too.
            stack.extend(key for key in item if isinstance(key, str))
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def _blank_url_text(text: str) -> str:
    """``text`` with every URL in it blanked, for text that cannot be read.

    Text that still holds a URL as ``_is_url_text`` reads it, spelt in a way
    ``_URL_IN_TEXT`` does not match, is served empty instead, so no URL in
    it is served whatever its spelling.
    """
    blanked = _BASE64_AUDIO_IN_TEXT.sub("", _URL_IN_TEXT.sub("", text))
    return "" if _is_url_text(blanked) else blanked


# --- Attachment references -----------------------------------------------------

# The prefix of the span attribute keys that carry attachment references, which
# a stored span may hold and ingestion does not keep, and the scheme of a
# reference held in message content
# (``tracer.services.attachments.references``).
ATTACHMENT_KEY_PREFIX = "fi.attachment."
ATTACHMENT_SCHEME = "fi-attachment:"
_ATTACHMENT_MARKERS = (ATTACHMENT_SCHEME, ATTACHMENT_KEY_PREFIX)

# A reference inside other text: the scheme, in any case, then everything up
# to a quote, a space, an angle bracket or a backslash.
_ATTACHMENT_IN_TEXT = re.compile(r"fi-attachment:[^\s\"'<>\\]*", re.IGNORECASE)


def names_attachment(key: Any) -> bool:
    """Whether a key of a span's attributes carries attachment references."""
    return str(key).strip().casefold().startswith(ATTACHMENT_KEY_PREFIX)


def _holds_marker(text: str, marker: str) -> bool:
    """Whether ``text`` holds ``marker``, as ``normalised_text`` reads it."""
    if marker in text.casefold():
        return True
    if "%" not in text and "\\" not in text:
        return False
    return marker in normalised_text(text)


def _holds_attachment_marker(text: str) -> bool:
    """Whether ``text`` holds an attachment reference or an attachment key."""
    return any(_holds_marker(text, marker) for marker in _ATTACHMENT_MARKERS)


_ATTACHMENT_MARKER_AT = re.compile(r"fi-attachment:|fi\.attachment\.", re.IGNORECASE)


def preview_without_attachment_markers(preview: Any) -> Any:
    """Shorten a cut JSON-text list preview before its first attachment marker."""
    if not isinstance(preview, str) or not _holds_attachment_marker(preview):
        return preview
    if _unwrapped_json_text(preview.strip()) is None:
        return preview
    body = preview.removesuffix("…")
    found = _ATTACHMENT_MARKER_AT.search(body)
    if found:
        body = body[: found.start()]
    if _holds_attachment_marker(body):
        body = re.split(r"[\\%]", body, maxsplit=1)[0]
    if _holds_attachment_marker(body):
        body = re.split(r"[^\x00-\x7f]", body, maxsplit=1)[0]
    return body + "…"


def _is_reference_text(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.lstrip()[: len(ATTACHMENT_SCHEME)].casefold() == ATTACHMENT_SCHEME
    )


def is_attachment_reference(value: Any) -> bool:
    """Whether ``value`` is an attachment reference held in message content.

    As ingestion reads one (``references.is_attachment_media``): text that
    starts with the scheme, in any case, or an object, or a JSON object held
    as text, whose ``uri`` does.
    """
    if isinstance(value, dict):
        return _is_reference_text(value.get("uri"))
    if not isinstance(value, str):
        return False
    if _is_reference_text(value):
        return True
    stripped = value.strip()
    if not stripped.startswith("{") or ATTACHMENT_SCHEME not in stripped.casefold():
        return False
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return False
    return isinstance(parsed, dict) and _is_reference_text(parsed.get("uri"))


def _url_count(text: str) -> int:
    """How many URLs ``text`` holds, as ``_is_url_text`` reads them."""
    if "%" not in text and "\\" not in text:
        return text.count("://")
    return normalised_text(text).count("://")


def _without_attachment_references(text: str) -> str:
    """``text`` with every attachment reference in it cut out.

    Text that still holds one as ``normalised_text`` reads it (its scheme
    escaped or percent-encoded) is served empty instead. So is text the cut
    joins into a URL it did not hold (``https:`` and an escaped ``\\/\\/``
    either side of a reference), since a URL check made before the cut
    would not see it.
    """
    if not _holds_marker(text, ATTACHMENT_SCHEME):
        return text
    cut = _ATTACHMENT_IN_TEXT.sub("", text)
    if _holds_marker(cut, ATTACHMENT_SCHEME) or _url_count(cut) > _url_count(text):
        return ""
    return cut


def _without_attachment_text(text: str) -> str:
    """Text that looks like a JSON object or list but cannot be read, or
    written back, with every attachment reference in it cut out
    (``_without_attachment_references``); served empty where it still holds
    a key of the attachment namespace, whose entries cannot be told apart
    in it."""
    served = _without_attachment_references(text)
    return "" if _holds_marker(served, ATTACHMENT_KEY_PREFIX) else served


_JSON_TEXT_ROUNDS = 4


def _unwrapped_json_text(text: str) -> str | None:
    """``text`` as a JSON object or list, once a quoted or percent-encoded
    wrapping around it is undone, up to ``_JSON_TEXT_ROUNDS`` layers.

    ``None`` when no object or list is found inside.
    """
    for _ in range(_JSON_TEXT_ROUNDS + 1):
        if text.startswith(("{", "[")):
            return text
        if text.startswith('"'):
            try:
                inner = json.loads(text)
            except (ValueError, RecursionError):
                return None
            if not isinstance(inner, str):
                return None
            text = inner.strip()
        elif "%" in text:
            decoded = unquote(text).strip()
            if decoded == text:
                return None
            text = decoded
        else:
            return None
    return None


def _parsed_json_text(text: str, attachments: bool = False):
    """A JSON object or list held as text that holds a URL, or, with
    ``attachments``, an attachment reference or key.

    ``None`` for text that is not one or holds neither, and ``_UNPARSABLE``
    for text that looks like one and holds either but cannot be read,
    malformed or nested too deep to parse.
    """
    stripped = _unwrapped_json_text(text.strip())
    if stripped is None:
        return None
    if not _is_url_text(stripped) and not (
        attachments and _holds_attachment_marker(stripped)
    ):
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return _UNPARSABLE
    return parsed if isinstance(parsed, (dict, list)) else None


def recording_urls_in(value: Any) -> set[str]:
    """Every recording URL ``value`` holds, as ``recording_url_key`` reads it.

    A URL is a recording URL when it is held, at any depth, under a key that
    names a recording (``names_recording``); a JSON object or list held as
    text is read too, and of such text that cannot be read, every URL found
    in it. Used to recognise the same recording under any other key of the
    payload being served.
    """
    keys: set[str] = set()
    stack = [(value, False)]
    while stack:
        item, under_recording = stack.pop()
        if isinstance(item, str):
            parsed = _parsed_json_text(item)
            if parsed is _UNPARSABLE:
                if under_recording:
                    keys.update(
                        recording_url_key(url) for url in _URL_IN_TEXT.findall(item)
                    )
            elif parsed is not None:
                stack.append((parsed, under_recording))
            elif under_recording and _is_url_text(item) and item.strip():
                keys.add(recording_url_key(item))
        elif isinstance(item, dict):
            for key, child in item.items():
                stack.append((child, under_recording or names_recording(key)))
        elif isinstance(item, (list, tuple)):
            stack.extend((child, under_recording) for child in item)
    keys.discard("")
    return keys


def _is_recording_value(value: Any, urls: frozenset | set) -> bool:
    """Whether ``value`` is a string equal to one of ``urls`` (keys)."""
    return (
        bool(urls)
        and isinstance(value, str)
        and _is_url_text(value)
        and recording_url_key(value) in urls
    )


def _empty_like(value: Any) -> Any:
    """An empty copy of a container: a dict for a dict, a list otherwise."""
    return {} if isinstance(value, dict) else []


def _put(target: Any, key: Any, value: Any) -> None:
    if isinstance(target, dict):
        target[key] = value
    else:
        target.append(value)


def _scrub_text(text: str, urls: frozenset, depth: int) -> tuple[str, bool]:
    """A JSON object or list held as text, with its recordings and attachment
    references left out, and whether anything was.

    Text that cannot be read (``_parsed_json_text``), that lies deeper than
    ``_MAX_TEXT_DEPTH`` texts, or that cannot be written back has every URL
    in it blanked instead, so it serves no recording. Every attachment
    reference left in the text is cut out of it
    (``_without_attachment_references``), and such text that still holds a
    key of the attachment namespace is served empty
    (``_without_attachment_text``).
    """
    parsed = _parsed_json_text(text, attachments=True)
    if parsed is None:
        served = _without_attachment_references(text)
        return served, served != text
    if parsed is _UNPARSABLE or depth >= _MAX_TEXT_DEPTH:
        blanked = _without_attachment_text(_blank_url_text(text))
        return blanked, blanked != text
    scrubbed, changed = _scrub(parsed, urls, depth + 1)
    if not changed:
        served = _without_attachment_references(text)
        return served, served != text
    try:
        return json.dumps(scrubbed), True
    except (RecursionError, TypeError, ValueError):
        return _without_attachment_text(_blank_url_text(text)), True


def _scrub(value: Any, urls: frozenset, depth: int = 0) -> tuple[Any, bool]:
    """``without_recordings`` of ``value``, and whether anything was left out.

    An entry under a key of the attachment namespace, and an attachment
    reference (``is_attachment_reference``), are left out as a recording is.
    Walked with an explicit stack, so no nesting depth raises
    ``RecursionError``. Key and list order are kept; a tuple reads as a list.
    """
    if isinstance(value, str):
        return _scrub_text(value, urls, depth)
    if not isinstance(value, (dict, list, tuple)):
        return value, False
    changed = False
    root = _empty_like(value)
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        is_dict = isinstance(source, dict)
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, child in items:
            left_out = (
                (is_dict and names_recording(key) and _holds_url(child))
                or (is_dict and names_attachment(key))
                or is_attachment_reference(child)
                or _is_recording_value(child, urls)
            )
            if left_out:
                changed = True
                continue
            if isinstance(child, (dict, list, tuple)):
                copy = _empty_like(child)
                stack.append((child, copy))
            elif isinstance(child, str):
                copy, text_changed = _scrub_text(child, urls, depth)
                changed = changed or text_changed
            else:
                copy = child
            _put(target, key, copy)
    return root, changed


def without_recordings(value: Any, urls: Iterable[str] | None = None) -> Any:
    """A copy of ``value`` with every entry that names a recording and holds a
    URL left out, at any depth.

    A provider's raw call payload held as JSON text is read, and written back
    without its recordings; such text that cannot be read has every URL in it
    blanked. An entry that names a recording but holds no URL (a flag, an
    offset) is kept. ``urls``, recording URL keys (``recording_url_key``),
    also leaves out any string equal to one of them, under any key or in any
    list. Where ``urls`` holds ``EVERY_URL_KEY``, every URL left is then
    left out too (``without_urls``).
    """
    if not isinstance(urls, frozenset):
        urls = frozenset(urls or ())
    served = _scrub(value, urls)[0]
    return _without_urls(served) if EVERY_URL_KEY in urls else served


# Punctuation a sentence may close a URL in free text with.
_TRAILING_PUNCTUATION = ".,;:!?)]}"


def _cut_recording_urls(text: str, urls: frozenset) -> str:
    """``text`` with every URL in it that is one of ``urls`` (keys), spelt
    as ``_URL_IN_TEXT`` finds it, cut out, a sentence's closing punctuation
    aside."""

    def _cut(match: re.Match[str]) -> str:
        found = match.group(0)
        bare = found.rstrip(_TRAILING_PUNCTUATION)
        if recording_url_key(found) in urls or recording_url_key(bare) in urls:
            return found[len(bare) :]
        return found

    return _URL_IN_TEXT.sub(_cut, text)


def _cut_from_every_leaf(text: str, urls: frozenset, depth: int) -> str:
    """``text`` with ``_cut_recording_urls`` run on every string in it.

    A JSON object or list held as text is read, each string leaf in it is
    cut (and read again where it holds JSON itself, up to
    ``_MAX_TEXT_DEPTH`` texts deep), and it is written back where anything
    was cut; key and list order are kept. Any other text, and text that
    cannot be read or written back, is cut as it is. Walked with an
    explicit stack, so no nesting depth raises ``RecursionError``.
    """
    parsed = _parsed_json_text(text)
    if parsed is None or parsed is _UNPARSABLE or depth >= _MAX_TEXT_DEPTH:
        return _cut_recording_urls(text, urls)
    changed = False
    root = _empty_like(parsed)
    stack = [(parsed, root)]
    while stack:
        source, target = stack.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, child in items:
            if isinstance(child, (dict, list, tuple)):
                copy = _empty_like(child)
                stack.append((child, copy))
            elif isinstance(child, str):
                copy = _cut_from_every_leaf(child, urls, depth + 1)
                changed = changed or copy != child
            else:
                copy = child
            _put(target, key, copy)
    if not changed:
        return text
    try:
        return json.dumps(root)
    except (RecursionError, TypeError, ValueError):
        return _cut_recording_urls(text, urls)


def text_without_recordings(text: Any, urls: Iterable[str] | None) -> Any:
    """``text``, a cell of free text, with every one of ``urls`` (keys) in it
    left out.

    For an export column that is not a recording field but may quote one,
    such as an eval reason: text equal to a recording reads empty, and a
    JSON object or list held as text is written back without the recordings
    (``without_recordings``). Then, on every string the text still holds
    (each string of such JSON, or the text itself), any URL that is one of
    ``urls``, spelt as ``_URL_IN_TEXT`` finds it, a sentence's closing
    punctuation aside, is cut out of it (``_cut_from_every_leaf``), so a
    recording quoted in a sentence inside JSON is left out too; last, the
    whole text is cut so too, a recording held as a JSON key included.
    Where ``urls`` holds ``EVERY_URL_KEY``, every URL left is then cut out
    too (``without_urls``). With no ``urls`` at all, the text still serves
    no attachment reference (``without_attachment_references``), as it does
    with them. Anything not a string is returned as it is.
    """
    if not isinstance(text, str):
        return text
    if not urls:
        return _text_without_attachments(text, 0)
    if not isinstance(urls, frozenset):
        urls = frozenset(urls)
    if _is_recording_value(text, urls):
        return ""
    scrubbed, _ = _scrub_text(text, urls, 0)
    served = _cut_recording_urls(_cut_from_every_leaf(scrubbed, urls, 0), urls)
    return _without_urls(served) if EVERY_URL_KEY in urls else served


def call_recording_source(call: Any) -> dict:
    """The fields of a call that hold its own recordings, for ``source``."""
    return {
        field: getattr(call, field, None)
        for field in (
            "recording_url",
            "stereo_recording_url",
            "provider_call_data",
            "call_metadata",
        )
    }


def withhold_call_recordings(data: dict, source: Any = None) -> dict:
    """``data``, a serialized call or snapshot, with its recordings withheld.

    The recording fields read ``None``, ``recordings`` reads empty, and every
    other value is passed through ``without_recordings``, which also leaves
    out any string equal to one of the call's own recording URLs
    (``recording_urls_in`` of ``data`` and of ``source``, such as
    ``call_recording_source(call)`` where ``data`` was withheld before) whatever
    key holds it. Changes ``data`` in place and returns it.
    """
    urls = frozenset(recording_urls_in(data) | recording_urls_in(source))
    for key, value in list(data.items()):
        if key in _CALL_RECORDING_FIELDS:
            data[key] = None
        elif key == "recordings":
            data[key] = {}
        elif _is_recording_value(value, urls):
            data[key] = None
        else:
            data[key] = _cut_text_leaves(without_recordings(value, urls), urls)
    return data


def _cut_text_leaves(value: Any, urls: frozenset) -> Any:
    """``value`` with ``text_without_recordings`` run on every string in it.

    So a sentence that quotes one of ``urls`` (an eval reason, a summary, a
    transcript turn) has the recording cut out of it, as the export does for
    the same text. Shape, key and list order are kept; a tuple reads as a
    list. Walked with an explicit stack, so no nesting depth raises
    ``RecursionError``.
    """
    if not urls:
        return value
    if isinstance(value, str):
        return text_without_recordings(value, urls)
    if not isinstance(value, (dict, list, tuple)):
        return value
    root = _empty_like(value)
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, child in items:
            if isinstance(child, (dict, list, tuple)):
                copy = _empty_like(child)
                stack.append((child, copy))
            elif isinstance(child, str):
                copy = text_without_recordings(child, urls)
            else:
                copy = child
            _put(target, key, copy)
    return root


def _blank_urls(value: Any) -> Any:
    """``value`` with its shape kept and every string holding a URL read ``None``.

    Walked with an explicit stack, so no nesting depth raises ``RecursionError``.
    """
    if not isinstance(value, (dict, list, tuple)):
        return None if isinstance(value, str) and _is_url_text(value) else value
    root = _empty_like(value)
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, child in items:
            if isinstance(child, (dict, list, tuple)):
                copy = _empty_like(child)
                stack.append((child, copy))
            elif isinstance(child, str) and _is_url_text(child):
                copy = None
            else:
                copy = child
            _put(target, key, copy)
    return root


def withhold_span_payload(
    data: dict, source: Any = None, *, urls: Iterable[str] | None = None
) -> dict:
    """``data``, a row or detail of a span linked to a withheld call, with its
    recordings withheld.

    For the tracer's voice-call and span payloads. A top-level entry that
    names a recording and holds a URL reads ``None``, except ``recording``,
    which keeps its shape with every URL in it read ``None``;
    ``recording_available`` reads ``False``. Every other value is passed
    through ``without_recordings`` with the recording URLs of the payload and
    of ``source``, the span attributes it was built from
    (``recording_urls_in``), so the same recording under any other key, a raw
    provider payload held as text included, is left out too. ``urls``,
    recording URL keys a caller has already read (those of every span of a
    trace, say), is used in their place, so neither is read again; it must
    hold those of ``data``. Where ``urls`` holds ``EVERY_URL_KEY``, the
    payload is served with no URL at all: ``without_recordings``, which
    every other value is passed through, then leaves out every URL left
    (``without_urls``). No attachment reference is served either: a
    top-level entry under a key of the attachment namespace is left out, a
    top-level attachment reference reads ``None``, ``recording`` serves
    none (``without_attachment_references``), and ``without_recordings``
    leaves out those at any depth. Changes ``data`` in place and returns it.
    """
    if urls is None:
        urls = recording_urls_in(data) | recording_urls_in(source)
    if not isinstance(urls, frozenset):
        urls = frozenset(urls)
    for key, value in list(data.items()):
        if names_attachment(key):
            del data[key]
        elif key == "recording" and isinstance(value, dict):
            data[key] = _blank_urls(without_attachment_references(value))
        elif key == "recording_available":
            data[key] = False
        elif names_recording(key) and _holds_url(value):
            data[key] = None
        elif _is_recording_value(value, urls) or is_attachment_reference(value):
            data[key] = None
        else:
            data[key] = without_recordings(value, urls)
    return data


# --- Every URL, where the linked call cannot be read ----------------------------


def _text_without_urls(text: str, depth: int) -> str:
    """``text`` with every URL and attachment reference in it cut out: a JSON
    object or list held as text is read and written back without them; any
    other text has each URL in it cut out (``_blank_url_text``), and each
    attachment reference (``_without_attachment_references``)."""
    raw = _unwrapped_json_text(text.strip())
    if raw is None:
        served = _blank_url_text(text) if _is_url_text(text) else text
        return _without_attachment_references(served)
    if depth >= _MAX_TEXT_DEPTH:
        # Too many texts deep to read: served empty, whatever it holds.
        return ""
    # A key may only read as a URL after its JSON escapes are decoded.
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        # Text that looks like JSON but cannot be read (a number too long to
        # read, or nesting too deep) may spell a URL with JSON escapes that
        # only reading would decode: served empty where it holds any escape.
        # Otherwise each URL and attachment reference is cut out of it, and
        # it is served empty where it still holds an attachment key.
        if "\\" in raw:
            return ""
        return _without_attachment_text(_blank_url_text(text))
    scrubbed, changed = _container_without_urls(parsed, depth + 1)
    # A duplicate key can discard a URL or an attachment reference that was
    # present in the source text, spelt plainly or with JSON escapes, so such
    # text is written back.
    if (
        not changed
        and "\\" not in raw
        and not _is_url_text(raw)
        and not _holds_attachment_marker(raw)
    ):
        return text
    try:
        return json.dumps(scrubbed)
    except (RecursionError, TypeError, ValueError):
        # The original text can still hold a URL in an escaped key.
        return ""


def _container_without_urls(value: Any, depth: int) -> tuple[Any, bool]:
    """Copy the container in order and report whether a URL or an attachment
    entry was removed.

    An entry whose key holds a URL, and an entry under a key of the
    attachment namespace (``names_attachment``), are left out; each string
    is passed through ``_text_without_urls``. Walked with an explicit stack,
    so no nesting depth raises ``RecursionError``. Key and list order are
    kept; a tuple reads as a list.
    """
    root = _empty_like(value)
    changed = False
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        is_dict = isinstance(source, dict)
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, child in items:
            if (is_dict and names_attachment(key)) or (
                isinstance(key, str) and _is_url_text(key)
            ):
                changed = True
                continue
            if isinstance(child, (dict, list, tuple)):
                copy = _empty_like(child)
                stack.append((child, copy))
            elif isinstance(child, str):
                copy = _text_without_urls(child, depth)
                changed = changed or copy != child
            else:
                copy = child
            _put(target, key, copy)
    return root, changed


def _without_urls(value: Any) -> Any:
    if isinstance(value, str):
        return _text_without_urls(value, 0)
    if isinstance(value, (dict, list, tuple)):
        return _container_without_urls(value, 0)[0]
    return value


def without_urls(value: Any) -> Any:
    """A copy of ``value`` with every URL in it left out, under any key.

    For a span withheld where the organization is unknown, or whose call id
    names no call of the organization: the call cannot be looked up, so its
    own recording URLs, which the span may hold under a key that names no
    recording, cannot be read (``linked_call_recording_urls`` answers
    nothing, or ``EVERY_URL_KEYS``). Rather than serve them, every URL is
    left out, recording or not: a string that is a URL reads empty, a URL
    inside other text is cut out of it, and a JSON object or list held as
    text is written back without its URLs. An entry whose key holds a URL
    is left out. No attachment reference is left either: an entry under a
    key of the attachment namespace is left out, and a reference is cut out
    of the text that holds it. Anything else not a string is kept.
    """
    return _without_urls(value)


def withhold_every_url(data: dict) -> dict:
    """Return ``data`` itself with every top-level entry whose key holds a
    URL, or whose key is of the attachment namespace, left out, and every
    remaining value passed through ``without_urls``. Changes ``data`` in
    place."""
    for key, value in list(data.items()):
        if names_attachment(key) or (isinstance(key, str) and _is_url_text(key)):
            del data[key]
        else:
            data[key] = without_urls(value)
    return data


# --- Attachment references, on every list, export and raw read ---------------


def _text_without_attachments(text: str, depth: int) -> str:
    """``text`` with every attachment reference in it left out, and nothing
    else changed.

    Text that holds neither marker is returned as it is. A JSON object or
    list held as text is read, walked (``_strip_attachments``) and written
    back where anything was left out; such text that cannot be read, lies
    deeper than ``_MAX_TEXT_DEPTH`` texts or cannot be written back is
    served as ``_without_attachment_text`` serves it. Any other text has
    each reference cut out of it (``_without_attachment_references``).
    """
    if not _holds_attachment_marker(text):
        return text
    stripped = _unwrapped_json_text(text.strip())
    if stripped is None:
        return _without_attachment_references(text)
    if depth >= _MAX_TEXT_DEPTH:
        return _without_attachment_text(text)
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return _without_attachment_text(text)
    if not isinstance(parsed, (dict, list)):
        return _without_attachment_references(text)
    served, changed = _strip_attachments(parsed, depth + 1)
    if not changed:
        return _without_attachment_references(text)
    try:
        return json.dumps(served)
    except (RecursionError, TypeError, ValueError):
        return _without_attachment_text(text)


def _strip_attachments(value: Any, depth: int = 0) -> tuple[Any, bool]:
    """``value`` with every attachment reference left out, as ``_scrub``
    leaves one out, and whether anything was. Nothing else is changed:
    no URL, recording or not, is touched.

    Walked with an explicit stack, so no nesting depth raises
    ``RecursionError``. Key and list order are kept; a tuple reads as a
    list. A value with nothing left out is returned as it is.
    """
    if isinstance(value, str):
        served = _text_without_attachments(value, depth)
        return served, served != value
    if not isinstance(value, (dict, list, tuple)):
        return value, False
    changed = False
    root = _empty_like(value)
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        is_dict = isinstance(source, dict)
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, child in items:
            if (is_dict and names_attachment(key)) or is_attachment_reference(child):
                changed = True
                continue
            if isinstance(child, (dict, list, tuple)):
                copy = _empty_like(child)
                stack.append((child, copy))
            elif isinstance(child, str):
                copy = _text_without_attachments(child, depth)
                changed = changed or copy != child
            else:
                copy = child
            _put(target, key, copy)
    return (root if changed else value), changed


def without_attachment_references(value: Any) -> Any:
    """``value``, span content as a list, an export or a raw read serves
    it, with no attachment reference in it.

    An entry under a key of the attachment namespace and an attachment
    reference (``is_attachment_reference``) are left out at any depth, a
    reference inside other text is cut out of it, and a JSON object or list
    held as text is read too; ``value`` itself read as a reference is served
    as ``None``. This is the treatment a withheld payload gets
    (``without_recordings``), with nothing else changed: recordings and
    other URLs are kept. Only the detail reads, once the recording gate has
    passed the whole trace, serve references, which the attachment
    projection beside them resolves.
    """
    if is_attachment_reference(value):
        return None
    return _strip_attachments(value)[0]


def without_attachment_attributes(attributes: Any) -> Any:
    """``attributes``, a span's attributes as a list, an export or a raw read
    serves them, with no entry under a key of the attachment namespace
    (``names_attachment``) and no attachment reference in any value
    (``without_attachment_references``; an entry whose value is one is
    left out).

    The one filter every generic attribute output runs: attachments reach a
    client only through the authorized attachment projection of the detail
    reads and the attachment routes. Anything not a dict is returned as it
    is; a dict is returned as a new dict.
    """
    if not isinstance(attributes, dict):
        return attributes
    served = {}
    for key, value in attributes.items():
        if names_attachment(key) or is_attachment_reference(value):
            continue
        served[key] = _strip_attachments(value)[0]
    return served
