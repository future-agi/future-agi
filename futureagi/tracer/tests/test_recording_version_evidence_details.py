"""The trace detail, the span detail by its bare id and the voice call detail
read every stored version of the spans of their trace for its recording
verdict, as the lists do.

The detail read serves the latest version of each span. Where a span of the
trace also has a superseded or deleted stored row, the evidence of every
stored row is read (not its content): an earlier version naming a run that
keeps no recordings withholds them, one naming a run that keeps them serves
them, and a read that fails leaves the detail unavailable. A trace with no
such row reads no evidence. Where neither the rows served (a call or a
simulation mark they name) nor the organization (a simulation run or hosted
job, or an unknown organization) start the read, one candidate probe of
every stored row, older and deleted versions included, sent through the
detail's analytics, asks first: the read's own candidate test, the number of
rows, a read of every column the read's statement reads, the overflow
modes it runs under, and ``final`` and the table filters it runs under,
under that statement's per-query caps at half its memory cap. A trace it
finds a candidate in, one with more rows than the read takes, one whose
probe ran under an overflow mode other than ``throw`` (so that it may have
stopped reading early), one whose probe ran with ``final`` on or with a
table filter (so that a stored row may have been hidden from it), and one
whose probe overruns its caps are read; one it finds none in, within those
bounds, under ``throw``, with ``final`` off and with no table filter, is
served with no evidence read; a probe that fails, runs out of time or
returns no row of the trace leaves the detail unavailable. In each case the
latest version names nothing, and, unless a test seeds one, the
organization has no simulation run or hosted job and no call.

Which tests pin the gate, against six reverts. Revert A removes the gate. It
keeps the call signatures (such as ``analytics=``), and with the gate drops
only the shared candidate test and the probe's statement: the read then
always runs where a row is unserved. Revert B removes the candidate probe
only: the read is then skipped wherever the rows served and the organization
start none. Revert C keeps the probe and its statement, the row count column
included, but ignores the count: the probe's rows are read without
``ev_rows``, so a trace no stored row of which is a candidate is then skipped
however many rows it has. Revert D keeps the probe but drops its read of the
statement's columns (``ev_read``). Revert E keeps the probe but drops its
overflow modes (``ev_read_overflow``, ``ev_leaf_overflow``,
``ev_timeout_overflow`` and ``ev_timeout_leaf_overflow``): the statement
returns none of them, and a probe
that may have stopped reading early is read as one that read every row.
Revert F keeps the probe but drops ``final`` and its table filters
(``ev_final`` and ``ev_table_filters``): the statement returns neither, and
a probe that ran with ``final`` on or with a table filter is read as one
from which no stored row was hidden. A test labelled "Guard:" passes on
revert A: it keeps the read from being lost, but does not pin the gate.
Each test says too whether it fails on revert B; only the tests that say so
fail on revert C, revert D, revert E or revert F.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import Mock

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException
from django.core.cache import cache
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    RECORDING_URL,
    evidence_execute_for,
)
from simulate.models import HostedHarnessJob, RunTest
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.clickhouse.application_read_policy import is_application_read
from tracer.services.clickhouse.client import ClickHouseClient
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2 import trace_detail_reads
from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.test_recording_resource_trigger import _job_without_run_test
from tracer.tests.test_recording_trace_detail_parity import (
    NO_RECORDINGS,
    RECORDINGS,
    RUN_TEST_ID_KEY,
    _assert_strict,
    _content,
    _marked,
    _run,
    _text,
    _url_count,
)
from tracer.tests.test_simulation_call_recordings import (
    CHILD_ATTRIBUTES,
    linked_attributes,
    span_row,
)
from tracer.tests.test_simulation_call_recordings_lists import _Seeded
from tracer.views import observation_span as span_views
from tracer.views import trace as trace_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


# One stored row of a span, as the stand-ins of the trace store read it: its
# attributes, its metadata and its resource attributes.
_Row = tuple[dict[str, Any], dict[str, Any], dict[str, Any]]


def _kind(sql: str) -> str:
    """Which statement ``sql`` is: ``candidate`` (the candidate probe of every
    stored row, sent through the detail's analytics), ``probe`` (the size
    probe of the evidence read) or ``evidence``."""
    # First: the candidate probe counts its rows too (``AS ev_rows``).
    if "AS ev_candidate" in sql:
        return "candidate"
    if "AS ev_rows" in sql:
        return "probe"
    return "evidence"


def _reads_tags(sql: str) -> bool:
    """Whether ``sql`` reads the tags of the trace's own row, for the header of a
    trace that exists only in the store. It takes no part in the evidence."""
    return "argMax(tags, _version)" in sql


class _Sent(NamedTuple):
    """One statement as the stand-ins of the trace store recorded it: the way
    it came (``route``: ``"analytics"``, the detail's analytics service, or
    ``"evidence_execute"``), its text, parameters and settings, its wall
    (``timeout_ms``) and the time the server was asked to stop it at
    (``cap_ms``), where given."""

    route: str
    sql: str
    params: Any
    settings: Any
    timeout_ms: Any
    cap_ms: Any = None


# The way each kind of statement comes: the candidate probe through the
# detail's analytics service, the size probe and the evidence statements of
# the read through ``evidence_execute``.
_ROUTES = {
    "candidate": "analytics",
    "probe": "evidence_execute",
    "evidence": "evidence_execute",
}


def _routes(sent: list[_Sent]) -> list[tuple[str, str]]:
    """``(kind, route)`` of each statement recorded in ``sent``, in order."""
    return [(_kind(statement.sql), statement.route) for statement in sent]


def _kinds(sent: list[_Sent]) -> list[str]:
    """The kind of each statement recorded in ``sent``, in the order sent,
    each checked to have come its own way (``_ROUTES``). A detail answers any
    failure of a stand-in with 503, so the routes are asserted here, in the
    test body, never inside a stand-in."""
    routes = _routes(sent)
    assert [(kind, _ROUTES[kind]) for kind, _ in routes] == routes, routes
    return [kind for kind, _ in routes]


def _assert_probe_then_read(sent: list[_Sent]) -> None:
    """The candidate probe was sent first, and the evidence read ran."""
    kinds = _kinds(sent)
    assert kinds[:1] == ["candidate"], kinds
    assert "evidence" in kinds, kinds


def _assert_read_without_probe(sent: list[_Sent]) -> None:
    """The evidence read ran with no candidate probe: what the detail serves,
    or its trace row, started it."""
    kinds = _kinds(sent)
    assert "evidence" in kinds, kinds
    assert "candidate" not in kinds, kinds


def _older(
    attributes: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    resources: dict[str, Any] | None = None,
) -> _Row:
    """An older stored row of a span, holding only what is given."""
    return (attributes or {}, metadata or {}, resources or {})


def _plain_attributes() -> dict[str, Any]:
    """A pulled voice call's attributes with its recordings and an ordinary
    URL, as ``_content`` holds them, but no raw provider log: nothing in them
    is a candidate of the evidence read."""
    return {key: value for key, value in _content().items() if key != "raw_log"}


def _plain_voice_attributes() -> dict[str, Any]:
    """A pulled voice call's attributes, as ``linked_attributes`` holds them
    with no link, but no raw provider log: nothing in them is a candidate of
    the evidence read."""
    attributes = linked_attributes(None)
    return {key: value for key, value in attributes.items() if key != "raw_log"}


def _stored(rows: Sequence[dict[str, Any]], resources: Mapping[str, str]) -> list[_Row]:
    """The stored rows of a trace that a detail read holds, as the trace store
    holds them: each served span's attributes, metadata and resource
    attributes, and the resource attributes held for a span it served no row
    of."""
    served = {str(row["id"]) for row in rows}
    return [
        *(
            (
                dict(row["attrs_string"]),
                json.loads(row.get("metadata_json") or "{}"),
                json.loads(resources.get(str(row["id"]), "{}")),
            )
            for row in rows
        ),
        *(
            ({}, {}, json.loads(text))
            for span_id, text in resources.items()
            if span_id not in served
        ),
    ]


def _named(name: str) -> bool:
    """Whether a key or a path is a link spelling or a ``fi.simulator.`` or
    ``fi.simulation.`` key, as the evidence read's ``_named`` asks it."""
    return (
        name in simulation_recordings.SIMULATOR_CALL_EXECUTION_KEYS
        or name.startswith(simulation_recordings._LINK_PREFIX)
        or name.startswith(simulation_recordings._MARK_PREFIX)
    )


def _paths(document: Any, prefix: str = "") -> Iterator[str]:
    """Every path of a JSON object, each key dotted under its parents, its
    parents included: at least the paths ``JSONAllPaths`` lists."""
    if isinstance(document, dict):
        for name, value in document.items():
            path = f"{prefix}{name}"
            yield path
            yield from _paths(value, f"{path}.")


def _candidate(row: _Row, *, provider_ids: bool = True) -> bool:
    """Whether a stored row is a candidate of the evidence read, as the
    stand-in of the trace store answers the candidate probe. Never narrower
    than the read's own test (``evidence_candidate_aliases``): an attribute
    key that is a link spelling or a ``fi.simulator.``/``fi.simulation.`` key
    (``ev_c_keys``); a token of the read in the attributes' text, whole or
    any one value (``ev_c_x``, ``ev_c_s_eval``, ``ev_c_s_meta``); a
    ``raw_log`` attribute (``ev_c_s_raw``); or such a path of the metadata
    (``ev_c_m``) or of the resource attributes (``ev_c_r``)."""
    attributes, metadata, resources = row
    extra_tokens = (
        simulation_recordings._EXTRA_TOKENS
        if provider_ids
        else simulation_recordings._EXTRA_TOKENS_WITHOUT_RAW_LOG
    )
    tokens = (*extra_tokens, *simulation_recordings._TEXT_TOKENS)
    texts = [
        json.dumps(attributes, default=str),
        *(value for value in attributes.values() if isinstance(value, str)),
    ]
    return (
        any(_named(str(key)) for key in attributes)
        or any(token in text for text in texts for token in tokens)
        or (provider_ids and simulation_recordings._RAW_LOG_KEY in attributes)
        or any(_named(path) for path in _paths(metadata))
        or any(_named(path) for path in _paths(resources))
    )


def _cap_overrun() -> Exception:
    """A statement's overrun of its own per-query read cap, as the server
    raises it (``is_cap_overrun``)."""
    return ServerException("Limit for bytes to read", code=ErrorCodes.TOO_MANY_BYTES)


def _memory_overrun() -> Exception:
    """A statement's overrun of its own per-query memory cap, as the server
    raises it, in the wording ``is_cap_overrun`` reads as that cap."""
    wording = simulation_recordings._PER_QUERY_MEMORY_LIMITS[0]
    return ServerException(
        f"DB::Exception: {wording}: would use 1.00 GiB",
        code=ErrorCodes.MEMORY_LIMIT_EXCEEDED,
    )


# The overflow modes the candidate probe returns, each as its column and the
# setting it reads: under any mode but ``throw``, a statement that reaches a
# limit the setting governs stops reading early.
_OVERFLOW_MODES = (
    ("ev_read_overflow", "read_overflow_mode"),
    ("ev_leaf_overflow", "read_overflow_mode_leaf"),
    ("ev_timeout_overflow", "timeout_overflow_mode"),
    ("ev_timeout_leaf_overflow", "timeout_overflow_mode_leaf"),
    ("ev_set_overflow", "set_overflow_mode"),
    ("ev_group_by_overflow", "group_by_overflow_mode"),
    ("ev_result_overflow", "result_overflow_mode"),
    ("ev_distinct_overflow", "distinct_overflow_mode"),
)
_OVERFLOW_COLUMNS = tuple(name for name, _ in _OVERFLOW_MODES)

# The values of an overflow mode under which a statement stops reading early,
# as the probe's comparison reads them: ``break``, and any other text that is
# not ``throw``, in any case.
_STOPPING_MODES = [
    pytest.param("break", id="break"),
    pytest.param("", id="empty"),
    pytest.param("BREAK", id="upper-case-break"),
]

# The settings the candidate probe returns that can hide a stored row from it,
# each as its column and the expression that reads it, then the value each
# has where it hides none, the server's default: ``final`` off, and no table
# filter, as ``toString`` writes the empty map.
_ROW_SETTINGS = (
    ("ev_final", "getSetting('final')"),
    ("ev_table_filters", "toString(getSetting('additional_table_filters'))"),
    ("ev_limit", "getSetting('limit')"),
    ("ev_offset", "getSetting('offset')"),
    ("ev_result_filter", "toString(getSetting('additional_result_filter'))"),
)
_ROW_SETTING_COLUMNS = tuple(name for name, _ in _ROW_SETTINGS)
_ROW_DEFAULTS: dict[str, Any] = {
    "ev_final": 0,
    "ev_table_filters": "{}",
    "ev_limit": 0,
    "ev_offset": 0,
    "ev_result_filter": "",
}


