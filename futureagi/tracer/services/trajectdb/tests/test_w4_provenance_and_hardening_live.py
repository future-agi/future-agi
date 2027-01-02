"""Recording provenance, trace erasure and the span insert guard on a real TrajectDB.

TrajectDB keeps one state of a span. A sender can first name a simulation call
whose recordings are withheld, then send the span again without the name and
with the recording's URL. The verdict must not change: what each state named is
in ``simulation_recording_provenance``, which nothing replaces.

    pytest --noconftest tracer/services/trajectdb/tests/test_w4_provenance_and_hardening_live.py

The server is started here on 127.0.0.1:14468 (``TRAJECTDB_W4PROV_PORT``) with
its data in /tmp/fagi-tdb-w4prov-test, or on a free port and in a directory
beside it when either is taken, and is killed with its data at the end. The
Postgres lookups of the gate are stubbed: which calls keep no recordings is
theirs to say, what a trace names is not.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from simulate.utils import recording_visibility
from tracer.services import simulation_recordings as recordings
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb import client as client_module
from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_builders import session_user_view_helpers as h
from tracer.services.trajectdb.query_builders.session_trace_evidence import (
    evidence_execute,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.trace_detail_reads import TraceDetailReadUnavailable
from tracer.services.trajectdb.writers import deletes
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, span_row
from tracer.services.trajectdb.writers.dimensions import CuratedEndUser, end_user_row
from tracer.services.trajectdb.writers.spans import write_spans

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_W4PROV_PORT", "14468"))
DATA = Path("/tmp/fagi-tdb-w4prov-test")
COLLECTOR = Path(__file__).resolve().parents[5] / "fi-collector"
TABLE = recordings.PROVENANCE_TABLE

T0 = datetime(2026, 12, 1, 10, tzinfo=UTC)
S = timedelta(seconds=1)
AUDIO = "https://storage.example.com/recordings/call.mp3"


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ws-w4prov/{name}"))


ORG, A, B = uid("org"), uid("project-a"), uid("project-b")
# A simulation call whose run keeps no recordings, and its id at the provider.
CALL, PROVIDER_CALL = uid("call"), "vapi-call-1"


# -- the server ------------------------------------------------------------------


def _taken(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _server():
    """``(client, database directory)`` of a TrajectDB of our own with the whole
    schema; only the process started here is killed."""
    if not BINARY:
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    beside = _taken(PORT) or DATA.exists()
    port = _free_port() if beside else PORT
    folder = (
        Path(tempfile.mkdtemp(prefix=f"{DATA.name}-", dir="/tmp")) if beside else DATA
    )
    folder.mkdir(exist_ok=True)
    url = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    log = folder / "server.log"
    process = None
    client = TrajectDbClient(url, timeout_seconds=20)
    try:
        with log.open("w") as output:
            process = subprocess.Popen(
                [BINARY, "serve", "--data", str(folder / "db")]
                + ["--bind", f"127.0.0.1:{port}"]
                + ["--health-bind", f"127.0.0.1:{_free_port()}"]
                + ["--max-query-memory-mb", "512"],
                stdout=output,
                stderr=subprocess.STDOUT,
                env=env,
            )
        for _ in range(400):
            if process.poll() is not None:
                pytest.fail(f"TrajectDB stopped: {log.read_text()[-2000:]}")
            try:
                client.select_one()
                break
            except TrajectDbError:
                time.sleep(0.05)
        else:
            pytest.fail("TrajectDB did not become ready")
        applied = SchemaApplier(TrajectDBHTTP(url)).apply()
        assert {item["status"] for item in applied} == {"applied"}
        yield client, folder / "db"
    finally:
        client.close()
        if process is not None:
            process.kill()
            process.wait(timeout=10)
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture(scope="module")
def tdb():
    with _server() as (client, _):
        yield client


@pytest.fixture(autouse=True)
def configured(request, monkeypatch):
    """Every role of the application's own client is the test server's."""
    if "tdb" in request.fixturenames:
        client = request.getfixturevalue("tdb")
        clients = dict.fromkeys(("app", "reader", "admin"), client)
        monkeypatch.setattr(client_module, "_clients", clients)
        monkeypatch.setattr(client_module, "_clients_pid", os.getpid())


@pytest.fixture(autouse=True)
def postgres(monkeypatch):
    """``CALL`` is a call of the organization whose run keeps no recordings."""

    def by_provider(ids, organization, memo):
        return {PROVIDER_CALL: {CALL}} if PROVIDER_CALL in ids else {}

    def urls(ids, organization, memo=None):
        return dict.fromkeys(ids, frozenset())

    stub = {
        "resolve_provider_call_ids": by_provider,
        "withheld_linked_call_ids": lambda ids, *_: {CALL} & set(ids),
        "linked_call_recording_urls": urls,
    }
    for name, function in stub.items():
        monkeypatch.setattr(recording_visibility, name, function)
    # A run a span names is not known to keep recordings.
    monkeypatch.setattr(recordings, "_look_up_runs", lambda *_: (set(), set()))


# -- helpers -----------------------------------------------------------------------


def span(trace: str, span_id: str = "s1", *, state: int = 0, **fields: Any) -> dict:
    """A stored span; a higher ``state`` is a later write of it."""
    return {
        **dict.fromkeys(SPAN_FIELDS),
        "project_id": A,
        "org_id": ORG,
        "trace_id": trace,
        "id": span_id,
        "name": "call",
        "observation_type": "conversation",
        "start_time": T0,
        "end_time": T0 + S,
        "latency_ms": 1000,
        "status": "OK",
        "created_at": T0,
        "updated_at": T0 + state * S,
        "trace_session_id": None,
        "trace_name": "chat",
        **fields,
    }


def named(client, trace: str, project: str = A) -> list[dict]:
    """The recorded names of a trace."""
    return client.query(
        f"SELECT * FROM {TABLE} WHERE project_id = {{project:String}}"
        " AND trace_id = {trace:String} ORDER BY span_id",
        {"project": project, "trace": trace},
    ).as_dicts()


def evidence(trace: str, project: str = A) -> recordings.TraceEvidence:
    return recordings.read_trace_evidence(
        [(project, trace)],
        execute=evidence_execute,
        deadline=ReadDeadline.start(20_000),
    )


def serve(trace: str, attributes: dict) -> dict:
    """What a list page serves of a span that holds ``AUDIO``."""
    key = (A, trace)
    gate = recordings.TracePageRecordingGate(
        ORG, [attributes], [key], evidence=evidence(trace), memo={}
    )
    payload = {"recording_url": AUDIO, "span_attributes": dict(attributes)}
    return gate.payload(payload, attributes, key)


# Each way a state of a span can name the call, or a run that is not known.
NAMES = {
    "link": {"span_attributes": {"fi.simulator.call_execution_id": CALL}},
    "other spelling": {"span_attributes": {"callExecutionId": CALL.upper()}},
    "nested link": {
        "span_attributes": {"fi": {"simulator": {"call_execution_id": CALL}}}
    },
    "provider call": {"span_attributes": {"raw_log": {"id": PROVIDER_CALL}}},
    "provider text": {
        "span_attributes": {"raw_log": json.dumps({"call_id": PROVIDER_CALL})}
    },
    "metadata": {"metadata": {"call_execution_id": CALL}},
    "metadata attribute": {
        "span_attributes": {"metadata": json.dumps({"call_execution_id": CALL})}
    },
    "eval attributes": {"eval_attributes": {"call_execution_id": CALL}},
    "origin mark": {
        "span_attributes": {
            "fi.simulation.origin": "simulate",
            "fi.simulation.run_id": uid("run"),
        }
    },
    "resource mark": {
        "resource_attributes": {
            "fi.simulation.origin": "simulate",
            "fi.simulation.run_test_id": uid("test"),
        }
    },
}


# -- the schema --------------------------------------------------------------------


def test_the_table_is_the_one_the_reader_reads(tdb):
    described = tdb.query(f"DESCRIBE TABLE {TABLE}").rows
    assert [(row[0], row[1]) for row in described] == [
        ("project_id", "String"),
        ("trace_id", "String"),
        ("span_id", "String"),
        ("call_links", "Array(String)"),
        ("provider_call_id", "String"),
        ("simulation_origin", "UInt8"),
        ("run_ids", "Array(String)"),
        ("run_test_ids", "Array(String)"),
    ]
    again = SchemaApplier(TrajectDBHTTP(tdb._base_url)).apply()
    assert {item["status"] for item in again} == {"skipped"}


# -- what is recorded ----------------------------------------------------------------


def _shared_cases() -> list[Any]:
    path = COLLECTOR / "exporter/trajectdbexporter/testdata/provenance_cases.json"
    return [pytest.param(c, id=c["name"]) for c in json.loads(path.read_text())]


@pytest.mark.parametrize("case", _shared_cases())
def test_the_backend_records_what_the_collector_does(case):
    """The collector's Go test reads the same cases."""
    one = span(
        uid("t"),
        span_attributes=case["attributes"],
        resource_attributes=case.get("resource"),
    )
    row = recordings.provenance_row(span_row(one, ingested_at_ns=1), one)
    if case["want"] is None:
        assert row is None
        return
    empty = {"call_links": [], "provider_call_id": "", "simulation_origin": 0}
    want = {**empty, "run_ids": [], "run_test_ids": [], **case["want"]}
    assert row == {"project_id": A, "trace_id": uid("t"), "span_id": "s1", **want}


