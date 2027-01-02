"""The evidence read that decides a trace's recording verdict, on ClickHouse.

The statements run on the real v2 ``spans`` table, built from
``002_spans_v2.sql`` and then ``013_attributes_extra_as_string.sql``, so
``attributes_extra`` is ``String`` as deployed and ``metadata`` and
``resource_attrs`` are typed JSON. Merges are stopped, so every version of a
row stays a physical row.

Each trace is decided by every physical row of it: the read returns, per
trace, the distinct tuples of what its rows name, and the extraction equals
the link resolver's reading of the same row for every vector, including the
values the store cannot read as JSON, which the resolver decides from their
text. More tuples than the cap, a trace over the per-trace bound, one the
page budget sets aside, and a trace whose own statement overruns a per-query
cap are served in strict mode; any other failure leaves the read unavailable.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError as ConnectDatabaseError
from clickhouse_driver.errors import ErrorCodes, ServerException

from conftest import _ch_test_native_client, _ch_test_owned_database
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from tracer.services import simulation_recordings
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements
from tracer.services.clickhouse.v2.span_reader import merge_span_attributes
from tracer.services.simulation_recordings import (
    SIMULATOR_CALL_EXECUTION_KEYS,
    STRICT_CAP_OVERRUN,
    STRICT_NO_ROWS,
    STRICT_OVER_BOUND,
    STRICT_OVERFLOW,
    STRICT_PAGE_BUDGET,
    TraceEvidenceUnavailable,
    TracePageRecordingGate,
    _mark_and_runs,
    _stripped,
    evidence_statement,
    is_cap_overrun,
    probe_statement,
    read_trace_evidence,
    span_call_links,
    trace_evidence_key,
)
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
from tracer.tests.test_simulation_call_recordings import (
    METADATA_LINK_FORMS,
    PROVIDER_RAW_LOGS,
    _metadata_link,
    _spellings,
)

pytestmark = pytest.mark.integration

SCHEMA = Path(__file__).parents[1] / "services" / "clickhouse" / "v2" / "schema"
START = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
WALL_MS = 60_000
RECORDING_URL = "https://recordings.example.test/evidence-call.wav"

_INSERT = (
    "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id, "
    "name, attrs_string, attrs_number, attrs_bool, attributes_extra, metadata, "
    "resource_attrs, _version) "
    "SELECT toUUID(%(project)s), 'span', toDateTime64(%(start)s, 6, 'UTC'), "
    "%(trace)s, concat(%(span)s, toString(number)), 'span', "
    "mapFromArrays(CAST(%(s_keys)s, 'Array(String)'), "
    "CAST(%(s_values)s, 'Array(String)')), "
    "mapFromArrays(CAST(%(n_keys)s, 'Array(String)'), "
    "CAST(%(n_values)s, 'Array(Float64)')), "
    "mapFromArrays(CAST(%(b_keys)s, 'Array(String)'), "
    "CAST(%(b_values)s, 'Array(UInt8)')), "
    "%(extra)s, CAST(%(metadata)s, 'JSON'), CAST(%(resource)s, 'JSON'), "
    "%(version)s "
    "FROM numbers(%(count)s)"
)


class _Store:
    """The test ClickHouse as the evidence read's ``execute``: each statement
    is sent with its own settings and the time left, and recorded."""

    def __init__(self, client):
        self.client = client
        self.sent: list[tuple[str, dict, dict]] = []

    def execute(self, sql, params, settings, timeout_ms):
        self.sent.append((sql, params, settings))
        rows, columns = self.client.execute(
            sql,
            params,
            with_column_types=True,
            settings={**settings, "max_execution_time": timeout_ms / 1000},
        )
        names = [name for name, _type in columns]
        return [dict(zip(names, row, strict=True)) for row in rows]

    def insert(
        self,
        *,
        project,
        trace,
        count=1,
        span="s",
        strings=None,
        numbers=None,
        flags=None,
        extra="{}",
        metadata="{}",
        resource="{}",
        version=1,
    ):
        strings, numbers, flags = strings or {}, numbers or {}, flags or {}
        self.client.execute(
            _INSERT,
            {
                "project": project,
                "start": START.strftime("%Y-%m-%d %H:%M:%S"),
                "trace": trace,
                "span": span,
                "s_keys": list(strings),
                "s_values": list(strings.values()),
                "n_keys": list(numbers),
                "n_values": [float(value) for value in numbers.values()],
                "b_keys": list(flags),
                "b_values": [int(value) for value in flags.values()],
                "extra": extra,
                "metadata": metadata,
                "resource": resource,
                "version": version,
                "count": count,
            },
        )

    def rows(self, project, trace):
        """Each physical row of a trace as the link resolver reads it."""
        rows, columns = self.client.execute(
            "SELECT attrs_string, attrs_number, attrs_bool, attributes_extra, "
            "toJSONString(metadata) AS metadata_text, "
            "toJSONString(resource_attrs) AS resource_text "
            "FROM spans WHERE project_id = toUUID(%(project)s) "
            "AND trace_id = %(trace)s",
            {"project": project, "trace": trace},
            with_column_types=True,
        )
        names = [name for name, _type in columns]
        return [dict(zip(names, row, strict=True)) for row in rows]


@pytest.fixture(scope="module")
def store():
    with (
        _ch_test_owned_database("test_recording_evidence_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        for filename in ("002_spans_v2.sql", "013_attributes_extra_as_string.sql"):
            for sql in split_statements((SCHEMA / filename).read_text()):
                client.execute(sql)
        client.execute("ALTER TABLE spans REMOVE TTL")
        client.execute("SYSTEM STOP MERGES spans")
        yield _Store(client)


def _trace():
    return str(uuid.uuid4()), uuid.uuid4().hex


def _read(store, keys, **kwargs):
    return read_trace_evidence(
        keys,
        execute=store.execute,
        deadline=ReadDeadline.start(WALL_MS),
        **kwargs,
    )


def _reader_evidence(row):
    """What the link resolver reads in one physical row, as the gate reads a
    span: its links, provider call id, origin mark and run references."""
    attributes = merge_span_attributes(
        row["attrs_string"],
        row["attrs_number"],
        row["attrs_bool"],
        row["attributes_extra"],
    )
    links, provider = span_call_links(attributes, metadata=row["metadata_text"])
    marked, refs = _mark_and_runs(
        attributes, row["metadata_text"], row["resource_text"]
    )
    return (
        frozenset(links),
        _stripped(provider),
        marked,
        frozenset(refs) if marked else frozenset(),
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            {"fi.simulation.origin": "simulation", "service.name": "worker"},
            {"fi.simulation.origin": "simulation"},
        ),
        (
            {"fi.simulation.run_id": 1, "fi.simulation.run_test_id": "test"},
            {"fi.simulation.run_id": 1, "fi.simulation.run_test_id": "test"},
        ),
        (
            {
                "fi.simulation.run_id": "flat",
                "fi": {
                    "simulation": {
                        "origin": True,
                        "run_id": "nested",
                        "run_test_id": 2,
                        "label": "trial",
                    },
                    "region": "local",
                },
            },
            {
                "fi.simulation.run_id": "flat",
                "fi": {
                    "simulation": {"origin": True, "run_id": "nested", "run_test_id": 2}
                },
            },
        ),
        (
            '{"fi":{"simulation":{"origin":true}}}',
            {"fi": {"simulation": {"origin": True}}},
        ),
        (json.dumps('{"fi.simulation.run_id":"run"}'), {"fi.simulation.run_id": "run"}),
        ({"fi.simulation.origin": False, "fi": {"simulation": {"run_id": ""}}}, None),
        ({"fi": {"simulation": "run"}}, None),
        ("not JSON", None),
        ("[]", None),
        (None, None),
    ],
)
def test_recording_resource_marks_preserve_the_gate_fields(source, expected):
    marks = simulation_recordings.recording_resource_marks(source)

    assert marks == expected
    assert _mark_and_runs(marks) == _mark_and_runs(source)


# --- Which errors are a statement's own cap ------------------------------------

_QUERY_MEMORY = (
    "DB::Exception: Memory limit (for query) exceeded: would use 2.00 GiB "
    "(attempt to allocate chunk of 4194304 bytes), maximum: 2.00 GiB."
)
# The wording the servers this runs on use for a statement's own memory limit.
_QUERY_MEMORY_CURRENT = (
    "DB::Exception: Query memory limit exceeded: would use 2.00 GiB "
    "(attempt to allocate chunk of 4194304 bytes), maximum: 2.00 GiB."
)
_TOTAL_MEMORY = (
    "DB::Exception: Memory limit (total) exceeded: would use 30.00 GiB "
    "(attempt to allocate chunk of 4194304 bytes), maximum: 28.80 GiB."
)
_USER_MEMORY = (
    "DB::Exception: Memory limit (for user) exceeded: would use 9.00 GiB "
    "(attempt to allocate chunk of 4194304 bytes), maximum: 9.00 GiB."
)


@pytest.mark.parametrize(
    "error,overrun",
    [
        (ServerException(_QUERY_MEMORY, code=ErrorCodes.MEMORY_LIMIT_EXCEEDED), True),
        (
            ServerException(
                _QUERY_MEMORY_CURRENT, code=ErrorCodes.MEMORY_LIMIT_EXCEEDED
            ),
            True,
        ),
        (ServerException(_TOTAL_MEMORY, code=ErrorCodes.MEMORY_LIMIT_EXCEEDED), False),
        (ServerException(_USER_MEMORY, code=ErrorCodes.MEMORY_LIMIT_EXCEEDED), False),
        (ServerException("Limit for bytes", code=ErrorCodes.TOO_MANY_BYTES), True),
        (ServerException("Limit for rows", code=ErrorCodes.TOO_MANY_ROWS), True),
        (
            ServerException("Limit for result", code=ErrorCodes.TOO_MANY_ROWS_OR_BYTES),
            True,
        ),
        (ServerException("Timeout exceeded", code=ErrorCodes.TIMEOUT_EXCEEDED), False),
        (
            ServerException(
                "Too many simultaneous queries",
                code=ErrorCodes.TOO_MANY_SIMULTANEOUS_QUERIES,
            ),
            False,
        ),
        (
            ConnectDatabaseError(
                "Received ClickHouse exception, code: 241, server response: "
                f"Code: 241. {_QUERY_MEMORY} (MEMORY_LIMIT_EXCEEDED)"
            ),
            True,
        ),
        (
            ConnectDatabaseError(
                "Received ClickHouse exception, code: 241, server response: "
                f"Code: 241. {_TOTAL_MEMORY} (MEMORY_LIMIT_EXCEEDED)"
            ),
            False,
        ),
        (ReadDeadlineExceeded("read deadline exceeded"), False),
        (ValueError("Memory limit (for query) exceeded"), False),
    ],
    ids=[
        "query-memory",
        "query-memory-current",
        "total-memory",
        "user-memory",
        "bytes",
        "rows",
        "result",
        "timeout",
        "simultaneous",
        "http-query-memory",
        "http-total-memory",
        "deadline",
        "not-clickhouse",
    ],
)
def test_only_a_statements_own_limit_is_a_cap_overrun(error, overrun):
    assert is_cap_overrun(error) is overrun


# --- 5.7: the statements read every row --------------------------------------


def test_evidence_statement_has_no_row_or_time_bound(store):
    project, trace = _trace()
    store.insert(
        project=project,
        trace=trace,
        count=3,
        strings={"fi.simulator.call_execution_id": str(uuid.uuid4())},
    )
    store.sent.clear()

    evidence = _read(store, [(project, trace)])

    assert len(evidence.elements[trace_evidence_key(project, trace)]) == 1
    sent = [sql for sql, _params, _settings in store.sent]
    cap = simulation_recordings.EVIDENCE_CAP
    assert sent == [probe_statement(), evidence_statement(cap)]
    for sql in sent:
        code = re.sub(r"'(?:[^'\\]|\\.)*'", "''", sql)
        assert not re.search(r"\bLIMIT\b", code, flags=re.IGNORECASE)
        assert not re.search(r"\bFINAL\b", code, flags=re.IGNORECASE)
        assert "start_time" not in sql
        assert "GROUP BY project_id, trace_id" in sql
    for _sql, params, settings in store.sent:
        # Its own settings: one thread and one result row per trace listed.
        assert settings["max_threads"] == 1
        assert settings["max_result_rows"] == len(params["ev_pairs"]) - 1 == 1


# --- 5.5: every version is read --------------------------------------------------


@pytest.mark.django_db
def test_link_in_a_superseded_version_still_withholds(store, organization, workspace):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, "traces", organization, workspace)
    project, trace = _trace()
    store.insert(
        project=project,
        trace=trace,
        strings={"fi.simulator.call_execution_id": str(call.id)},
        version=1,
    )
    store.insert(project=project, trace=trace, version=2)
    # The latest version names no call: a read of the latest state finds none.
    latest = store.client.execute(
        "SELECT countIf(mapContains(attrs_string, "
        "'fi.simulator.call_execution_id')), count() FROM spans FINAL "
        "WHERE project_id = toUUID(%(project)s) AND trace_id = %(trace)s",
        {"project": project, "trace": trace},
    )
    assert latest == [(0, 1)]
    key = trace_evidence_key(project, trace)

    evidence = _read(store, [key])

    (element,) = evidence.elements[key]
    assert element.links == frozenset({str(call.id)})
    page_row = {"recording_url": RECORDING_URL}
    gate = TracePageRecordingGate(organization, [page_row], [key], evidence=evidence)
    assert gate.withholds_trace(key)
    payload = {"attributes": dict(page_row), "note": f"Listen at {RECORDING_URL}"}
    served = gate.payload(payload, page_row, key)
    assert RECORDING_URL not in json.dumps(served)


# --- 5.4: overflow withholds ----------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("cap,withheld", [(2, True), (3, False)])
def test_evidence_overflow_withholds(
    store, organization, workspace, monkeypatch, cap, withheld
):
    # Three distinct links, each to a call whose run keeps its recordings: with
    # room for all three the trace keeps its URLs; past the cap it is withheld.
    _run_test, _, calls = _voice_run(organization, workspace, calls=3)
    project, trace = _trace()
    for index, call in enumerate(calls):
        store.insert(
            project=project,
            trace=trace,
            span=f"s{index}-",
            strings={"fi.simulator.call_execution_id": str(call.id)},
        )
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_CAP", cap)
    key = trace_evidence_key(project, trace)

    evidence = _read(store, [key])

    assert (evidence.strict.get(key) == STRICT_OVERFLOW) is withheld
    page_row = {"recording_url": RECORDING_URL}
    gate = TracePageRecordingGate(organization, [page_row], [key], evidence=evidence)
    served = gate.payload({"attributes": dict(page_row)}, page_row, key)
    assert gate.withholds_trace(key) is withheld
    assert (RECORDING_URL in json.dumps(served)) is not withheld


# --- 5.8i and the one-trace retry ----------------------------------------------


def _raising(store, message, *, keys_over=0):
    """``store.execute``, with every evidence statement listing more than
    ``keys_over`` traces (and the one listing the first trace alone) raising
    a memory error with ``message``."""
    first: list = []

    def execute(sql, params, settings, timeout_ms):
        listed = len(params["ev_pairs"]) - 1
        if "groupUniqArrayIf" in sql:
            if not first:
                first.append(params["ev_pairs"][0])
            alone = listed == 1 and params["ev_pairs"][0] == first[0]
            if listed > keys_over or alone:
                raise ServerException(message, code=ErrorCodes.MEMORY_LIMIT_EXCEEDED)
        return store.execute(sql, params, settings, timeout_ms)

    return execute


@pytest.mark.parametrize("missing", ["unavailable", "strict"])
def test_server_wide_memory_error_is_not_a_cap_overrun(store, missing):
    project, trace = _trace()
    store.insert(
        project=project,
        trace=trace,
        strings={"call_execution_id": str(uuid.uuid4())},
    )

    with pytest.raises(TraceEvidenceUnavailable):
        read_trace_evidence(
            [(project, trace)],
            execute=_raising(store, _TOTAL_MEMORY),
            deadline=ReadDeadline.start(WALL_MS),
            missing=missing,
        )


def test_a_one_trace_statement_over_its_own_memory_limit_is_strict(store):
    project, trace = _trace()
    store.insert(
        project=project,
        trace=trace,
        strings={"call_execution_id": str(uuid.uuid4())},
    )
    key = trace_evidence_key(project, trace)

    evidence = read_trace_evidence(
        [key],
        execute=_raising(store, _QUERY_MEMORY),
        deadline=ReadDeadline.start(WALL_MS),
    )

    assert evidence.strict == {key: STRICT_CAP_OVERRUN}
    assert key not in evidence.elements


def test_a_statement_over_its_own_cap_is_read_again_one_trace_at_a_time(store):
    project, first_trace = _trace()
    second_trace = uuid.uuid4().hex
    for trace in (first_trace, second_trace):
        store.insert(
            project=project,
            trace=trace,
            strings={"call_execution_id": str(uuid.uuid4())},
        )
    keys = sorted(
        trace_evidence_key(project, trace) for trace in (first_trace, second_trace)
    )

    evidence = read_trace_evidence(
        keys,
        execute=_raising(store, _QUERY_MEMORY, keys_over=1),
        deadline=ReadDeadline.start(WALL_MS),
    )

    # The two-trace statement overran; each trace was read alone, and only the
    # one whose own statement overran again is served in strict mode.
    assert evidence.strict == {keys[0]: STRICT_CAP_OVERRUN}
    assert len(evidence.elements[keys[1]]) == 1


# --- Size rules and missing rows ------------------------------------------------


def test_size_rules_set_aside_the_largest_traces_before_any_evidence_statement(
    store, monkeypatch
):
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 3)
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 5)
    project = str(uuid.uuid4())
    sizes = {"over": 4, "largest": 3, "small-a": 2, "small-b": 2}
    keys = {}
    for name, count in sizes.items():
        trace = f"{name}-{uuid.uuid4().hex}"
        store.insert(
            project=project,
            trace=trace,
            count=count,
            strings={"call_execution_id": str(uuid.uuid4())},
        )
        keys[name] = trace_evidence_key(project, trace)

    for _ in range(2):
        store.sent.clear()
        evidence = _read(store, list(keys.values()))

        # Every retry makes the same choice, from the probe counts alone.
        assert evidence.strict == {
            keys["over"]: STRICT_OVER_BOUND,
            keys["largest"]: STRICT_PAGE_BUDGET,
        }
        assert set(evidence.elements) == {keys["small-a"], keys["small-b"]}
        read = {
            pair
            for sql, params, _settings in store.sent
            if "groupUniqArrayIf" in sql
            for pair in params["ev_pairs"]
        }
        assert keys["over"] not in read and keys["largest"] not in read


@pytest.mark.parametrize("missing", ["unavailable", "strict"])
def test_a_trace_with_no_row_has_no_verdict(store, missing):
    project, trace = _trace()
    key = trace_evidence_key(project, trace)

    if missing == "unavailable":
        with pytest.raises(TraceEvidenceUnavailable):
            _read(store, [key], missing=missing)
    else:
        assert _read(store, [key], missing=missing).strict == {key: STRICT_NO_ROWS}


# --- 5.6: the extraction equals the link resolver --------------------------------

CALL = str(uuid.uuid4())
PROVIDER = "provider-call-0042"
RUN = str(uuid.uuid4())


def _link_vectors():
    """The link-reader tests' positive vectors, each in every container the
    resolver reads: every spelling of the link (flat, camel, bare and nested)
    and of the call id, and every provider's raw call log."""
    vectors = {}
    for key in SIMULATOR_CALL_EXECUTION_KEYS:
        vectors[f"typed-map:{key}"] = {"strings": {key: CALL}}
    for index, spelling in enumerate(_spellings(CALL)):
        vectors[f"typed-map:spelling-{index}"] = {
            "strings": {SIMULATION_MARK_KEY: f" {spelling} "}
        }
    for form in METADATA_LINK_FORMS:
        link = _metadata_link(form, CALL)
        text = json.dumps(link)
        vectors.update(
            {
                f"{form}:metadata-column": {"metadata": text},
                f"{form}:metadata-text": {"strings": {"metadata": text}},
                f"{form}:metadata-quoted-text": {
                    "strings": {"metadata": json.dumps(text)}
                },
                f"{form}:eval-attributes-text": {"strings": {"eval_attributes": text}},
                f"{form}:eval-attributes-quoted-text": {
                    "strings": {"eval_attributes": json.dumps(text)}
                },
                f"{form}:raw-log-text": {"strings": {"raw_log": text}},
                f"{form}:extra": {"extra": text},
                f"{form}:extra-eval-attributes": {
                    "extra": json.dumps({"eval_attributes": link})
                },
                f"{form}:extra-eval-attributes-text": {
                    "extra": json.dumps({"eval_attributes": text})
                },
                f"{form}:extra-raw-log": {"extra": json.dumps({"raw_log": link})},
                f"{form}:extra-metadata": {"extra": json.dumps({"metadata": link})},
            }
        )
    for provider, (raw_log, _expected) in sorted(PROVIDER_RAW_LOGS.items()):
        text = json.dumps(raw_log)
        vectors.update(
            {
                f"{provider}:raw-log-text": {"strings": {"raw_log": text}},
                f"{provider}:extra-raw-log": {
                    "extra": json.dumps({"raw_log": raw_log})
                },
                f"{provider}:extra-raw-log-text": {
                    "extra": json.dumps({"raw_log": text})
                },
            }
        )
    vectors["raw-log-text:link-and-provider"] = {
        "strings": {"raw_log": json.dumps({"id": PROVIDER, "call_execution_id": CALL})}
    }
    return vectors