def _modes(given: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The settings of a candidate probe row, in the probe's order: each
    overflow mode ``throw``, then ``final`` off (0) and no table filter
    (``{}``), the server's defaults, but those ``given``."""
    return {
        **dict.fromkeys(_OVERFLOW_COLUMNS, "throw"),
        **_ROW_DEFAULTS,
        **(given or {}),
    }


# The columns of the candidate probe, as the store's driver returns them.
_PROBE_COLUMNS = [
    ("ev_project_id", "String"),
    ("ev_trace_id", "String"),
    ("ev_candidate", "UInt8"),
    ("ev_rows", "UInt64"),
    ("ev_read", "UInt8"),
    *((name, "String") for name in _OVERFLOW_COLUMNS),
    ("ev_final", "Bool"),
    ("ev_table_filters", "String"),
    ("ev_limit", "UInt64"),
    ("ev_offset", "UInt64"),
    ("ev_result_filter", "String"),
]


class _Analytics:
    """Stands in for the analytics service of a detail (the one its view
    builds, ``V2AnalyticsQueryService``), through which the candidate probe
    is sent: each statement is handed to ``answer`` with the time the server
    is asked to stop it at, where given."""

    def __init__(self, answer: Callable[..., list]) -> None:
        self._answer = answer

    def execute_ch_query(
        self,
        query: str,
        params: dict,
        *,
        timeout_ms: int,
        settings: dict,
        **kwargs: Any,
    ) -> Any:
        cap_ms = kwargs.get("server_execution_cap_ms")
        rows = self._answer(query, params, settings, timeout_ms, cap_ms)
        return SimpleNamespace(data=rows)


def _store_client(
    monkeypatch: pytest.MonkeyPatch, driver: Any, *, read_only: bool = True
) -> Any:
    """The trace store's real client over ``driver``, as the store's client of
    every read. With ``read_only`` it keeps its server's read-only mode
    (``server_enforced_readonly``, as the client reads it): a statement it
    runs is sent without its own ``SETTINGS`` clause and with no setting, and
    the evidence read refuses it before sending anything."""
    client = ClickHouseClient(
        host="clickhouse.invalid",
        port=9000,
        user="readonly" if read_only else "default",
        password="",
        database="futureagi",
        server_enforced_readonly=read_only,
    )
    assert client.server_enforced_readonly is read_only
    monkeypatch.setattr(client, "_get_client", Mock(return_value=driver))
    monkeypatch.setattr(client, "_return_client", Mock())
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
        lambda: client,
    )
    return client


def _evidence(
    monkeypatch: pytest.MonkeyPatch,
    trace_id: str,
    earlier: dict[str, Any] | _Row | None,
    sent: list[_Sent] | None = None,
    probe_error: Exception | None = None,
    *,
    read_only: bool = False,
    served: Sequence[_Row] = (),
    counted: int | None = None,
    read_error: Exception | None = None,
    ran_under: Mapping[str, Any] | None = None,
) -> Any:
    """The trace store answers for ``trace_id``, which holds the stored rows
    of the spans the detail serves (``served``) and one earlier stored row:
    ``earlier``, a ``_Row``, or a dict of its resource attributes alone
    (``{}`` names nothing). With ``earlier`` of ``None`` it holds no row of
    the trace at all, so the candidate probe returns none and the evidence
    read fails.

    Returns the analytics service of the detail, through which the candidate
    probe is sent. It answers from every stored row of the trace: whether one
    is a candidate (``_candidate``), and how many there are, or ``counted``
    where given, with the settings it ran under, each overflow mode
    ``throw``, ``final`` off and no table filter, but those of ``ran_under``
    (``_modes``); or it raises ``probe_error`` where given. The evidence
    read is answered through ``evidence_execute`` from the earlier row (the
    gate reads the served rows itself): its size probe
    counts ``counted`` rows where given, and its evidence statement raises
    ``read_error`` where given. With ``read_only``, the store's client keeps
    its server's read-only mode instead (``_store_client``): the analytics
    service is the real one over that client, whose driver answers the probe
    as above, and the evidence read refuses the client. Each statement that
    comes either way is recorded in ``sent`` when given (``_Sent``)."""
    rows: list[_Row] = []
    if earlier is not None:
        older = earlier if isinstance(earlier, tuple) else _older(resources=earlier)
        rows = [*served, older]
    answer = evidence_execute_for({trace_id: rows[-1:]})
    # Decided here, so the stand-ins called inside the detail, which answers
    # any failure with 503, only record and return.
    count = len(rows) if counted is None else counted
    modes = _modes(ran_under)

    def record(statement: _Sent) -> None:
        if sent is not None:
            sent.append(statement)

    def probe_rows(sql: str, params: dict) -> list[dict[str, Any]]:
        if _kind(sql) != "candidate":
            return []
        include_raw_log = "mapContains(attrs_string, 'raw_log')" in sql
        candidate = int(
            any(_candidate(row, provider_ids=include_raw_log) for row in rows)
        )
        return [
            {
                "ev_project_id": project_id,
                "ev_trace_id": key,
                "ev_candidate": candidate,
                "ev_rows": count,
                "ev_read": 0,
                **modes,
            }
            for project_id, key in params["ev_pairs"]
            if rows and key == trace_id
        ]

    def execute(sql: str, params: dict, settings: Any, timeout_ms: Any) -> list:
        record(_Sent("evidence_execute", sql, params, settings, timeout_ms))
        kind = _kind(sql)
        if kind == "evidence" and read_error is not None:
            raise read_error
        found = answer(sql, params, settings, timeout_ms)
        if kind == "probe" and counted is not None:
            return [{**row, "ev_rows": counted} for row in found]
        return found

    def probe(
        sql: str, params: dict, settings: Any, timeout_ms: Any, cap_ms: Any
    ) -> list:
        if _reads_tags(sql):
            return []
        record(_Sent("analytics", sql, params, settings, timeout_ms, cap_ms))
        if probe_error is not None:
            raise probe_error
        return probe_rows(sql, params)

    def reached(query: str, params: Any, **kwargs: Any) -> Any:
        # The read-only client's driver. The read policy a statement is sent
        # under tells the way it came: the analytics service's, or the
        # evidence read's own.
        if _reads_tags(query):
            return [], [("tags", "String")]
        route = "analytics" if is_application_read() else "evidence_execute"
        record(_Sent(route, query, params, kwargs.get("settings"), None))
        if probe_error is not None:
            raise probe_error
        found = probe_rows(query, params)
        columns = [name for name, _ in _PROBE_COLUMNS]
        return [tuple(row[name] for name in columns) for row in found], _PROBE_COLUMNS

    if read_only:
        driver = Mock(execute=Mock(side_effect=reached))
        _store_client(monkeypatch, driver)
        return V2AnalyticsQueryService()
    monkeypatch.setattr(simulation_recordings, "evidence_execute", execute)
    return _Analytics(probe)


def _assert_no_run(organization: Any) -> None:
    """The organization has no simulation run and no hosted harness job, so no
    stored row of a trace can link one of its calls."""
    assert not RunTest._base_manager.filter(organization_id=organization.id).exists()
    assert not HostedHarnessJob._base_manager.filter(
        organization_id=organization.id
    ).exists()


def _run_lookup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The organization's run lookup (``organization_has_calls``) fails."""

    def fail(*_args: Any, **_kwargs: Any) -> bool:
        raise simulation_recordings.RecordingLookupUnavailable(
            "recording lookup unavailable"
        )

    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls", fail
    )


def _earlier_run() -> dict[str, Any]:
    """The resource attributes of an earlier stored row that names a run."""
    return _marked({}, {RUN_TEST_ID_KEY: uuid.uuid4()})


# What an older stored row of a span alone holds, each a candidate of the
# evidence read that withholds the trace in an organization with no run or
# hosted job: the origin mark with no run reference, in its attributes or in
# its metadata, and a call link whose id names no call of the organization.
# A resource mark is the fourth (``_earlier_run``), pinned by tests of its own.
_OLDER_CANDIDATES = [
    pytest.param(_older(attributes=_marked({})), id="origin-mark-in-attributes"),
    pytest.param(_older(metadata=_marked({})), id="origin-mark-in-metadata"),
    pytest.param(
        _older(attributes={SIMULATION_MARK_KEY: str(uuid.uuid4())}),
        id="call-link-naming-no-call",
    ),
]


# --- The one candidate test --------------------------------------------------------

# The candidate aliases of the evidence statement, in the order it names them.
_CANDIDATE_ALIASES = (
    "ev_c_keys",
    "ev_c_x",
    "ev_c_s_eval",
    "ev_c_s_meta",
    "ev_c_s_raw",
    "ev_c_m",
    "ev_c_r",
    "ev_a_cand",
    "ev_cand",
)


def test_the_evidence_statement_and_the_candidate_probe_share_one_candidate_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pin of the shared test: fails where either statement carries a candidate
    # test of its own instead of building it from the one function. Fails on
    # revert A, and on revert B where the probe's statement goes with the
    # probe; passes on reverts C and D, which keep the shared aliases.
    sentinel = (("ev_c_sentinel", "1 = 1"), ("ev_cand", "ev_c_sentinel"))
    cap = simulation_recordings.EVIDENCE_CAP
    cached = (
        simulation_recordings.evidence_aliases_sql,
        simulation_recordings.candidate_probe_statement,
    )
    for function in cached:
        function.cache_clear()
    try:
        with monkeypatch.context() as patched:
            patched.setattr(
                simulation_recordings, "evidence_candidate_aliases", lambda: sentinel
            )
            evidence = simulation_recordings.evidence_statement(cap)
            aliases = simulation_recordings.evidence_aliases_sql()
            probe = simulation_recordings.candidate_probe_statement()
    finally:
        # Neither statement built from the stand-in is kept for later tests.
        for function in cached:
            function.cache_clear()

    head = "WITH\n    1 = 1 AS ev_c_sentinel,\n    ev_c_sentinel AS ev_cand"
    assert aliases.startswith(
        "1 = 1 AS ev_c_sentinel,\n    ev_c_sentinel AS ev_cand,\n    if(ev_cand, "
    )
    assert "1 = 1 AS ev_c_sentinel" in evidence
    assert "toUInt8(ev_c_sentinel) AS ev_cand" in evidence
    assert probe.startswith(head + "\nSELECT "), probe[:200]
    assert "AS ev_c_keys" not in evidence
    assert "AS ev_c_keys" not in probe