def test_a_span_that_names_nothing_leaves_no_row(tdb):
    trace = uid("ordinary")
    plain = {"tier": "gold", "recording_url": AUDIO, "metadata": '{"a": 1}'}
    assert write_spans([span(trace, span_attributes=plain)]) == 1
    assert named(tdb, trace) == []
    assert evidence(trace).elements == {(A, trace): ()}
    assert serve(trace, plain)["recording_url"] == AUDIO


def test_rows_carry_the_trace_id_the_spans_do(tdb):
    trace = uid("spelling")
    sent = uuid.UUID(trace).hex.upper()
    write_spans([span(sent, span_attributes={"call_execution_id": CALL})])
    [row] = named(tdb, trace)
    assert row["call_links"] == [CALL]
    assert tdb.query(
        "SELECT count() FROM spans WHERE trace_id = {t:String}", {"t": trace}
    ).scalar() == 1  # fmt: skip


# -- the adversarial overwrite -----------------------------------------------------


@pytest.mark.parametrize("way", NAMES)
def test_dropping_the_name_does_not_free_the_recording(tdb, way):
    trace = uid(f"overwrite-{way}")
    kept = {"recording_url": AUDIO, "note": f"listen at {AUDIO}"}
    first = NAMES[way]
    attributes = {**first.get("span_attributes", {}), **kept}
    write_spans([span(trace, **{**first, "span_attributes": attributes})])
    assert AUDIO not in json.dumps(serve(trace, kept))

    write_spans([span(trace, state=1, span_attributes=kept)])
    # The stored span no longer says so: its attributes are the new ones only.
    [(keys, metadata, resource)] = tdb.query(
        "SELECT mapKeys(attributes), metadata, resource_attrs FROM spans"
        " WHERE project_id = {p:String} AND trace_id = {t:String}",
        {"p": A, "t": trace},
    ).rows
    assert {"recording_url", "note"} <= set(keys)
    text = json.dumps([keys, metadata, resource])
    assert not any(word in text for word in ("simulat", "xecution", "raw_log"))

    # Only the recorded state says so, on a page and on the trace's detail.
    assert len(named(tdb, trace)) == 1
    served = serve(trace, kept)
    assert not served["recording_url"]
    assert AUDIO not in json.dumps(served)
    detail = recordings.read_detail_trace_evidence(
        A, trace, unserved_rows=False, deadline=ReadDeadline.start(20_000)
    )
    gate = recordings.PageRecordingGate(ORG, [kept], span_evidence=detail.elements)
    assert any(map(gate.evidence_withholds, detail.elements))

    # Without that row the URL is out, so the row is what holds it back.
    tdb.command(f"DELETE FROM {TABLE} WHERE trace_id = {{t:String}}", {"t": trace})
    assert serve(trace, kept)["recording_url"] == AUDIO