_POSITIVE = {
    **_link_vectors(),
    "typed-map:origin-flag": {"flags": {"fi.simulation.origin": 1}},
    "typed-map:origin-and-run": {
        "strings": {"fi.simulation.origin": "simulation", "fi.simulation.run_id": RUN}
    },
    "extra:marks-flat": {
        "extra": json.dumps(
            {"fi.simulation.origin": "simulation", "fi.simulation.run_id": RUN}
        )
    },
    "extra:marks-nested": {
        "extra": json.dumps(
            {"fi": {"simulation": {"origin": "simulation", "run_test_id": RUN}}}
        )
    },
    "metadata-column:marks": {
        "metadata": json.dumps(
            {"fi.simulation.origin": "simulation", "fi.simulation.run_id": RUN}
        )
    },
    "resource-attrs:marks": {
        "resource": json.dumps(
            {"fi.simulation.origin": "simulation", "fi.simulation.run_test_id": RUN}
        )
    },
    "resource-origin-with-attribute-run": {
        "strings": {"fi.simulation.run_id": RUN},
        "resource": json.dumps({"fi.simulation.origin": "simulation"}),
    },
}
_NEGATIVE = {
    "ordinary-metadata": {
        "strings": {"metadata": json.dumps({"user": "u-1", "tier": "gold"})}
    },
    "eval-attributes-without-link": {
        "strings": {"eval_attributes": json.dumps({"score": 0.9, "label": "ok"})}
    },
    "raw-log-without-link": {
        "strings": {"raw_log": json.dumps({"messages": [], "status": "ended"})}
    },
    "metadata-mentions-simulation": {
        "strings": {
            "metadata": json.dumps(
                {"source": "simulation", "simulator": {"name": "run-1"}}
            )
        }
    },
    "json-array-with-token": {
        "strings": {"metadata": json.dumps(["call_execution_id", CALL])}
    },
    "json-string-with-token": {
        "strings": {"eval_attributes": json.dumps(f"call_execution_id {CALL}")}
    },
    "extra-without-link": {
        "extra": json.dumps(
            {
                "eval_attributes": {"score": 1, "reason": "grounded"},
                "llm.input_messages": [{"role": "user", "content": "hi"}],
                "retrieval.documents": [
                    {"document.metadata": {"source": "kb", "page": 3}}
                ],
            }
        )
    },
}
# Values the store cannot read as JSON (the non-finite floats the adapter
# writes into attributes_extra), which the link resolver reads.
_FALLBACK = {
    "metadata-text": {
        "strings": {"metadata": f'{{"call_execution_id": "{CALL}", "score": NaN}}'}
    },
    "raw-log-text": {
        "strings": {"raw_log": f'{{"id": "{PROVIDER}", "duration": Infinity}}'}
    },
    "extra": {"extra": f'{{"fi.simulator.call_execution_id": "{CALL}", "score": NaN}}'},
}