def test_the_evidence_statement_opens_with_every_candidate_alias_in_order() -> None:
    # Pin of the shared test: fails where the evidence statement no longer
    # builds its candidate stages from the candidate aliases, verbatim and in
    # order, before its own decoding. Fails on revert D (the probe no longer
    # reads the statement's columns), on revert E (the probe no longer returns
    # its overflow modes), on revert F (the probe no longer returns ``final``
    # and its table filters), on revert A, and on revert B where the probe's
    # statement goes with the probe; passes on revert C, which keeps the count
    # column.
    candidates = simulation_recordings.evidence_candidate_aliases()
    assert tuple(name for name, _ in candidates) == _CANDIDATE_ALIASES
    candidate_text = ",\n    ".join(
        f"{expression} AS {name}" for name, expression in candidates
    )
    aliases = simulation_recordings.evidence_aliases_sql()

    assert aliases.startswith(candidate_text + ",\n    if(ev_cand, ")
    assert aliases.endswith(
        " AS ev_out,\n    tupleElement(ev_out, 1) = 1 AS ev_e,\n    "
        "tupleElement(ev_out, 2) AS ev_element"
    )
    cap = simulation_recordings.EVIDENCE_CAP
    statement = simulation_recordings.evidence_statement(cap)
    leaf_text = ",\n    ".join(
        f"{expression} AS {name}"
        for name, expression in candidates
        if name not in ("ev_a_cand", "ev_cand")
    )
    candidate_map = dict(candidates)
    a_cand_clause = f"toUInt8({candidate_map['ev_a_cand']}) AS ev_a_cand"
    cand_clause = f"toUInt8({candidate_map['ev_cand']}) AS ev_cand"
    assert leaf_text in statement
    assert a_cand_clause in statement
    assert cand_clause in statement
    # Staged inner SELECTs nest from outer decode down to the leaf scan:
    # ev_cand wraps ev_a_cand which wraps the leaf candidate expressions.
    assert statement.index(cand_clause) < statement.index(a_cand_clause)
    assert statement.index(a_cand_clause) < statement.index(leaf_text)
    # The probe opens with the same aliases, and only those, counts the rows,
    # reads every column of the evidence statement whole and returns the
    # overflow modes, ``final`` and the table filters (as text) it runs
    # under, as the server applies them; it is sent under the settings of a
    # one-trace evidence statement at half its memory cap, in its own clause.
    probe = simulation_recordings.candidate_probe_statement()
    assert probe.startswith(f"WITH\n    {candidate_text}\nSELECT ")
    read = ", ".join(simulation_recordings.EVIDENCE_COLUMNS)
    modes = ", ".join(
        f"any(getSetting('{setting}')) AS {name}" for name, setting in _OVERFLOW_MODES
    )
    row_settings = (
        "any(getSetting('final')) AS ev_final, "
        "any(toString(getSetting('additional_table_filters'))) AS ev_table_filters, "
        "any(getSetting('limit')) AS ev_limit, "
        "any(getSetting('offset')) AS ev_offset, "
        "any(toString(getSetting('additional_result_filter'))) AS ev_result_filter"
    )
    assert row_settings == ", ".join(
        f"any({expression}) AS {name}" for name, expression in _ROW_SETTINGS
    )
    select = (
        ", max(ev_cand) AS ev_candidate, count() AS ev_rows, "
        f"max(ignore({read})) AS ev_read, {modes}, {row_settings}\n"
    )
    assert select in probe
    read_caps = simulation_recordings.evidence_statement_settings(1)
    half = read_caps["max_memory_usage"] // 2
    caps = {**read_caps, "max_memory_usage": half}
    clause = ", ".join(
        f"{name} = '{value}'" if isinstance(value, str) else f"{name} = {value}"
        for name, value in caps.items()
    )
    assert f"max_bytes_to_read = {read_caps['max_bytes_to_read']}," in clause
    assert f"max_memory_usage = {half}," in clause
    assert simulation_recordings.capped_candidate_probe_statement() == (
        f"{probe}\nSETTINGS {clause}"
    )


# Every stored column of the trace store, as its rows are written.
_STORED_COLUMNS = (*CH_INSERT_COLUMNS, "_version")


def _stored_columns_named(sql: str) -> set[str]:
    """The stored columns of the trace store that ``sql`` names, outside its
    string literals."""
    code = re.sub(r"'(?:[^'\\]|\\.)*'", "''", sql)
    return {
        column
        for column in _STORED_COLUMNS
        if re.search(rf"(?<!\w){re.escape(column)}(?!\w)", code)
    }


def test_the_candidate_probe_reads_every_column_of_the_evidence_statement() -> None:
    # Pin of the probe's read: fails on revert D, and where the evidence
    # statement names a stored column the probe does not read whole. Fails on
    # revert A, and on revert B where the probe's statement goes with the
    # probe; passes on revert C.
    named = _stored_columns_named("attrs_string['metadata'], ev_trace_id")
    # The scan skips string literals and longer names.
    assert named == {"attrs_string"}
    columns = simulation_recordings.EVIDENCE_COLUMNS
    statement = simulation_recordings.evidence_statement(
        simulation_recordings.EVIDENCE_CAP
    )

    # The list is exactly the stored columns the evidence statement names,
    # and the probe reads each of them whole, so it reads at least the bytes
    # that statement reads.
    assert _stored_columns_named(statement) == set(columns)
    read = ", ".join(columns)
    probe = simulation_recordings.candidate_probe_statement()
    assert f", max(ignore({read})) AS ev_read" in probe


def test_the_candidate_probe_is_sent_at_half_the_memory_cap_of_the_read() -> None:
    # Pin of the probe's memory cap: fails where the probe is sent at the
    # read's whole memory cap. An overrun of the probe's caps starts the read,
    # so the lower cap only sends more traces to the read. Fails on revert A,
    # and on revert B where the probe's statement goes with the probe; passes
    # on reverts C and D.
    read_caps = simulation_recordings.evidence_statement_settings(1)
    full = read_caps["max_memory_usage"]
    half = full // 2
    assert 0 < half < full
    capped = simulation_recordings.capped_candidate_probe_statement()
    clause = capped.rsplit("\nSETTINGS ", 1)[1]

    assert f"max_memory_usage = {half}," in clause
    assert f"max_memory_usage = {full}," not in clause
    # The read cap is the read's own.
    assert f"max_bytes_to_read = {read_caps['max_bytes_to_read']}," in clause


# --- The one gate of the evidence read -------------------------------------------


def test_the_detail_read_asks_nothing_where_the_trace_has_no_unserved_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Guard: passes on reverts A and B. No organization lookup and no
    # statement: a trace with every row served reads no evidence, whatever
    # the organization is.
    _run_lookup_fails(monkeypatch)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    def started() -> ReadDeadline:
        raise AssertionError("the wall of a read that sends nothing was started")

    evidence = simulation_recordings.read_detail_trace_evidence(
        None,
        [({}, {}, None)],
        str(uuid.uuid4()),
        trace_id,
        unserved_rows=False,
        deadline=started,
        analytics=analytics,
    )

    assert evidence == simulation_recordings.DetailTraceEvidence()
    assert sent == []


def test_the_detail_read_sends_only_the_probe_where_no_stored_row_is_a_candidate(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin: fails on revert A (an evidence statement is sent) and on revert B
    # (no statement is sent).
    _assert_no_run(organization)
    sent: list[_Sent] = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    # One older stored row, which names nothing either.
    analytics = _evidence(monkeypatch, trace_id, {}, sent)
    started: list[ReadDeadline] = []

    def start() -> ReadDeadline:
        started.append(ReadDeadline.start(5_000))
        return started[-1]

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=start,
        analytics=analytics,
    )

    assert evidence == simulation_recordings.DetailTraceEvidence()
    # One candidate probe, under one wall, and no evidence read.
    assert _kinds(sent) == ["candidate"]
    (probe,) = sent
    assert probe.sql == simulation_recordings.capped_candidate_probe_statement(
        provider_ids=False
    )
    assert probe.params["ev_pairs"] == ((project_id, trace_id), ("", ""))
    # Sent as the detail sends its other statements, and the server is asked
    # to stop it at what is left of the wall.
    read_settings = trace_detail_reads._READ_SETTINGS
    assert probe.settings == {**read_settings, "max_result_rows": 2}
    assert 0 < probe.timeout_ms <= 5_000
    assert probe.cap_ms == probe.timeout_ms
    assert len(started) == 1