def test_a_moved_or_cleared_span_keeps_its_names(tdb):
    """Neither erases a trace: what is written next may lack the name."""
    trace = uid("cleared")
    write_spans([span(trace, span_attributes={"call_execution_id": CALL})])
    deletes.delete_spans([(A, trace, "s1")])
    deletes.clear_traces(A, [trace])
    assert deletes.live_span_counts(A, [trace]) == {}
    kept = {"recording_url": AUDIO}
    write_spans([span(trace, "s2", state=1, span_attributes=kept)])
    assert not serve(trace, kept)["recording_url"]


# -- erasure -------------------------------------------------------------------------


def test_deleting_a_trace_purges_its_names(tdb):
    trace, other, unstored = uid("erased"), uid("stays"), uid("unstored")
    name = {"span_attributes": {"call_execution_id": CALL}}
    write_spans([span(trace, **name), span(trace, "s2", **name), span(other, **name)])
    # Another customer's trace of the same id is not this one's to erase.
    write_spans([span(trace, project_id=B, **name)])
    # Names whose span never arrived, as after an interrupted delete.
    tdb.insert_rows(TABLE, [{**named(tdb, trace)[0], "trace_id": unstored}])
    assert len(named(tdb, trace)) == 2

    # The id as a caller may spell it.
    assert deletes.delete_traces(A, [uuid.UUID(trace).hex, unstored]) == 2
    assert named(tdb, trace) == named(tdb, unstored) == []
    assert deletes.live_span_counts(A, [trace]) == {}
    assert len(named(tdb, trace, B)) == len(named(tdb, other)) == 1
    assert deletes.delete_traces(A, [trace]) == 0