def _seed_vector(store, columns):
    project, trace = _trace()
    store.insert(project=project, trace=trace, **columns)
    (row,) = store.rows(project, trace)
    key = trace_evidence_key(project, trace)
    return _read(store, [key]).elements[key], _reader_evidence(row)


@pytest.mark.parametrize("columns", list(_POSITIVE.values()), ids=list(_POSITIVE))
def test_evidence_extraction_matches_the_link_reader_for_every_vector(store, columns):
    elements, expected = _seed_vector(store, columns)

    assert any(expected), "a positive vector the link resolver reads nothing of"
    (element,) = elements
    assert not element.from_text
    found = (
        element.links,
        element.provider_call_id,
        element.origin,
        element.run_references,
    )
    assert found == expected


@pytest.mark.parametrize("columns", list(_NEGATIVE.values()), ids=list(_NEGATIVE))
def test_ordinary_values_yield_no_evidence(store, columns):
    elements, expected = _seed_vector(store, columns)

    assert expected == (frozenset(), None, False, frozenset())
    assert elements == ()


@pytest.mark.parametrize("columns", list(_FALLBACK.values()), ids=list(_FALLBACK))
def test_a_value_the_store_cannot_parse_is_decided_by_the_link_reader(store, columns):
    elements, expected = _seed_vector(store, columns)

    assert any(expected), "a fallback vector the link resolver reads nothing of"
    (element,) = elements
    assert element.from_text
    found = (
        element.links,
        element.provider_call_id,
        element.origin,
        element.run_references,
    )
    assert found == expected