@pytest.mark.parametrize(
    "earlier",
    [
        *_OLDER_CANDIDATES,
        pytest.param(_older(resources=_earlier_run()), id="resource-mark"),
    ],
)
def test_the_detail_read_runs_where_an_older_version_is_a_candidate(
    organization: Any, monkeypatch: pytest.MonkeyPatch, earlier: _Row
) -> None:
    # Pin: fails on revert A (no probe is sent first) and on revert B (the
    # read is skipped).
    _assert_no_run(organization)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, earlier, sent)
    started: list[ReadDeadline] = []

    def start() -> ReadDeadline:
        started.append(ReadDeadline.start(5_000))
        return started[-1]

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        str(uuid.uuid4()),
        trace_id,
        unserved_rows=True,
        deadline=start,
        analytics=analytics,
    )

    _assert_probe_then_read(sent)
    # The wall started once, for the probe, and is the read's too.
    assert len(started) == 1
    assert len(evidence.elements) == 1


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(RuntimeError("down"), id="failure"),
        pytest.param(
            ServerException(
                "Memory limit (for user) exceeded",
                code=ErrorCodes.MEMORY_LIMIT_EXCEEDED,
            ),
            id="budget-not-its-own-cap",
        ),
    ],
)
def test_a_failed_candidate_probe_leaves_the_detail_unavailable(
    organization: Any, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    # Pin: fails on revert A (the read runs and answers) and on revert B (the
    # read is skipped). Only an overrun of the probe's own caps is an answer.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, {}, sent, probe_error=error)

    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        simulation_recordings.read_detail_trace_evidence(
            organization,
            [({}, {}, None)],
            str(uuid.uuid4()),
            trace_id,
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
            analytics=analytics,
        )

    assert raised.value.code == "recording_evidence_unavailable"
    assert raised.value.__cause__ is error
    assert _routes(sent) == [("candidate", "analytics")]


def test_a_candidate_probe_that_finds_no_row_leaves_the_detail_unavailable(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin: fails on revert A (the size probe, not the candidate probe, is
    # sent) and on revert B (the read is skipped). The trace has stored rows,
    # so a probe that returns none of them reached no answer.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, None, sent)

    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        simulation_recordings.read_detail_trace_evidence(
            organization,
            [({}, {}, None)],
            str(uuid.uuid4()),
            trace_id,
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
            analytics=analytics,
        )

    assert raised.value.code == "recording_evidence_unavailable"
    assert raised.value.__cause__ is None
    assert _routes(sent) == [("candidate", "analytics")]


def test_a_candidate_probe_row_without_its_count_leaves_the_detail_unavailable(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin of the row count: fails on revert C (the row is read as no
    # candidate and the read is skipped), on revert A (the read runs and
    # answers) and on revert B (the read is skipped). A row that does not
    # count the trace's rows cannot tell whether the read takes them all.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    # The evidence read's statements, should any be sent, are recorded too.
    _evidence(monkeypatch, trace_id, {}, sent)

    def answer(
        sql: str, params: dict, settings: Any, timeout_ms: Any, cap_ms: Any
    ) -> list:
        sent.append(_Sent("analytics", sql, params, settings, timeout_ms, cap_ms))
        # The trace's row, with no ``ev_rows`` and no ``ev_read``, under the
        # server's defaults: each overflow mode ``throw``, ``final`` off and
        # no table filter.
        row = {
            "ev_project_id": project_id,
            "ev_trace_id": trace_id,
            "ev_candidate": 0,
            **_modes(),
        }
        return [row]

    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        simulation_recordings.read_detail_trace_evidence(
            organization,
            [({}, {}, None)],
            project_id,
            trace_id,
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
            analytics=_Analytics(answer),
        )

    assert raised.value.code == "recording_evidence_unavailable"
    assert _routes(sent) == [("candidate", "analytics")]


@pytest.mark.parametrize("missing", _OVERFLOW_COLUMNS)
def test_a_candidate_probe_row_without_an_overflow_mode_leaves_the_detail_unavailable(
    organization: Any, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    # Pin of the overflow modes: fails on revert E (the row is read as no
    # candidate and the read is skipped), on revert A (the read runs and
    # answers) and on revert B (the read is skipped). Passes on reverts C and
    # D. A row that does not say what the probe ran under cannot tell whether
    # it read every row.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    # The evidence read's statements, should any be sent, are recorded too.
    _evidence(monkeypatch, trace_id, {}, sent)
    modes = _modes()
    del modes[missing]

    def answer(
        sql: str, params: dict, settings: Any, timeout_ms: Any, cap_ms: Any
    ) -> list:
        sent.append(_Sent("analytics", sql, params, settings, timeout_ms, cap_ms))
        # The trace's row: no candidate, within the read's bounds, ``final``
        # off, no table filter, and every overflow mode ``throw`` but the one
        # it lacks.
        row = {
            "ev_project_id": project_id,
            "ev_trace_id": trace_id,
            "ev_candidate": 0,
            "ev_rows": 1,
            "ev_read": 0,
            **modes,
        }
        return [row]

    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        simulation_recordings.read_detail_trace_evidence(
            organization,
            [({}, {}, None)],
            project_id,
            trace_id,
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
            analytics=_Analytics(answer),
        )

    assert raised.value.code == "recording_evidence_unavailable"
    assert _routes(sent) == [("candidate", "analytics")]


@pytest.mark.parametrize("missing", _ROW_SETTING_COLUMNS)
def test_a_candidate_probe_row_without_a_row_setting_leaves_the_detail_unavailable(
    organization: Any, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    # Pin of ``final`` and the table filters: fails on revert F (the row is
    # read as no candidate and the read is skipped), on revert A (the read
    # runs and answers) and on revert B (the read is skipped). Passes on
    # reverts C, D and E. A row that does not say whether a stored row was
    # hidden from the probe cannot tell whether it saw every row.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    # The evidence read's statements, should any be sent, are recorded too.
    _evidence(monkeypatch, trace_id, {}, sent)
    settings_ran_under = _modes()
    del settings_ran_under[missing]

    def answer(
        sql: str, params: dict, settings: Any, timeout_ms: Any, cap_ms: Any
    ) -> list:
        sent.append(_Sent("analytics", sql, params, settings, timeout_ms, cap_ms))
        # The trace's row: no candidate, within the read's bounds, every
        # overflow mode ``throw``, and ``final`` off or no table filter, but
        # without the other.
        row = {
            "ev_project_id": project_id,
            "ev_trace_id": trace_id,
            "ev_candidate": 0,
            "ev_rows": 1,
            "ev_read": 0,
            **settings_ran_under,
        }
        return [row]

    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        simulation_recordings.read_detail_trace_evidence(
            organization,
            [({}, {}, None)],
            project_id,
            trace_id,
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
            analytics=_Analytics(answer),
        )

    assert raised.value.code == "recording_evidence_unavailable"
    # The row's missing value is what left the detail unavailable.
    assert isinstance(raised.value.__cause__, KeyError)
    assert _routes(sent) == [("candidate", "analytics")]


@pytest.mark.parametrize("value", _STOPPING_MODES)
@pytest.mark.parametrize("mode", _OVERFLOW_COLUMNS)
def test_the_detail_read_runs_where_the_candidate_probe_may_stop_reading_early(
    organization: Any, monkeypatch: pytest.MonkeyPatch, mode: str, value: str
) -> None:
    # Pin of the overflow modes: fails where a probe that ran under ``break``
    # is read as one that read every row, and, with the empty and the
    # upper-case values, where only ``break`` is read as stopping early; on
    # revert E (the read is skipped), on revert A (no probe is sent first)
    # and on revert B (the read is skipped). Passes on reverts C, D and F.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    # No stored row is a candidate and the trace is within the read's bounds,
    # but the probe ran under a mode other than ``throw`` for one of its
    # limits, so it may have stopped before it read every row.
    analytics = _evidence(monkeypatch, trace_id, {}, sent, ran_under={mode: value})

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        str(uuid.uuid4()),
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    # The read runs, and finds nothing named.
    assert _kinds(sent) == ["candidate", "probe", "evidence"]
    assert evidence == simulation_recordings.DetailTraceEvidence()


# ``final`` as the probe may return it where it is not off: on as the driver
# returns it (an integer or a bool) or as text, and values that are not a
# clear zero, each read as on.
_FINAL_NOT_OFF = [
    pytest.param(1, id="one"),
    pytest.param(True, id="true"),
    pytest.param("1", id="one-text"),
    pytest.param("true", id="true-text"),
    pytest.param(0.0, id="zero-float"),
    pytest.param(None, id="none"),
    pytest.param("False", id="capitalised-false-text"),
]

# The table filters as the probe may return them where some filter is set:
# a map as ``toString`` writes it, and values that are not the text of none,
# each read as a filter.
_TABLE_FILTERS_SET = [
    pytest.param("{'futureagi.spans':'project_id = 0'}", id="spans-filter"),
    pytest.param("{'other_table':'1'}", id="another-table-filter"),
    pytest.param({}, id="empty-map-not-text"),
    pytest.param(None, id="none"),
]


@pytest.mark.parametrize("value", _FINAL_NOT_OFF)
def test_the_detail_read_runs_where_the_candidate_probe_ran_with_final_on(
    organization: Any, monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    # Pin of ``final``: fails where a probe that ran with ``final`` on, or
    # with a value that is not a clear zero, is read as one that saw every
    # stored row; on revert F (the read is skipped), on revert A (no probe is
    # sent first) and on revert B (the read is skipped). Passes on reverts C,
    # D and E.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    # No stored row is a candidate, the trace is within the read's bounds and
    # every overflow mode is ``throw``, but the probe saw only the latest
    # version of each row, so an older one may have been hidden from it.
    analytics = _evidence(
        monkeypatch, trace_id, {}, sent, ran_under={"ev_final": value}
    )

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        str(uuid.uuid4()),
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    # The read runs, and finds nothing named.
    assert _kinds(sent) == ["candidate", "probe", "evidence"]
    assert evidence == simulation_recordings.DetailTraceEvidence()


@pytest.mark.parametrize("value", _TABLE_FILTERS_SET)
def test_the_detail_read_runs_where_the_candidate_probe_ran_with_a_table_filter(
    organization: Any, monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    # Pin of the table filters: fails where a probe that ran with a table
    # filter, or with a value that is not the text of none, is read as one
    # that saw every stored row; on revert F (the read is skipped), on revert
    # A (no probe is sent first) and on revert B (the read is skipped).
    # Passes on reverts C, D and E.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    # No stored row is a candidate, the trace is within the read's bounds,
    # every overflow mode is ``throw`` and ``final`` is off, but the probe
    # saw only the rows a filter kept.
    analytics = _evidence(
        monkeypatch, trace_id, {}, sent, ran_under={"ev_table_filters": value}
    )

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        str(uuid.uuid4()),
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    # The read runs, and finds nothing named.
    assert _kinds(sent) == ["candidate", "probe", "evidence"]
    assert evidence == simulation_recordings.DetailTraceEvidence()


@pytest.mark.parametrize(
    "ran_under",
    [
        pytest.param({"ev_final": 0}, id="final-zero"),
        pytest.param({"ev_final": False}, id="final-false"),
        pytest.param({"ev_final": "0"}, id="final-zero-text"),
        pytest.param({"ev_final": "false"}, id="final-false-text"),
        pytest.param({"ev_table_filters": "{}"}, id="filters-empty-map"),
        pytest.param({"ev_table_filters": ""}, id="filters-empty-text"),
        pytest.param({"ev_limit": "0"}, id="limit-zero-text"),
        pytest.param({"ev_offset": "0"}, id="offset-zero-text"),
        pytest.param({"ev_result_filter": ""}, id="result-filter-empty"),
    ],
)
def test_the_detail_read_is_skipped_where_the_probe_ran_with_final_off_and_no_filter(
    organization: Any, monkeypatch: pytest.MonkeyPatch, ran_under: dict[str, Any]
) -> None:
    # Twin of the pins of ``final`` and the table filters: fails where a
    # clear zero of ``final`` (as the driver may return it: an integer, a
    # bool or text) or the text of no table filter is read as hiding a row
    # (the read runs), on revert A (an evidence statement is sent) and on
    # revert B (no statement is sent). Passes on reverts C, D, E and F.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    # No stored row is a candidate, the trace is within the read's bounds,
    # every overflow mode is ``throw``, and ``final`` is off with no table
    # filter, each in one of the forms the probe may return.
    analytics = _evidence(monkeypatch, trace_id, {}, sent, ran_under=ran_under)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        str(uuid.uuid4()),
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    # One probe, which finds no candidate: no evidence read.
    assert _kinds(sent) == ["candidate"]
    assert evidence == simulation_recordings.DetailTraceEvidence()


@pytest.mark.parametrize(
    ("over", "page_rows", "kinds", "strict"),
    [
        pytest.param(1, None, ["candidate", "probe"], True, id="over-the-bound"),
        pytest.param(
            0,
            simulation_recordings.EVIDENCE_MAX_ROWS - 1,
            ["candidate", "probe"],
            True,
            id="over-the-page-budget",
        ),
        pytest.param(0, None, ["candidate"], False, id="at-the-bound"),
    ],
)
def test_the_detail_read_runs_where_the_trace_has_more_rows_than_it_takes(
    organization: Any,
    monkeypatch: pytest.MonkeyPatch,
    over: int,
    page_rows: int | None,
    kinds: list[str],
    strict: bool,
) -> None:
    # Pin of the row count. Over the bound or the page budget, it fails on
    # revert C (the read is skipped), on revert A (no probe is sent first)
    # and on revert B (the read is skipped). At the bound, the twin passes on
    # revert C, and fails on revert A (the size probe is sent) and on revert
    # B (no probe is sent).
    _assert_no_run(organization)
    if page_rows is not None:
        # A page budget below the bound, as a test may set it.
        monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", page_rows)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    # No stored row is a candidate; the store counts the trace's rows at, or
    # one over, the most the read takes.
    analytics = _evidence(
        monkeypatch,
        trace_id,
        {},
        sent,
        counted=simulation_recordings.EVIDENCE_MAX_ROWS + over,
    )

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        str(uuid.uuid4()),
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    # Set aside, the read counts the trace's rows, sends no evidence
    # statement, and serves it in strict mode; at the bound, it is skipped.
    assert _kinds(sent) == kinds
    assert evidence == simulation_recordings.DetailTraceEvidence(strict=strict)


@pytest.mark.parametrize(
    "overrun",
    [
        pytest.param(_cap_overrun(), id="read-cap"),
        pytest.param(_memory_overrun(), id="memory-cap"),
    ],
)
def test_the_detail_read_runs_where_the_candidate_probe_overruns_its_caps(
    organization: Any, monkeypatch: pytest.MonkeyPatch, overrun: Exception
) -> None:
    # Pin of the probe's caps, its read cap and its memory cap: fails where
    # an overrun of either is answered as no candidate (the read is skipped)
    # or as no answer (the detail is unavailable), on revert A (no probe is
    # sent first) and on revert B (the read is skipped). Passes on revert C.
    _assert_no_run(organization)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    # No stored row is a candidate, but the probe overruns one of its own
    # caps, and the read's statement overruns its read cap.
    analytics = _evidence(
        monkeypatch,
        trace_id,
        {},
        sent,
        probe_error=overrun,
        read_error=_cap_overrun(),
    )

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        str(uuid.uuid4()),
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    # The read runs, and serves the trace in strict mode.
    assert _kinds(sent) == ["candidate", "probe", "evidence"]
    assert evidence == simulation_recordings.DetailTraceEvidence(strict=True)


def test_a_candidate_probe_out_of_wall_leaves_the_detail_unavailable(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: passes on revert A (the read runs out of wall too); fails on
    # revert B (the read is skipped).
    _assert_no_run(organization)
    sent: list[_Sent] = []
    trace_id = str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, {}, sent)

    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        simulation_recordings.read_detail_trace_evidence(
            organization,
            [({}, {}, None)],
            str(uuid.uuid4()),
            trace_id,
            unserved_rows=True,
            # Spent before the probe is sent.
            deadline=ReadDeadline.start(1),
            analytics=analytics,
        )

    assert raised.value.code == "recording_evidence_unavailable"
    assert sent == []


@pytest.mark.parametrize("candidate", [False, True], ids=["no-candidate", "candidate"])
def test_the_candidate_probe_runs_on_a_client_that_keeps_the_servers_read_only_mode(
    organization: Any, monkeypatch: pytest.MonkeyPatch, candidate: bool
) -> None:
    # Pin: fails on revert A (the read refuses the client, and the probe is
    # never sent) and on revert B (nothing reaches the client). The probe is
    # sent through the detail's real analytics service, over the store's real
    # client in its server's read-only mode.
    _assert_no_run(organization)
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    driver = Mock()
    # The server's defaults, each overflow mode ``throw``, ``final`` off and
    # no table filter: the probe saw and read every row.
    driver.execute.return_value = (
        [(project_id, trace_id, int(candidate), 1, 0, *_modes().values())],
        _PROBE_COLUMNS,
    )
    client = _store_client(monkeypatch, driver)

    def read() -> simulation_recordings.DetailTraceEvidence:
        return simulation_recordings.read_detail_trace_evidence(
            organization,
            [({}, {}, None)],
            project_id,
            trace_id,
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
            analytics=AnalyticsQueryService(ch_client=client),
        )

    if candidate:
        # The evidence read refuses the client, as it does on this store
        # wherever it runs: the detail is unavailable.
        with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
            read()
        assert raised.value.code == "recording_evidence_unavailable"
    else:
        assert read() == simulation_recordings.DetailTraceEvidence()
    # The probe reached the server without its own clause and with no
    # setting, so with none of its caps or time limit; the evidence read sent
    # nothing.
    ((args, kwargs),) = driver.execute.call_args_list
    assert args[0] == simulation_recordings.candidate_probe_statement(
        provider_ids=False
    )
    assert kwargs["settings"] is None


def test_the_candidate_probe_carries_the_read_caps_and_the_wall_to_the_server(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin of the probe's caps and time limit: fails where the probe is sent
    # without the read cap of the read's statement and half its memory cap in
    # its own clause, which the application read policy keeps, or without a
    # server time limit. Fails on revert A (the read's statements reach the
    # client, not the probe) and on revert B (nothing reaches the client).
    # The probe is sent through the detail's real analytics service, over
    # the store's real client.
    _assert_no_run(organization)
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    driver = Mock()
    driver.execute.return_value = (
        [(project_id, trace_id, 0, 1, 0, *_modes().values())],
        _PROBE_COLUMNS,
    )
    client = _store_client(monkeypatch, driver, read_only=False)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=AnalyticsQueryService(ch_client=client),
    )

    assert evidence == simulation_recordings.DetailTraceEvidence()
    ((args, kwargs),) = driver.execute.call_args_list
    assert args[0] == simulation_recordings.capped_candidate_probe_statement(
        provider_ids=False
    )
    caps = simulation_recordings.evidence_statement_settings(1)
    clause = args[0].rsplit("\nSETTINGS ", 1)[1]
    assert f"max_bytes_to_read = {caps['max_bytes_to_read']}," in clause
    assert f"max_memory_usage = {caps['max_memory_usage'] // 2}," in clause
    # The server is asked to stop the probe at what is left of the wall.
    assert 0 < kwargs["settings"]["max_execution_time"] <= 5.0


def test_the_detail_read_runs_where_a_served_row_names_a_simulation_mark(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: passes on reverts A and B.
    _assert_no_run(organization)
    # The mark alone starts the read: the organization is not asked.
    _run_lookup_fails(monkeypatch)
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [(_marked({}), {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    # No probe is sent where the served rows start the read.
    _assert_read_without_probe(sent)
    assert len(evidence.elements) == 1


def test_the_detail_read_runs_for_an_unknown_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Guard: passes on reverts A and B.
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        None,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    _assert_read_without_probe(sent)
    assert len(evidence.elements) == 1


def test_the_detail_read_runs_where_the_organization_has_a_run(
    organization: Any, workspace: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: passes on reverts A and B.
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    _assert_read_without_probe(sent)
    assert len(evidence.elements) == 1


def test_the_detail_read_starts_a_deadline_function_once_where_it_runs(
    organization: Any, workspace: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: passes on reverts A and B.
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, _earlier_run(), sent)
    started: list[ReadDeadline] = []

    def start() -> ReadDeadline:
        started.append(ReadDeadline.start(5_000))
        return started[-1]

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=start,
        analytics=analytics,
    )

    # The function is called, once, and its wall is the read's.
    assert len(started) == 1
    assert sent
    assert len(evidence.elements) == 1


def test_the_detail_read_runs_where_the_organization_has_only_a_hosted_job(
    organization: Any, workspace: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: passes on reverts A and B.
    _job_without_run_test(organization, workspace)
    assert not RunTest._base_manager.filter(organization_id=organization.id).exists()
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    _assert_read_without_probe(sent)
    assert len(evidence.elements) == 1


def test_a_detail_read_that_fails_leaves_the_detail_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Guard: passes on reverts A and B.
    trace_id = str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, None)

    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        simulation_recordings.read_detail_trace_evidence(
            None,
            [({}, {}, None)],
            str(uuid.uuid4()),
            trace_id,
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
            analytics=analytics,
        )

    assert raised.value.code == "recording_evidence_unavailable"


def test_a_failed_run_lookup_leaves_the_detail_unavailable(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin: fails on revert A (no lookup is asked); passes on revert B.
    _run_lookup_fails(monkeypatch)
    sent: list = []
    trace_id = str(uuid.uuid4())
    analytics = _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    with pytest.raises(simulation_recordings.RecordingLookupUnavailable):
        simulation_recordings.read_detail_trace_evidence(
            organization,
            [({}, {}, None)],
            str(uuid.uuid4()),
            trace_id,
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
            analytics=analytics,
        )

    assert sent == []


# --- The trace detail ------------------------------------------------------------


@pytest.fixture
def trace_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """GET the trace detail of a trace whose latest version of its one span
    names nothing (or ``attributes``), as the detail read serves it.
    ``unserved``, ``earlier``, ``sent``, ``others``, ``root_resources``,
    ``other_resources`` and ``trace_metadata`` as for ``span_detail``;
    ``others`` are more parentless spans of the trace. ``earlier``, ``sent``,
    ``probe_error``, ``read_only``, ``counted``, ``read_error`` and
    ``ran_under`` as for ``_evidence``, whose trace store also holds the rows
    the detail read serves (``_stored``): the view's analytics service is the
    one ``_evidence`` returns."""

    def get(
        *,
        unserved: bool,
        earlier: dict[str, Any] | _Row | None = None,
        sent: list[_Sent] | None = None,
        attributes: dict[str, Any] | None = None,
        others: tuple[dict[str, Any], ...] = (),
        root_resources: dict[str, Any] | None = None,
        other_resources: dict[str, Any] | None = None,
        trace_metadata: dict[str, Any] | None = None,
        probe_error: Exception | None = None,
        read_only: bool = False,
        counted: int | None = None,
        read_error: Exception | None = None,
        ran_under: Mapping[str, Any] | None = None,
    ) -> Any:
        trace_id = str(uuid.uuid4())
        root = span_row(
            observe_project, attributes or _content(), span_id="root", trace_id=trace_id
        )
        rows = [root]
        resources: dict[str, str] = {}
        if root_resources is not None:
            resources[root["id"]] = json.dumps(root_resources)
        for index, other_attributes in enumerate(others):
            other = span_row(
                observe_project,
                other_attributes,
                span_id=f"other-{index}",
                trace_id=trace_id,
            )
            rows.append(other)
            if other_resources is not None:
                resources[other["id"]] = json.dumps(other_resources)
        if trace_metadata is not None:
            Trace.objects.create(
                id=trace_id,
                project=observe_project,
                name="call",
                metadata=trace_metadata,
            )
        detail = trace_detail_reads.TraceDetailRead(
            project_id=str(observe_project.id),
            spans=tuple(rows),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
            resource_json_by_span=resources,
            has_unserved_span_rows=unserved,
        )
        monkeypatch.setattr(
            trace_detail_reads, "read_trace_detail", lambda **_kwargs: detail
        )
        analytics = _evidence(
            monkeypatch,
            trace_id,
            earlier,
            sent,
            probe_error,
            read_only=read_only,
            served=_stored(rows, resources),
            counted=counted,
            read_error=read_error,
            ran_under=ran_under,
        )
        monkeypatch.setattr(
            "tracer.views.trace.V2AnalyticsQueryService", lambda: analytics
        )
        return auth_client.get(f"/tracer/trace/{trace_id}/")

    return get


def test_trace_detail_withholds_recordings_an_earlier_version_names(
    trace_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)

    control = trace_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.content
    assert _url_count(_text(control.data["result"])) > 0
    sent: list = []

    response = trace_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The read ran (the organization has a run), and withheld the recordings.
    assert sent
    _assert_strict("trace_detail", _text(response.data["result"]))


def test_trace_detail_serves_recordings_an_earlier_version_keeps(
    trace_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    baseline = _url_count(_text(trace_detail(unserved=False).data["result"]))
    assert baseline > 0
    sent: list = []

    response = trace_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: kept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent
    assert _url_count(_text(response.data["result"])) >= baseline


def test_trace_detail_reads_evidence_where_an_older_version_holds_a_resource_mark(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (no probe is sent first) and on revert B (the
    # read is skipped and the URLs are served).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # The served version names nothing, and is no candidate of the read; an
    # older stored version holds a simulation mark in its resource attributes
    # only.
    response = trace_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        attributes=_plain_attributes(),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The probe finds a candidate, the read runs, and the trace is withheld.
    _assert_probe_then_read(sent)
    assert "://" not in _text(response.data["result"])


@pytest.mark.parametrize("earlier", _OLDER_CANDIDATES)
def test_trace_detail_withholds_where_an_older_version_is_a_candidate(
    trace_detail: Callable[..., Any], organization: Any, earlier: _Row
) -> None:
    # Pin: fails on revert A (no probe is sent first) and on revert B (the
    # read is skipped and the URLs are served).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = trace_detail(
        unserved=True, earlier=earlier, sent=sent, attributes=_plain_attributes()
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The probe finds the older row, the read runs, and the trace is served
    # with no URL at all.
    _assert_probe_then_read(sent)
    assert "://" not in _text(response.data["result"])


def test_trace_detail_reads_no_version_evidence_where_no_stored_row_is_a_candidate(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (an evidence statement is sent) and on revert B
    # (no probe is sent).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # Neither the served row nor the older one is a candidate of the read.
    response = trace_detail(
        unserved=True, earlier={}, sent=sent, attributes=_plain_attributes()
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # One probe, which finds no candidate: no evidence read, and the URLs are
    # served.
    assert _kinds(sent) == ["candidate"]
    assert _url_count(_text(response.data["result"])) > 0


@pytest.mark.parametrize(
    ("over", "kinds"),
    [
        pytest.param(1, ["candidate", "probe"], id="over-the-bound"),
        pytest.param(0, ["candidate"], id="at-the-bound"),
    ],
)
def test_trace_detail_serves_a_trace_over_the_read_bound_in_strict_mode(
    trace_detail: Callable[..., Any], organization: Any, over: int, kinds: list[str]
) -> None:
    # Pin of the row count. Over the bound, it fails on revert C (the read is
    # skipped and the URLs are served), on revert A (no probe is sent first)
    # and on revert B (the read is skipped). At the bound, the twin passes on
    # revert C, and fails on revert A (the size probe is sent) and on revert
    # B (no probe is sent).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # No stored row is a candidate of the read; the store counts the trace's
    # rows at, or one over, the most the read takes.
    response = trace_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_attributes(),
        counted=simulation_recordings.EVIDENCE_MAX_ROWS + over,
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _kinds(sent) == kinds
    text = _text(response.data["result"])
    if over:
        # The read sets the trace aside unread: it is served with no URL.
        assert "://" not in text
    else:
        assert _url_count(text) > 0


def test_trace_detail_is_served_in_strict_mode_where_the_probe_overruns_its_caps(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin of the probe's caps: fails where an overrun of them is answered as
    # no candidate (the read is skipped and the URLs are served) or as no
    # answer (503), on revert A (no probe is sent first) and on revert B
    # (the read is skipped). Passes on revert C.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # No stored row is a candidate, but the probe overruns the caps of the
    # read's statement, and so does that statement.
    response = trace_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_attributes(),
        probe_error=_cap_overrun(),
        read_error=_cap_overrun(),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The read runs, and the trace is served in strict mode: no URL at all.
    assert _kinds(sent) == ["candidate", "probe", "evidence"]
    assert "://" not in _text(response.data["result"])


def test_trace_detail_is_unavailable_when_the_candidate_probe_fails(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (the read runs and answers) and on revert B (the
    # read is skipped).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = trace_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        probe_error=RuntimeError("down"),
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]


def test_trace_detail_is_unavailable_when_the_candidate_probe_finds_no_row(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (the size probe, not the candidate probe, is
    # sent) and on revert B (the read is skipped).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = trace_detail(unserved=True, earlier=None, sent=sent)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]


def test_trace_detail_is_served_on_a_read_only_store_without_a_candidate(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (the read refuses the store: 503) and on revert B
    # (no probe is sent). The probe reaches the read-only client through the
    # view's real analytics service.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = trace_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_attributes(),
        read_only=True,
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _routes(sent) == [("candidate", "analytics")]
    assert _url_count(_text(response.data["result"])) > 0


def test_trace_detail_is_unavailable_on_a_read_only_store_for_a_candidate(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (no probe is sent) and on revert B (the read is
    # skipped and the trace served). The read refuses the store, as it does
    # wherever it runs there.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = trace_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        attributes=_plain_attributes(),
        read_only=True,
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]


@pytest.mark.parametrize("value", _STOPPING_MODES)
@pytest.mark.parametrize("mode", _OVERFLOW_COLUMNS)
def test_trace_detail_is_unavailable_on_a_read_only_store_whose_probe_may_stop_early(
    trace_detail: Callable[..., Any], organization: Any, mode: str, value: str
) -> None:
    # Pin of the overflow modes: fails on revert E (no stored row is a
    # candidate, so the read is skipped and the trace served: 200), on revert
    # A (no probe is sent) and on revert B (the read is skipped and the trace
    # served), and, with the empty and the upper-case values, where only
    # ``break`` is read as stopping early. Passes on reverts C, D and F. The
    # client sends the probe with no setting, so it runs under the server's
    # profile; where that profile stops a read early instead of raising, the
    # read runs, and refuses the store, as it does wherever it runs there.
    # Its twin under ``throw`` is
    # ``test_trace_detail_is_served_on_a_read_only_store_without_a_candidate``.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # Neither the served row nor the older one is a candidate of the read, and
    # the trace is within its bounds, but the probe ran under a mode other
    # than ``throw``.
    response = trace_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_attributes(),
        read_only=True,
        ran_under={mode: value},
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]
    # The probe reached the server with no setting of its own.
    assert sent[0].settings is None


@pytest.mark.parametrize(
    "ran_under",
    [
        pytest.param({"ev_final": 1}, id="final-on"),
        pytest.param({"ev_final": True}, id="final-true"),
        pytest.param(
            {"ev_table_filters": "{'futureagi.spans':'project_id = 0'}"},
            id="table-filter",
        ),
        pytest.param({"ev_limit": 1}, id="limit-nonzero"),
        pytest.param({"ev_offset": 1}, id="offset-nonzero"),
        pytest.param({"ev_result_filter": "1 = 0"}, id="result-filter-nonempty"),
    ],
)
def test_trace_detail_is_unavailable_on_a_read_only_store_whose_probe_hides_rows(
    trace_detail: Callable[..., Any], organization: Any, ran_under: dict[str, Any]
) -> None:
    # Pin of ``final`` and the table filters: fails on revert F (no stored row
    # is a candidate, so the read is skipped and the trace served: 200), on
    # revert A (no probe is sent) and on revert B (the read is skipped and the
    # trace served). Passes on reverts C, D and E. The client sends the probe
    # with no setting, so it runs under the server's profile; where that
    # profile turns ``final`` on or sets a table filter, a stored row may be
    # hidden from the probe, so the read runs, and refuses the store, as it
    # does wherever it runs there. Its twin with ``final`` off and no table
    # filter is
    # ``test_trace_detail_is_served_on_a_read_only_store_without_a_candidate``.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # Neither the served row nor the older one is a candidate of the read, the
    # trace is within its bounds and every overflow mode is ``throw``, but the
    # probe ran with ``final`` on or with a table filter.
    response = trace_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_attributes(),
        read_only=True,
        ran_under=ran_under,
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]
    # The probe reached the server with no setting of its own.
    assert sent[0].settings is None


def test_trace_detail_reads_version_evidence_where_a_served_row_names_a_mark(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    # Guard: passes on reverts A and B. The older version names nothing, so
    # only the served row can start the read.
    _assert_no_run(organization)
    sent: list = []

    response = trace_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_marked(_content()),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    _assert_read_without_probe(sent)


# The simulation mark is held off the served root, which names nothing. The
# view must hand each of these to the gate with the rows it reads, as the span
# detail and the voice call detail do.
_TRACE_GATE_INPUTS = [
    pytest.param({"others": (_marked({}),)}, id="another-served-span"),
    pytest.param({"root_resources": _marked({})}, id="root-resource-attributes"),
    pytest.param(
        {"others": (_content(),), "other_resources": _marked({})},
        id="another-span-resource-attributes",
    ),
    pytest.param({"trace_metadata": _marked({})}, id="trace-row-metadata"),
]


@pytest.mark.parametrize("held", _TRACE_GATE_INPUTS)
def test_trace_detail_reads_version_evidence_where_the_mark_is_held_off_the_root(
    trace_detail: Callable[..., Any], organization: Any, held: dict[str, Any]
) -> None:
    # Guard: passes on reverts A and B; it fails only where the view drops an
    # input of the gate. The older version names nothing, so only that input
    # can start the read with no probe; where the view drops it, a probe is
    # sent first.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = trace_detail(unserved=True, earlier={}, sent=sent, **held)

    assert response.status_code == status.HTTP_200_OK, response.content
    _assert_read_without_probe(sent)


def test_trace_detail_reads_version_evidence_where_the_organization_is_unknown(
    trace_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: passes on reverts A and B. The gates' input only: the request's
    # project scope is read with the request's own organization still.
    monkeypatch.setattr(
        simulation_recordings, "request_organization", lambda _request: None
    )
    sent: list = []

    response = trace_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_200_OK, response.content
    _assert_read_without_probe(sent)
    assert "://" not in _text(response.data["result"])


def test_trace_detail_is_unavailable_when_the_version_evidence_read_fails(
    trace_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    _run(organization, workspace, NO_RECORDINGS, calls=0)

    response = trace_detail(unserved=True, earlier=None)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_trace_detail_is_unavailable_when_the_run_lookup_fails(
    trace_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin: fails on revert A (no lookup is asked); passes on revert B.
    _run_lookup_fails(monkeypatch)
    # Nothing else of the detail asks the lookup: with every row served it
    # answers.
    control = trace_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.content
    sent: list = []

    response = trace_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert sent == []


# --- The trace detail on the trace store -------------------------------------------


@pytest.mark.parametrize(
    ("marked", "byte_cap"),
    [
        pytest.param(True, None, id="older-row-marked"),
        pytest.param(False, None, id="no-mark"),
        pytest.param(False, 1, id="no-mark-over-the-read-cap"),
    ],
)
def test_trace_detail_on_the_trace_store_withholds_where_an_older_row_is_marked(
    auth_client: Any,
    observe_project: Any,
    organization: Any,
    monkeypatch: pytest.MonkeyPatch,
    marked: bool,
    byte_cap: int | None,
) -> None:
    # The candidate probe, under the caps of the read's statement at half its
    # memory cap, in its own clause, and the evidence read's statements run
    # as built, on the trace store. The marked case is a guard: it passes on
    # revert A, and fails on revert B (the read is skipped and the URLs are
    # served). The twin with no mark fails on revert A (an evidence statement
    # is sent) and passes on revert B. The case over the read cap pins the
    # probe's own caps on the store: it fails where the probe is sent without
    # them, or where its overrun is answered as no candidate (the URLs are
    # served) or as no answer (503), and on revert B; it passes on revert A.
    # All pass on reverts C, D, E and F. The twin with no mark also runs the
    # probe's overflow modes, ``final`` and its table filters on the store
    # (``getSetting``, on the ClickHouse 25.3 of CI): it is skipped only where
    # the store answers each overflow mode ``throw``, ``final`` off and no
    # table filter, their defaults. So it shows that each of these settings
    # is known there, and that the store writes the empty filter map as a
    # text the probe reads as no filter.
    _assert_no_run(organization)
    if byte_cap is not None:
        # The read cap of the probe and of the read's statements, read as each
        # is sent (``evidence_statement_settings``); the probe's statement is
        # built at each call (``capped_candidate_probe_statement``), not kept.
        monkeypatch.setattr(
            simulation_recordings, "EVIDENCE_MAX_BYTES_TO_READ", byte_cap
        )
        assert (
            simulation_recordings.evidence_statement_settings(1)["max_bytes_to_read"]
            == byte_cap
        )
    sent: list[str] = []
    evidence_execute = simulation_recordings.evidence_execute

    def counted(sql: str, params: dict, settings: Any, timeout_ms: Any) -> list:
        sent.append(sql)
        return evidence_execute(sql, params, settings, timeout_ms)

    monkeypatch.setattr(simulation_recordings, "evidence_execute", counted)
    seeded = _Seeded(observe_project)
    trace_id = str(uuid.uuid4())
    attributes = _plain_attributes()
    root = seeded._span(trace_id, None, "conversation", attributes, seeded.start)
    # Two stored rows of one span: the older holds the origin mark in its
    # attributes (in the twin, nothing), and the newer, which the detail
    # serves, names nothing.
    older = {
        **root,
        "name": "earlier content",
        "span_attributes": _marked(attributes) if marked else attributes,
        # Distinct service names keep both physical rows even where the store
        # merges its parts between requests.
        "resource_attributes": {"service.name": "previous-service"},
    }
    latest = {
        **root,
        "name": "latest content",
        "created_at": seeded.start + timedelta(seconds=1),
        "resource_attributes": {},
    }
    seed_ch_spans([older, latest], version_from_created_at=True)
    cache.clear()

    response = auth_client.get(f"/tracer/trace/{trace_id}/")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    (entry,) = result["observation_spans"]
    assert entry["observation_span"]["name"] == "latest content"
    if marked:
        # The probe finds the older row, the read runs, and the trace is
        # served with no URL at all.
        assert sent
        assert "://" not in _text(result)
    elif byte_cap is not None:
        # The probe overruns its read cap, so the read runs: its size probe
        # overruns the same cap, and the read sets the trace aside in strict
        # mode without an evidence statement. Served with no URL at all.
        assert [_kind(sql) for sql in sent] == ["probe"]
        assert "://" not in _text(result)
    else:
        # The probe finds no candidate, under ``throw`` for each overflow
        # mode, with ``final`` off and no table filter: no evidence statement
        # is sent, and the URLs are served.
        assert sent == []
        assert RECORDING_URL in _text(result)


# --- The span detail by its bare id ----------------------------------------------


@pytest.fixture
def span_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """GET the span detail of a root span by its bare id. The detail read holds
    the latest version of the span, which names nothing; ``unserved`` says
    whether the trace has stored rows it does not serve, and ``earlier`` is
    the one earlier row the trace store holds (``_evidence``); ``attributes``
    replace what the latest version names. With ``unknown_organization`` the
    request's organization is unknown to the gate only: the view reads it for
    the project scope before the detail read and for the gate after it, so
    the stand-in of the detail read flips it.

    What the gate may read beyond the served root, each held only there:
    ``others`` are the attributes of one more served span of the trace each,
    ``root_resources`` and ``other_resources`` the resource attributes the
    detail read holds for the root and for each of ``others``, and
    ``trace_metadata`` the metadata of the Postgres trace row of the trace.
    ``sent``, ``probe_error``, ``read_only``, ``counted`` and ``read_error``
    as for ``_evidence``, whose trace store also holds the rows the detail
    read serves (``_stored``): the view's analytics service is the one
    ``_evidence`` returns."""

    def get(
        *,
        unserved: bool,
        earlier: dict[str, Any] | _Row | None = None,
        sent: list[_Sent] | None = None,
        attributes: dict[str, Any] | None = None,
        unknown_organization: bool = False,
        others: tuple[dict[str, Any], ...] = (),
        root_resources: dict[str, Any] | None = None,
        other_resources: dict[str, Any] | None = None,
        trace_metadata: dict[str, Any] | None = None,
        probe_error: Exception | None = None,
        read_only: bool = False,
        counted: int | None = None,
        read_error: Exception | None = None,
    ) -> Any:
        trace_id = str(uuid.uuid4())
        root = span_row(observe_project, attributes or _content(), trace_id=trace_id)
        root["metadata_json"] = "{}"
        rows = [root]
        resources: dict[str, str] = {}
        if root_resources is not None:
            resources[root["id"]] = json.dumps(root_resources)
        for index, other_attributes in enumerate(others):
            other = span_row(
                observe_project,
                other_attributes,
                span_id=f"other-{index}",
                trace_id=trace_id,
            )
            rows.append(other)
            if other_resources is not None:
                resources[other["id"]] = json.dumps(other_resources)
        if trace_metadata is not None:
            Trace.objects.create(
                id=trace_id,
                project=observe_project,
                name="call",
                metadata=trace_metadata,
            )
        detail = SimpleNamespace(
            spans=rows,
            evals=[],
            resource_json_by_span=resources,
            has_unserved_span_rows=unserved,
        )

        def read_span_detail(**_kwargs: Any) -> Any:
            if unknown_organization:
                monkeypatch.setattr(
                    span_views, "_get_request_organization", lambda _request: None
                )
            return detail

        monkeypatch.setattr(trace_detail_reads, "read_span_detail", read_span_detail)
        analytics = _evidence(
            monkeypatch,
            trace_id,
            earlier,
            sent,
            probe_error,
            read_only=read_only,
            served=_stored(rows, resources),
            counted=counted,
            read_error=read_error,
        )
        monkeypatch.setattr(span_views, "V2AnalyticsQueryService", lambda: analytics)
        return auth_client.get(f"/tracer/observation-span/{root['id']}/")

    return get


def test_span_detail_withholds_recordings_an_earlier_version_names(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)

    control = span_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.data
    assert _url_count(_text(control.data["result"])) > 0
    sent: list = []

    response = span_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    # The read ran (the organization has a run), and withheld the recordings.
    assert sent
    _assert_strict("span_detail", _text(response.data["result"]))


def test_span_detail_serves_recordings_an_earlier_version_keeps(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    baseline = _url_count(_text(span_detail(unserved=False).data["result"]))
    assert baseline > 0
    sent: list = []

    response = span_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: kept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    # The evidence of the earlier version was read, and kept the recordings.
    assert sent
    assert _url_count(_text(response.data["result"])) >= baseline


def test_span_detail_is_unavailable_when_the_version_evidence_read_fails(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    _run(organization, workspace, NO_RECORDINGS, calls=0)

    response = span_detail(unserved=True, earlier=None)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_span_detail_reads_no_version_evidence_without_unserved_rows(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []

    response = span_detail(
        unserved=False,
        earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}),
        sent=sent,
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert sent == []
    assert _url_count(_text(response.data["result"])) > 0


def test_span_detail_reads_evidence_where_an_older_version_holds_a_resource_mark(
    span_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (no probe is sent first) and on revert B (the
    # read is skipped and the URLs are served).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # The served version names nothing, and is no candidate of the read; an
    # older stored version holds a simulation mark in its resource attributes
    # only.
    response = span_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        attributes=_plain_attributes(),
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    # The probe finds a candidate, the read runs, and the span is withheld.
    _assert_probe_then_read(sent)
    assert "://" not in _text(response.data["result"])


@pytest.mark.parametrize("earlier", _OLDER_CANDIDATES)
def test_span_detail_withholds_where_an_older_version_is_a_candidate(
    span_detail: Callable[..., Any], organization: Any, earlier: _Row
) -> None:
    # Pin: fails on revert A (no probe is sent first) and on revert B (the
    # read is skipped and the URLs are served).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = span_detail(
        unserved=True, earlier=earlier, sent=sent, attributes=_plain_attributes()
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    # The probe finds the older row, the read runs, and the span is served
    # with no URL at all.
    _assert_probe_then_read(sent)
    assert "://" not in _text(response.data["result"])


def test_span_detail_reads_no_version_evidence_where_no_stored_row_is_a_candidate(
    span_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (an evidence statement is sent) and on revert B
    # (no probe is sent).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # Neither the served row nor the older one is a candidate of the read.
    response = span_detail(
        unserved=True, earlier={}, sent=sent, attributes=_plain_attributes()
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    # One probe, which finds no candidate: no evidence read, and the URLs are
    # served.
    assert _kinds(sent) == ["candidate"]
    assert _url_count(_text(response.data["result"])) > 0


@pytest.mark.parametrize(
    ("over", "kinds"),
    [
        pytest.param(1, ["candidate", "probe"], id="over-the-bound"),
        pytest.param(0, ["candidate"], id="at-the-bound"),
    ],
)
def test_span_detail_serves_a_trace_over_the_read_bound_in_strict_mode(
    span_detail: Callable[..., Any], organization: Any, over: int, kinds: list[str]
) -> None:
    # Pin of the row count. Over the bound, it fails on revert C (the read is
    # skipped and the URLs are served), on revert A (no probe is sent first)
    # and on revert B (the read is skipped). At the bound, the twin passes on
    # revert C, and fails on revert A (the size probe is sent) and on revert
    # B (no probe is sent).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # No stored row is a candidate of the read; the store counts the trace's
    # rows at, or one over, the most the read takes.
    response = span_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_attributes(),
        counted=simulation_recordings.EVIDENCE_MAX_ROWS + over,
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert _kinds(sent) == kinds
    text = _text(response.data["result"])
    if over:
        # The read sets the trace aside unread: the span is served with no URL.
        assert "://" not in text
    else:
        assert _url_count(text) > 0


def test_span_detail_is_unavailable_when_the_candidate_probe_fails(
    span_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (the read runs and answers) and on revert B (the
    # read is skipped).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = span_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        probe_error=RuntimeError("down"),
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]


def test_span_detail_is_unavailable_when_the_candidate_probe_finds_no_row(
    span_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (the size probe, not the candidate probe, is
    # sent) and on revert B (the read is skipped).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = span_detail(unserved=True, earlier=None, sent=sent)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]


def test_span_detail_is_served_on_a_read_only_store_without_a_candidate(
    span_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (the read refuses the store: 503) and on revert B
    # (no probe is sent). The probe reaches the read-only client through the
    # view's real analytics service.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = span_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_attributes(),
        read_only=True,
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert _routes(sent) == [("candidate", "analytics")]
    assert _url_count(_text(response.data["result"])) > 0


def test_span_detail_is_unavailable_on_a_read_only_store_for_a_candidate(
    span_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (no probe is sent) and on revert B (the read is
    # skipped and the span served). The read refuses the store, as it does
    # wherever it runs there.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = span_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        attributes=_plain_attributes(),
        read_only=True,
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]


def test_span_detail_reads_version_evidence_where_a_served_row_names_a_mark(
    span_detail: Callable[..., Any], organization: Any
) -> None:
    # Guard: passes on reverts A and B. The older version names nothing, so
    # only the served row can start the read.
    _assert_no_run(organization)
    sent: list = []

    response = span_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_marked(_content()),
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    _assert_read_without_probe(sent)


# The simulation mark is held off the served root, which names nothing. The
# view must hand each of these to the gate with the rows it reads. The root's
# own resource attributes are handed twice (as its row and as one of the
# trace's spans), so that case fails only where the view drops both.
_SPAN_GATE_INPUTS = [
    pytest.param({"others": (_marked({}),)}, id="another-served-span"),
    pytest.param({"root_resources": _marked({})}, id="root-resource-attributes"),
    pytest.param(
        {"others": (_content(),), "other_resources": _marked({})},
        id="another-span-resource-attributes",
    ),
    pytest.param({"trace_metadata": _marked({})}, id="trace-row-metadata"),
]


@pytest.mark.parametrize("held", _SPAN_GATE_INPUTS)
def test_span_detail_reads_version_evidence_where_the_mark_is_held_off_the_root(
    span_detail: Callable[..., Any], organization: Any, held: dict[str, Any]
) -> None:
    # Guard: passes on reverts A and B; it fails only where the view drops an
    # input of the gate. The older version names nothing, so only that input
    # can start the read with no probe; where the view drops it, a probe is
    # sent first.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = span_detail(unserved=True, earlier={}, sent=sent, **held)

    assert response.status_code == status.HTTP_200_OK, response.data
    _assert_read_without_probe(sent)


def test_span_detail_reads_version_evidence_where_the_organization_is_unknown(
    span_detail: Callable[..., Any],
) -> None:
    # Guard: passes on reverts A and B.
    sent: list = []

    response = span_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        unknown_organization=True,
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    _assert_read_without_probe(sent)
    assert "://" not in _text(response.data["result"])


def test_span_detail_is_unavailable_when_the_run_lookup_fails(
    span_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin: fails on revert A (no lookup is asked); passes on revert B.
    _run_lookup_fails(monkeypatch)
    # Nothing else of the detail asks the lookup: with every row served it
    # answers.
    control = span_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.data
    sent: list = []

    response = span_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert sent == []


# --- The voice call detail -------------------------------------------------------


@pytest.fixture
def voice_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """GET the voice call detail of a call whose spans, as the detail read
    serves them, name nothing; the provider log names a provider call id no
    call holds. ``unserved``, ``earlier``, ``sent``, ``attributes``, ``others``,
    ``other_resources``, ``root_resources``, ``trace_metadata``,
    ``probe_error`` and ``read_only`` as for ``span_detail``; ``others`` are
    children of the root, or parentless spans of the trace with
    ``other_parent=""``, and ``unserved_resources`` are the resource
    attributes the detail read holds for a span it served no row of.
    ``counted`` and ``read_error`` as for ``_evidence``, whose trace store
    also holds the rows the detail read serves (``_stored``). The view's
    analytics service is the one ``_evidence`` returns."""
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: {
            "call_id": "provider-call",
            "recording_url": RECORDING_URL,
        },
    )

    def get(
        *,
        unserved: bool,
        earlier: dict[str, Any] | _Row | None = None,
        sent: list[_Sent] | None = None,
        attributes: dict[str, Any] | None = None,
        others: tuple[dict[str, Any], ...] = (),
        other_parent: str = "root",
        root_resources: dict[str, Any] | None = None,
        other_resources: dict[str, Any] | None = None,
        unserved_resources: dict[str, Any] | None = None,
        trace_metadata: dict[str, Any] | None = None,
        probe_error: Exception | None = None,
        read_only: bool = False,
        counted: int | None = None,
        read_error: Exception | None = None,
    ) -> Any:
        trace_id = str(uuid.uuid4())
        root = span_row(
            observe_project,
            attributes or linked_attributes(None),
            span_id="root",
            trace_id=trace_id,
        )
        child = span_row(
            observe_project,
            dict(CHILD_ATTRIBUTES),
            span_id="child",
            trace_id=trace_id,
            parent="root",
        )
        child["observation_type"] = "tts"
        rows = [root, child]
        resources: dict[str, str] = {}
        if root_resources is not None:
            resources["root"] = json.dumps(root_resources)
        for index, other_attributes in enumerate(others):
            other = span_row(
                observe_project,
                other_attributes,
                span_id=f"other-{index}",
                trace_id=trace_id,
                parent=other_parent,
            )
            # A parentless span that is no conversation is no root of the call.
            other["observation_type"] = "tts" if other_parent else "llm"
            rows.append(other)
            if other_resources is not None:
                resources[other["id"]] = json.dumps(other_resources)
        if unserved_resources is not None:
            resources["unserved-span"] = json.dumps(unserved_resources)
        if trace_metadata is not None:
            Trace.objects.create(
                id=trace_id,
                project=observe_project,
                name="call",
                metadata=trace_metadata,
            )
        detail = trace_detail_reads.TraceDetailRead(
            project_id=str(observe_project.id),
            spans=tuple(rows),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
            resource_json_by_span=resources,
            has_unserved_span_rows=unserved,
        )
        monkeypatch.setattr(
            "tracer.views.trace.read_trace_detail", lambda **_kwargs: detail
        )
        analytics = _evidence(
            monkeypatch,
            trace_id,
            earlier,
            sent,
            probe_error,
            read_only=read_only,
            served=_stored(rows, resources),
            counted=counted,
            read_error=read_error,
        )
        monkeypatch.setattr(
            "tracer.views.trace.V2AnalyticsQueryService", lambda: analytics
        )
        return auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )

    return get


def test_voice_call_detail_withholds_recordings_an_earlier_version_names(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []

    response = voice_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The read ran (the organization has a run), and withheld the recordings.
    assert sent
    result = response.json()["result"]
    assert "://" not in json.dumps(result, default=str)
    assert result["recording_available"] is False


def test_voice_call_detail_serves_recordings_an_earlier_version_keeps(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    sent: list = []

    response = voice_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: kept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The evidence of the earlier version was read, and kept the recordings.
    assert sent
    result = response.json()["result"]
    assert result["recording_available"] is True
    assert result["recording_url"] == RECORDING_URL


def test_voice_call_detail_is_unavailable_when_the_version_evidence_read_fails(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    _run(organization, workspace, NO_RECORDINGS, calls=0)

    response = voice_detail(unserved=True, earlier=None)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_voice_call_detail_reads_no_version_evidence_without_unserved_rows(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    # Guard: passes on reverts A and B.
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []

    response = voice_detail(
        unserved=False,
        earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}),
        sent=sent,
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent == []
    assert response.json()["result"]["recording_url"] == RECORDING_URL


def test_voice_call_detail_reads_evidence_where_an_older_version_holds_a_resource_mark(
    voice_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (no probe is sent first) and on revert B (the
    # read is skipped and the URLs are served).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # The served version names nothing, and is no candidate of the read; an
    # older stored version holds a simulation mark in its resource attributes
    # only.
    response = voice_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        attributes=_plain_voice_attributes(),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The probe finds a candidate, the read runs, and the call is withheld.
    _assert_probe_then_read(sent)
    assert "://" not in json.dumps(response.json()["result"], default=str)


@pytest.mark.parametrize("earlier", _OLDER_CANDIDATES)
def test_voice_call_detail_withholds_where_an_older_version_is_a_candidate(
    voice_detail: Callable[..., Any], organization: Any, earlier: _Row
) -> None:
    # Pin: fails on revert A (no probe is sent first) and on revert B (the
    # read is skipped and the URLs are served).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = voice_detail(
        unserved=True,
        earlier=earlier,
        sent=sent,
        attributes=_plain_voice_attributes(),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The probe finds the older row, the read runs, and the call is served
    # with no URL at all.
    _assert_probe_then_read(sent)
    assert "://" not in json.dumps(response.json()["result"], default=str)


def test_voice_call_detail_reads_no_evidence_where_no_stored_row_is_a_candidate(
    voice_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (an evidence statement is sent) and on revert B
    # (no probe is sent).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # No served row nor the older one is a candidate of the read.
    response = voice_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_voice_attributes(),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # One probe, which finds no candidate: no evidence read, and the URLs are
    # served.
    assert _kinds(sent) == ["candidate"]
    assert response.json()["result"]["recording_url"] == RECORDING_URL


@pytest.mark.parametrize(
    ("over", "kinds"),
    [
        pytest.param(1, ["candidate", "probe"], id="over-the-bound"),
        pytest.param(0, ["candidate"], id="at-the-bound"),
    ],
)
def test_voice_call_detail_serves_a_trace_over_the_read_bound_in_strict_mode(
    voice_detail: Callable[..., Any], organization: Any, over: int, kinds: list[str]
) -> None:
    # Pin of the row count. Over the bound, it fails on revert C (the read is
    # skipped and the URLs are served), on revert A (no probe is sent first)
    # and on revert B (the read is skipped). At the bound, the twin passes on
    # revert C, and fails on revert A (the size probe is sent) and on revert
    # B (no probe is sent).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    # No stored row is a candidate of the read; the store counts the trace's
    # rows at, or one over, the most the read takes.
    response = voice_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_voice_attributes(),
        counted=simulation_recordings.EVIDENCE_MAX_ROWS + over,
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _kinds(sent) == kinds
    result = response.json()["result"]
    if over:
        # The read sets the trace aside unread: the call is served with no
        # URL.
        assert "://" not in json.dumps(result, default=str)
    else:
        assert result["recording_url"] == RECORDING_URL


def test_voice_call_detail_is_unavailable_when_the_candidate_probe_fails(
    voice_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (the read runs and answers) and on revert B (the
    # read is skipped).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = voice_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        probe_error=RuntimeError("down"),
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]


def test_voice_call_detail_is_unavailable_when_the_candidate_probe_finds_no_row(
    voice_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (the size probe, not the candidate probe, is
    # sent) and on revert B (the read is skipped).
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = voice_detail(unserved=True, earlier=None, sent=sent)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]


def test_voice_call_detail_is_served_on_a_read_only_store_without_a_candidate(
    voice_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (the read refuses the store: 503) and on revert B
    # (no probe is sent). The probe reaches the read-only client through the
    # view's real analytics service.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = voice_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_plain_voice_attributes(),
        read_only=True,
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _routes(sent) == [("candidate", "analytics")]
    assert response.json()["result"]["recording_url"] == RECORDING_URL


def test_voice_call_detail_is_unavailable_on_a_read_only_store_for_a_candidate(
    voice_detail: Callable[..., Any], organization: Any
) -> None:
    # Pin: fails on revert A (no probe is sent) and on revert B (the read is
    # skipped and the call served). The read refuses the store, as it does
    # wherever it runs there.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = voice_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        attributes=_plain_voice_attributes(),
        read_only=True,
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert _routes(sent) == [("candidate", "analytics")]


def test_voice_call_detail_reads_version_evidence_where_a_served_row_names_a_mark(
    voice_detail: Callable[..., Any], organization: Any
) -> None:
    # Guard: passes on reverts A and B. The older version names nothing, so
    # only the served row can start the read.
    _assert_no_run(organization)
    sent: list = []

    response = voice_detail(
        unserved=True,
        earlier={},
        sent=sent,
        attributes=_marked(linked_attributes(None)),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    _assert_read_without_probe(sent)


# The simulation mark is held off the served root, which names nothing. The
# view must hand each of these to the gate with the rows it reads: a child of
# the root, a parentless span that is not the root, the resource attributes of
# the root, of a child and of a span the read served no row of, and the trace
# row. The root's own resource attributes are handed twice (as its row and as
# the first of the call's spans), so that case fails only where the view drops
# both.
_VOICE_GATE_INPUTS = [
    pytest.param({"others": (_marked({}),)}, id="child-span"),
    pytest.param(
        {"others": (_marked({}),), "other_parent": ""}, id="parentless-other-span"
    ),
    pytest.param({"root_resources": _marked({})}, id="root-resource-attributes"),
    pytest.param(
        {
            "others": (linked_attributes(None),),
            "other_resources": _marked({}),
        },
        id="child-resource-attributes",
    ),
    pytest.param(
        {
            "others": (linked_attributes(None),),
            "other_parent": "",
            "other_resources": _marked({}),
        },
        id="parentless-other-span-resource-attributes",
    ),
    pytest.param(
        {"unserved_resources": _marked({})}, id="unserved-span-resource-attributes"
    ),
    pytest.param({"trace_metadata": _marked({})}, id="trace-row-metadata"),
]


@pytest.mark.parametrize("held", _VOICE_GATE_INPUTS)
def test_voice_call_detail_reads_version_evidence_where_the_mark_is_held_off_the_root(
    voice_detail: Callable[..., Any], organization: Any, held: dict[str, Any]
) -> None:
    # Guard: passes on reverts A and B; it fails only where the view drops an
    # input of the gate. The older version names nothing, so only that input
    # can start the read with no probe; where the view drops it, a probe is
    # sent first.
    _assert_no_run(organization)
    sent: list[_Sent] = []

    response = voice_detail(unserved=True, earlier={}, sent=sent, **held)

    assert response.status_code == status.HTTP_200_OK, response.content
    _assert_read_without_probe(sent)


# This pins ``_voice_call_detail_clickhouse`` called without a wall, as a
# caller other than the endpoint calls it: the detail then starts a wall of its
# own only where a statement is sent (the probe or the read), once, and the two
# share it. The stand-in below calls it with no wall and no analytics service,
# and counts the walls started after that point.
@pytest.mark.parametrize(
    ("unserved", "earlier", "walls", "kinds"),
    [
        pytest.param(False, None, 0, [], id="every-row-served"),
        pytest.param(True, {}, 1, ["candidate"], id="probe-finds-no-candidate"),
        pytest.param(
            True,
            _marked({}),
            1,
            ["candidate", "probe", "evidence"],
            id="probe-finds-a-candidate",
        ),
    ],
)
def test_voice_call_detail_called_without_a_wall_starts_one_where_it_sends(
    voice_detail: Callable[..., Any],
    organization: Any,
    monkeypatch: pytest.MonkeyPatch,
    unserved: bool,
    earlier: dict[str, Any] | None,
    walls: int,
    kinds: list[str],
) -> None:
    # Pin for the two cases that send a statement: they fail on revert A (no
    # probe is sent first) and on revert B (no statement is sent, and no wall
    # started). The every-row-served case is a guard on both.
    _assert_no_run(organization)
    starts: list[int] = []
    original = trace_views.TraceView._voice_call_detail_clickhouse

    def without_wall(
        view: Any, request: Any, trace_id: Any, detail: Any, eval_configs: Any, **_: Any
    ) -> Any:
        real_start = ReadDeadline.start

        def counting_start(total_ms: int, **kwargs: Any) -> ReadDeadline:
            starts.append(total_ms)
            return real_start(total_ms, **kwargs)

        monkeypatch.setattr(ReadDeadline, "start", staticmethod(counting_start))
        return original(view, request, trace_id, detail, eval_configs)

    monkeypatch.setattr(
        trace_views.TraceView, "_voice_call_detail_clickhouse", without_wall
    )
    sent: list[_Sent] = []

    # No served row is a candidate of the read: only the older one can be.
    response = voice_detail(
        unserved=unserved,
        earlier=earlier,
        sent=sent,
        attributes=_plain_voice_attributes(),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # A wall is started once where a statement is sent, and not otherwise.
    assert starts.count(trace_views.VOICE_CALL_DETAIL_DEADLINE_MS) == walls
    assert _kinds(sent) == kinds


@pytest.mark.parametrize(
    ("earlier", "kinds"),
    [
        pytest.param({}, ["candidate"], id="probe-finds-no-candidate"),
        pytest.param(
            _marked({}),
            ["candidate", "probe", "evidence"],
            id="probe-finds-a-candidate",
        ),
    ],
)
def test_voice_call_detail_probe_and_read_share_the_endpoint_wall(
    voice_detail: Callable[..., Any],
    organization: Any,
    monkeypatch: pytest.MonkeyPatch,
    earlier: dict[str, Any],
    kinds: list[str],
) -> None:
    # Pin: fails on revert A (no probe is sent first) and on revert B (no
    # statement is sent). Across the whole request, unstubbed, the one wall
    # of the detail's length is the endpoint's: the probe, and the read where
    # it runs, are sent under what is left of it.
    _assert_no_run(organization)
    starts: list[int] = []
    real_start = ReadDeadline.start

    def counting_start(total_ms: int, **kwargs: Any) -> ReadDeadline:
        starts.append(total_ms)
        return real_start(total_ms, **kwargs)

    monkeypatch.setattr(ReadDeadline, "start", staticmethod(counting_start))
    sent: list[_Sent] = []

    # No served row is a candidate of the read: only the older one can be.
    response = voice_detail(
        unserved=True,
        earlier=earlier,
        sent=sent,
        attributes=_plain_voice_attributes(),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert starts.count(trace_views.VOICE_CALL_DETAIL_DEADLINE_MS) == 1
    assert _kinds(sent) == kinds
    assert all(
        0 < statement.timeout_ms <= trace_views.VOICE_CALL_DETAIL_DEADLINE_MS
        for statement in sent
    )
    # The server is asked to stop the probe at what is left of that wall.
    assert sent[0].cap_ms == sent[0].timeout_ms


def test_voice_call_detail_reads_version_evidence_where_the_organization_is_unknown(
    voice_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: passes on reverts A and B. The gates' input only: the request's
    # project scope is read with the request's own organization still.
    monkeypatch.setattr(
        simulation_recordings, "request_organization", lambda _request: None
    )
    sent: list = []

    response = voice_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_200_OK, response.content
    _assert_read_without_probe(sent)
    assert "://" not in json.dumps(response.json()["result"], default=str)


def test_voice_call_detail_is_unavailable_when_the_run_lookup_fails(
    voice_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pin: fails on revert A (no lookup is asked); passes on revert B.
    _run_lookup_fails(monkeypatch)
    # Nothing else of the detail asks the lookup: with every row served it
    # answers.
    control = voice_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.content
    sent: list = []

    response = voice_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert sent == []


def test_known_org_without_calls_skips_evidence_read_for_raw_log_only_candidate(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_no_run(organization)
    sent: list[_Sent] = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    raw_log_only = _older(
        attributes={"raw_log": json.dumps({"call_id": "vapi-call-only-123"})}
    )
    analytics = _evidence(monkeypatch, trace_id, raw_log_only, sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    assert evidence == simulation_recordings.DetailTraceEvidence()
    assert _kinds(sent) == ["candidate"]
    assert "mapContains(attrs_string, 'raw_log')" not in sent[0].sql
    assert "multiSearchAny(attrs_string['raw_log']," in sent[0].sql

    # A raw_log carrying an actual direct call-link token still triggers the read.
    sent_linked: list[_Sent] = []
    linked_raw_log = _older(
        attributes={
            "raw_log": json.dumps(
                {"call_id": "vapi-call-123", SIMULATION_MARK_KEY: str(uuid.uuid4())}
            )
        }
    )
    analytics_linked = _evidence(monkeypatch, trace_id, linked_raw_log, sent_linked)

    evidence_linked = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics_linked,
    )

    _assert_probe_then_read(sent_linked)
    assert len(evidence_linked.elements) == 1


def test_known_org_with_calls_still_runs_evidence_read_for_raw_log_candidate(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda org, memo=None: True,
    )
    sent: list[_Sent] = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    raw_log_only = _older(
        attributes={"raw_log": json.dumps({"call_id": "vapi-call-with-org-calls"})}
    )
    analytics = _evidence(monkeypatch, trace_id, raw_log_only, sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    assert _kinds(sent) == ["probe", "evidence"]
    assert len(evidence.elements) == 1


def test_unknown_org_still_runs_evidence_read_for_raw_log_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[_Sent] = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    raw_log_only = _older(
        attributes={"raw_log": json.dumps({"call_id": "vapi-call-unknown-org"})}
    )
    analytics = _evidence(monkeypatch, trace_id, raw_log_only, sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        None,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
        analytics=analytics,
    )

    assert _kinds(sent) == ["probe", "evidence"]
    assert len(evidence.elements) == 1