# -- no answer is never "names nothing" ----------------------------------------------


def test_an_unreadable_or_missing_record_withholds():
    """In a server of its own: the table is replaced, then dropped."""
    with _server() as (client, _):
        clients = dict.fromkeys(("app", "reader", "admin"), client)
        with (
            mock.patch.object(client_module, "_clients", clients),
            mock.patch.object(client_module, "_clients_pid", os.getpid()),
        ):
            trace, later = uid("unreadable"), uid("later")
            kept = {"recording_url": AUDIO}
            write_spans([span(trace, span_attributes=kept)])
            client.command(f"DROP TABLE {TABLE}")

            with pytest.raises(recordings.TraceEvidenceUnavailable):
                evidence(trace)
            with pytest.raises(TraceDetailReadUnavailable):
                recordings.read_detail_trace_evidence(
                    A, trace, unserved_rows=False, deadline=ReadDeadline.start(20_000)
                )
            # A span whose name cannot be recorded is not stored either.
            name = {"call_execution_id": CALL}
            with pytest.raises(TrajectDbError):
                write_spans([span(later, span_attributes=name)])
            assert deletes.live_span_counts(A, [later]) == {}

            # A table without one of the columns answers it with NULL.
            for column in recordings._PROVENANCE_COLUMNS:
                columns = ", ".join(
                    f"{name} {'UInt8' if name == 'simulation_origin' else 'String' if name == 'provider_call_id' else 'Array(String)'}"
                    for name in recordings._PROVENANCE_COLUMNS
                    if name != column
                )
                client.command(
                    f"CREATE TABLE {TABLE} (project_id String, trace_id String,"
                    f" {columns}) ENGINE = MergeTree() ORDER BY (project_id, trace_id)"
                )
                client.insert_rows(TABLE, [{"project_id": A, "trace_id": trace}])
                assert evidence(trace).strict == {
                    (A, trace): recordings.STRICT_UNREADABLE
                }, column
                assert not serve(trace, kept)["recording_url"]
                client.command(f"DROP TABLE {TABLE}")


# -- the insert guard --------------------------------------------------------------


def test_no_insert_leaves_the_store_unreconciled():
    """``lww_unreconciled`` in the data directory is what makes every read slow."""
    with _server() as (client, database):
        marker = database / "lww_unreconciled"
        trace = uid("guard")
        full = span_row(span(trace), ingested_at_ns=1)

        def bare(span_id: str) -> dict:
            row = {**full, "span_id": span_id, "id": span_id}
            return {k: v for k, v in row.items() if k not in ("_version", "is_deleted")}

        def raw(row: dict) -> None:
            query = urllib.parse.urlencode(
                {"query": "INSERT INTO spans FORMAT JSONEachRow"}
            )
            body = json.dumps(row).encode()
            with urllib.request.urlopen(f"{client._base_url}/?{query}", body) as reply:
                assert reply.read().startswith(b"OK 1")

        def stored(span_id: str) -> list[tuple]:
            return client.query(
                "SELECT name, _version, is_deleted FROM spans WHERE span_id = {s:String}",
                {"s": span_id},
            ).rows

        client.insert_rows("spans", [full])
        before = time.time_ns()
        sent = bare("s2")
        client.insert_rows("spans", (row for row in [sent]))
        client.insert_rows("spans", [{**bare("s3"), "_version": None}])
        client.insert_rows("spans", [{**bare("s4"), "_version": 7}], check_columns=False)
        # The last write of a span without a version wins, as on the server.
        client.insert_rows("spans", [{**bare("s2"), "name": "again"}])
        assert "_version" not in sent and "is_deleted" not in sent
        [(name, version, deleted)] = stored("s2")
        assert (name, deleted) == ("again", 0)
        assert before < version <= time.time_ns()
        assert stored("s4") == [("call", 7, 0)]
        # What a caller gives is kept.
        client.insert_rows("spans", [{**full, "_version": 2**62, "is_deleted": 1}])
        assert stored("s1") == []
        assert not marker.exists()

        # Without the guard one such row is enough.
        raw(bare("s5"))
        assert marker.exists()