# Text the store rejects as JSON that holds no ``{`` but does hold a link
# token: such text cannot decode to an object in Python either, so neither
# the store nor the link resolver finds anything in it.
_UNPARSABLE_WITHOUT_AN_OBJECT = {
    "metadata-text": {"strings": {"metadata": f"call_execution_id={CALL} NaN"}},
    "metadata-array-with-nan": {
        "strings": {"metadata": f'[NaN, "call_execution_id", "{CALL}"]'}
    },
    "eval-attributes-text": {
        "strings": {"eval_attributes": f"fi.simulator.call_execution_id: {CALL}"}
    },
    "raw-log-text": {
        "strings": {"raw_log": f"id={PROVIDER} call_execution_id={CALL} NaN"}
    },
    "extra-text": {"extra": f"fi.simulator.call_execution_id {CALL} NaN"},
    "extra-array-with-nan": {
        "extra": f'[NaN, "fi.simulator.call_execution_id", "{CALL}"]'
    },
}


@pytest.mark.parametrize(
    "columns",
    list(_UNPARSABLE_WITHOUT_AN_OBJECT.values()),
    ids=list(_UNPARSABLE_WITHOUT_AN_OBJECT),
)
def test_unparsable_text_without_an_object_serves_nothing_the_reader_acts_on(
    store, columns
):
    elements, expected = _seed_vector(store, columns)

    assert expected == (frozenset(), None, False, frozenset())
    assert elements == ()


# --- The settings each statement reaches the server with ------------------------


class _Driver:
    """The native driver behind the trace store's client: records each
    statement as it is sent and answers the probe and evidence statements
    for one trace."""

    def __init__(self, project, trace):
        self.project = project
        self.trace = trace
        self.sent: list[tuple[str, dict, dict]] = []

    def execute(self, query, params, *, with_column_types, settings):
        self.sent.append((query, params, settings))
        setting_cols = [
            *(
                (name, "String")
                for name, _ in simulation_recordings.PROBE_OVERFLOW_SETTINGS
            ),
            ("ev_final", "UInt8"),
            ("ev_table_filters", "String"),
            ("ev_limit", "UInt64"),
            ("ev_offset", "UInt64"),
            ("ev_result_filter", "String"),
        ]
        setting_vals = (
            *("throw" for _ in simulation_recordings.PROBE_OVERFLOW_SETTINGS),
            0,
            "{}",
            0,
            0,
            "",
        )
        if "AS ev_rows" in query:
            columns = [
                ("ev_project_id", "String"),
                ("ev_trace_id", "String"),
                ("ev_rows", "UInt64"),
                *setting_cols,
            ]
            return [(self.project, self.trace, 3, *setting_vals)], columns
        columns = [
            ("ev_project_id", "String"),
            ("ev_trace_id", "String"),
            ("evidence_rows", "UInt64"),
            ("evidence", "Array(String)"),
            *setting_cols,
        ]
        return [(self.project, self.trace, 0, [], *setting_vals)], columns