# -- sessions of a merged user -----------------------------------------------------


def test_sessions_are_found_by_the_name_of_a_merged_user(tdb):
    from tracer.views import trace_session

    old, new, stranger = uid("user-old"), uid("user-new"), uid("user-other")
    sessions = {uid("session-1"): old, uid("session-2"): new, uid("session-3"): stranger}
    project = uid("project-users")
    write_spans(
        [
            span(uid(f"trace-{s}"), project_id=project, trace_session_id=s, end_user_id=u)
            for s, u in sessions.items()
        ]
    )
    tdb.insert_rows(
        "end_user_id_remap",
        [{"old_id": old, "new_id": new, "project_id": project, "version": 1}],
    )
    # The merged user's row is under the new id; the list knows it by the old.
    tdb.insert_rows(
        "curated_end_users",
        [
            end_user_row(
                CuratedEndUser(project, one, ORG, name, "email", ""),
                version_ns=5,
                first_seen=T0,
            )
            for one, name in ((new, "alice"), (stranger, "bob"))
        ],
    )

    def found(name: str, op: str = "in", **scope: Any) -> set[str]:
        with mock.patch.object(trace_session, "EndUser"):
            ids, _ = trace_session._resolve_end_user_ids_for_user_id(
                name,
                org=SimpleNamespace(id=ORG),
                org_scope=scope.get("org_scope", False),
                project_id=project,
                deadline=scope.get("deadline"),
            )
        page = h.SessionPage(
            project_ids=[project],
            filters=[
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [T0 - S, T0 + 60 * S],
                    },
                },
                {
                    "column_id": "end_user_id",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": op,
                        "filter_value": ids,
                    },
                },
            ],
        )
        rows = h.read_rows(TrajectDbQueryService(tdb), page.page())
        return {row["session_id"] for row in rows}

    one, two, three = sessions
    assert found("alice") == {one, two}
    assert found("alice", org_scope=True, deadline=ReadDeadline.start(20_000)) == {one, two}  # fmt: skip
    assert found("alice", "not_in") == {three}
    assert found("bob") == {three}
    assert found("nobody") == set()


# -- the collector -----------------------------------------------------------------


@pytest.mark.skipif(shutil.which("go") is None, reason="needs the Go toolchain")
@pytest.mark.skipif(
    not BINARY, reason="no trajectdb binary: set TRAJECTDB_TEST_BINARY"
)
def test_the_collector_records_names_before_the_spans():
    """The collector's own tests of it, one of them against this binary, then
    its whole suite."""

    def go_test(*arguments: str, **env: str) -> str:
        ran = subprocess.run(
            ["go", "test", *arguments],
            cwd=COLLECTOR,
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            timeout=600,
        )
        assert ran.returncode == 0, ran.stdout[-4000:] + ran.stderr[-2000:]
        return ran.stdout

    packages = ["exporter/trajectdbexporter", "pkg/server", "cmd/fi-dead-letter-replay"]
    said = go_test(
        "-v",
        "-run",
        "Provenance|Names",
        *(f"./{package}" for package in packages),
        TRAJECTDB_TEST_BINARY=BINARY,
    )
    go_test("-p", "4", "./...")
    for name in (
        "TestProvenanceCases",
        "TestDrainRecordsNamesBeforeTheSpans",
        "TestNamesOutliveAnOverwriteLive",
        "TestRecordedNamesAreReplayed",
    ):
        assert f"--- PASS: {name}" in said, said[-4000:]