def _clause(statement):
    """The statement's text before its own ``SETTINGS`` clause, and the
    settings that clause names, as sent."""
    text, clause = statement.rsplit("\nSETTINGS ", 1)
    named = {}
    for part in clause.split(", "):
        name, value = part.split(" = ")
        named[name] = value.strip("'") if value.startswith("'") else int(value)
    return text, named


def test_each_statement_reaches_the_server_with_its_own_settings(monkeypatch):
    from django.conf import settings as django_settings

    from tracer.services.clickhouse.client import ClickHouseClient

    project, trace = _trace()
    driver = _Driver(project, trace)
    ceiling_ms = django_settings.CLICKHOUSE_REVIEWED_READ_TIMEOUT_CEILING_MS
    client = ClickHouseClient(
        host="trace-store.test",
        port=9000,
        user="reader",
        password="",
        database="tracer",
        server_enforced_readonly=False,
        read_timeout_ceiling_ms=ceiling_ms,
    )
    monkeypatch.setattr(client, "_get_client", lambda: driver)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
        lambda: client,
    )
    key = trace_evidence_key(project, trace)
    own = {
        "max_threads": 1,
        "max_bytes_to_read": simulation_recordings.EVIDENCE_MAX_BYTES_TO_READ,
        "max_memory_usage": simulation_recordings.EVIDENCE_MAX_MEMORY_USAGE,
        "max_result_bytes": simulation_recordings.EVIDENCE_MAX_RESULT_BYTES,
        "max_result_rows": 1,
        "read_overflow_mode": "throw",
        "read_overflow_mode_leaf": "throw",
        "result_overflow_mode": "throw",
        "timeout_overflow_mode": "throw",
        "timeout_overflow_mode_leaf": "throw",
        "final": 0,
        "allow_simdjson": 1,
        "short_circuit_function_evaluation": "force_enable",
    }

    evidence = read_trace_evidence(
        [key],
        execute=simulation_recordings.evidence_execute,
        deadline=ReadDeadline.start(WALL_MS),
    )
    # A probe with its own read cap, as the session list sends one.
    simulation_recordings.evidence_execute(
        probe_statement(),
        {"ev_projects": (project,), "ev_traces": (trace,), "ev_pairs": (key,)},
        simulation_recordings.probe_statement_settings(
            1, max_rows_to_read=simulation_recordings.EVIDENCE_PROBE_READ_ROWS
        ),
        WALL_MS,
    )

    assert evidence.elements == {key: ()}
    cap = simulation_recordings.EVIDENCE_CAP
    expected = [
        (probe_statement(), own),
        (evidence_statement(cap), own),
        (
            probe_statement(),
            {
                **own,
                "max_rows_to_read": simulation_recordings.EVIDENCE_PROBE_READ_ROWS,
            },
        ),
    ]
    assert len(driver.sent) == len(expected)
    for (query, params, sent_settings), (statement, settings) in zip(
        driver.sent, expected, strict=True
    ):
        text, named = _clause(query)
        # The statement as built, its keys still bound parameters, and every
        # setting of its own sent verbatim, the read cap included.
        assert text == statement
        assert "%(ev_pairs)s" in text
        assert key in params["ev_pairs"]
        assert named == settings
        # The guarded read's own protections still reach the server.
        assert sent_settings["readonly"] == 2
        assert 0 < sent_settings["max_execution_time"] <= WALL_MS / 1000


def _client_on(monkeypatch, driver, *, server_enforced_readonly):
    """The trace store's real client over ``driver``, with the server's own
    read-only mode kept or not."""
    from django.conf import settings as django_settings

    from tracer.services.clickhouse.client import ClickHouseClient

    client = ClickHouseClient(
        host="trace-store.test",
        port=9000,
        user="reader",
        password="",
        database="tracer",
        server_enforced_readonly=server_enforced_readonly,
        read_timeout_ceiling_ms=(
            django_settings.CLICKHOUSE_REVIEWED_READ_TIMEOUT_CEILING_MS
        ),
    )
    monkeypatch.setattr(client, "_get_client", lambda: driver)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
        lambda: client,
    )
    return client


def test_a_client_that_keeps_the_servers_read_only_mode_is_not_sent_evidence(
    monkeypatch,
):
    project, trace = _trace()
    driver = _Driver(project, trace)
    client = _client_on(monkeypatch, driver, server_enforced_readonly=True)
    assert client.server_enforced_readonly is True
    key = trace_evidence_key(project, trace)

    with pytest.raises(TraceEvidenceUnavailable):
        simulation_recordings.evidence_execute(
            probe_statement(),
            {"ev_projects": (project,), "ev_traces": (trace,), "ev_pairs": (key,)},
            simulation_recordings.evidence_statement_settings(1),
            WALL_MS,
        )
    with pytest.raises(TraceEvidenceUnavailable):
        read_trace_evidence(
            [key],
            execute=simulation_recordings.evidence_execute,
            deadline=ReadDeadline.start(WALL_MS),
        )

    assert driver.sent == []


@pytest.mark.django_db
def test_the_trace_row_list_serves_strict_on_a_client_with_server_read_only_mode(
    auth_client, observe_project, organization, workspace, monkeypatch
):
    from tracer.tests.test_recording_responses_tracer import (
        _linked_trace,
        _trace_list_response,
        _TraceStore,
    )
    from tracer.tests.test_simulation_call_recordings import _call_with_own_urls

    store = _TraceStore(monkeypatch)
    call = _call_with_own_urls(organization, workspace, "traces")
    _linked_trace(observe_project, store, "linked", call.id, "root")
    project, trace = _trace()
    driver = _Driver(project, trace)
    _client_on(monkeypatch, driver, server_enforced_readonly=True)

    response = _trace_list_response(auth_client, observe_project)

    assert response.status_code == 200, response.content
    assert "://" not in response.content.decode()
    assert response.json()["recordings_withheld"] is True
    assert response["X-FI-Recordings-Withheld"] == "true"
    assert driver.sent == []
    assert store.calls == []


def test_a_statement_with_settings_of_its_own_is_not_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
        lambda: sent.append("client"),
    )

    for statement, settings in (
        (f"{probe_statement()}\nSETTINGS max_threads = 8", {"max_threads": 1}),
        (probe_statement(), {"max_threads": 1, "readonly": 0}),
        (probe_statement(), {"max_threads": 1, "max_execution_time": 600}),
        (probe_statement(), {"max_threads": "1; DROP"}),
    ):
        with pytest.raises(ValueError):
            simulation_recordings.evidence_execute(statement, {}, settings, WALL_MS)

    assert sent == []


def test_unknown_organization_withholds_a_trace_with_any_evidence(store):
    project, trace = _trace()
    store.insert(
        project=project,
        trace=trace,
        strings={"raw_log": json.dumps({"id": PROVIDER})},
    )
    key = trace_evidence_key(project, trace)
    evidence = _read(store, [key])
    page_row = {"recording_url": RECORDING_URL}

    gate = TracePageRecordingGate(None, [page_row], [key], evidence=evidence)

    assert gate.withholds_trace(key)
    served = gate.payload({"attributes": dict(page_row)}, page_row, key)
    assert RECORDING_URL not in json.dumps(served)


def test_a_session_page_scope_reads_itself_under_the_callers_deadline():
    deadline = ReadDeadline.start(WALL_MS)
    asked: list = []
    answer = simulation_recordings.TraceEvidence(strict_sessions=frozenset({"s-1"}))

    def read_evidence(*, execute, deadline):
        asked.append((execute, deadline))
        return answer

    def execute(sql, params, settings, timeout_ms):
        raise AssertionError("a session scope reads with its own statements")

    scope = SimpleNamespace(read_evidence=read_evidence)

    assert read_trace_evidence(scope, execute=execute, deadline=deadline) is answer
    assert asked == [(execute, deadline)]


# --- What strict mode leaves as it is -----------------------------------------------


@pytest.mark.parametrize(
    ("value", "alike"),
    [
        ({"input": "plain text", "metadata": {"note": "kept", "turn": 2}}, True),
        ("plain text", True),
        ({"output": "heard https://recordings.example.test/a.wav"}, False),
        ({"metadata": {"page": "https://docs.example.test/page"}}, False),
        ({"recording_url": "https://recordings.example.test/a.wav"}, False),
        ({"recording_available": True}, False),
        ({"fi.attachment.0": "kept"}, False),
        ({"input": {"uri": "fi-attachment:abc"}}, False),
        ("see https://docs.example.test/page", False),
    ],
    ids=[
        "plain-payload",
        "plain-text",
        "url-in-text",
        "url-in-metadata",
        "recording-named-key",
        "recording-available",
        "attachment-key",
        "attachment-reference",
        "url-text",
    ],
)
def test_served_alike_in_strict_mode_is_strict_mode_leaving_a_value_unchanged(
    value, alike
):
    original = json.loads(json.dumps(value))

    assert simulation_recordings.served_alike_in_strict_mode(value) is alike
    # The value asked about is never changed.
    assert value == original
    # It agrees with strict mode itself.
    strict = (
        simulation_recordings.strict_mode_payload(json.loads(json.dumps(value)))
        if isinstance(value, dict)
        else simulation_recordings.strict_mode_value(value)
    )
    assert (strict == value) is alike


def test_a_value_too_deep_to_copy_needs_a_verdict():
    deep: dict = {"note": "plain"}
    for _ in range(5_000):
        deep = {"child": deep}

    assert simulation_recordings.served_alike_in_strict_mode({"input": deep}) is False
