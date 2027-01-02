"""Client, schema 003 and 004, retention, session columns and the public session
reads, on a real TrajectDB.

    pytest --noconftest tracer/services/trajectdb/tests/test_w5b_core_storage_erasure_live.py

The server runs with keys and project tokens, on 127.0.0.1:14487
(``TRAJECTDB_W5B_PORT``) or a free port when that one is taken. Its data is in a
directory of its own under /tmp and goes with it. Postgres is stubbed.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from django.conf import settings

from tfc.utils.trajectdb_auth import (
    OIDC_AUDIENCE,
    OIDC_ISSUER,
    SQL_WORKBENCH_ROLE,
    mint_project_token,
)
from tracer.services.derived_metrics.storage import extension_statements
from tracer.services.public_query import service as public
from tracer.services.public_query import session_traces
from tracer.services.trajectdb import client as client_module
from tracer.services.trajectdb import query_service, retention, span_reader
from tracer.services.trajectdb.apply_schema import (
    DEFAULT_SCHEMA_DIR,
    SchemaApplier,
    TrajectDBHTTP,
    split_statements,
)
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import (
    TrajectDbError,
    TrajectDbPermissionError,
    TrajectDbTimeoutError,
)
from tracer.services.trajectdb.query_builders.base import read_column, read_columns
from tracer.services.trajectdb.query_builders.filters import native_column
from tracer.services.trajectdb.query_builders.span_list import SpanListQueryBuilder
from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.trajectdb.writers import deletes
from tracer.services.trajectdb.writers.adapter import span_row

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_W5B_PORT", "14487"))
SECRET = "w5b-project-token-secret-0123456789abcdef"
ADMIN_KEY, APP_KEY = "admin-key-" + "0" * 24, "app-key-" + "0" * 24
START = datetime(2026, 12, 1, 10, tzinfo=UTC)
START_NS = int(START.timestamp()) * 10**9
SECOND = 10**9


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"w5b/{name}"))


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _port() -> int:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        taken = probe.connect_ex(("127.0.0.1", PORT)) == 0
    return _free_port() if taken else PORT


@pytest.fixture(scope="module")
def url():
    if not BINARY:
        pytest.skip("no trajectdb binary: set TRAJECTDB_BINARY")
    folder = Path(tempfile.mkdtemp(prefix="fagi-tdb-w5b-", dir="/tmp"))
    keys = folder / "keys"
    keys.write_text(f"admin:{ADMIN_KEY}\napp:{APP_KEY}\n")
    keys.chmod(0o600)
    port = _port()
    options = ["--api-keys-file", str(keys), "--oidc-hs256-secret", SECRET]
    for name, value in {
        "issuer": OIDC_ISSUER,
        "audience": OIDC_AUDIENCE,
        "allowed-algs": "HS256",
        "role-claim": "role",
        "tenant-claim": "project_id",
        "tenant-column": "project_id",
    }.items():
        options += [f"--oidc-{name}", value]
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    log = folder / "server.log"
    with log.open("w") as output:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(folder / "db")]
            + ["--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{_free_port()}"]
            + ["--max-query-memory-mb", "512", *options],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    address = f"http://127.0.0.1:{port}"
    probe = TrajectDbClient(address, credential=lambda: ADMIN_KEY)
    try:
        for _ in range(600):
            assert process.poll() is None, log.read_text()[-2000:]
            try:
                probe.select_one()
                break
            except TrajectDbError:
                time.sleep(0.1)
        else:
            pytest.fail("TrajectDB did not become ready")
        SchemaApplier(TrajectDBHTTP(address, api_key=ADMIN_KEY)).apply()
        yield address
    finally:
        probe.close()
        process.kill()
        process.wait(timeout=10)
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture(scope="module")
def db(url):
    client = TrajectDbClient(url, credential=lambda: ADMIN_KEY, timeout_seconds=30)
    client.command(f"CREATE ROLE {SQL_WORKBENCH_ROLE}")
    yield client
    client.close()


# -- P1-12: only committed derived metrics are shown --------------------------------


def _result(project: str, run: str, result: str, value: float) -> dict:
    return {
        "org_id": uid("org"),
        "workspace_id": uid("workspace"),
        "project_id": project,
        "metric_id": uid("metric"),
        "run_id": run,
        "result_id": result,
        "rollup": "overall",
        "window_start": "2026-12-01 00:00:00.000000",
        "window_end": "2026-12-02 00:00:00.000000",
        "as_of": "2026-12-02 00:00:00.000000",
        "status": "ok",
        "value": value,
    }


def _commit(project: str, run: str, result: str, version: int) -> dict:
    columns = ("org_id", "workspace_id", "project_id", "metric_id", "run_id")
    row = _result(project, run, result, 0.0)
    return {**{c: row[c] for c in columns}, "result_id": result, "version": version}


def _shown(db, project: str, **options) -> list[tuple]:
    return db.query(
        "SELECT run_id, result_id, value FROM derived_metrics "
        "WHERE project_id = {project:String} ORDER BY value",
        {"project": project},
        **options,
    ).rows


def test_an_attempt_is_shown_once_it_is_committed(db):
    mine, theirs = uid("metrics-mine"), uid("metrics-theirs")
    db.insert_rows(
        "derived_metric_results",
        [
            _result(mine, "run-1", "first", 1.0),
            _result(mine, "run-1", "second", 2.0),
            _result(mine, "run-2", "only", 3.0),
            _result(theirs, "run-1", "first", 4.0),
        ],
    )
    assert _shown(db, mine) == []

    db.insert_rows("derived_metric_commits", [_commit(mine, "run-1", "first", 1)])
    assert _shown(db, mine) == [("run-1", "first", 1.0)]
    # The commit of one project says nothing about the same run id in another.
    assert _shown(db, theirs) == []

    # A repeated run replaces its result; the old one is no longer shown.
    db.insert_rows("derived_metric_commits", [_commit(mine, "run-1", "second", 2)])
    assert _shown(db, mine) == [("run-1", "second", 2.0)]
    db.command("OPTIMIZE TABLE derived_metric_commits FINAL")
    assert _shown(db, mine) == [("run-1", "second", 2.0)]


def test_a_project_token_reads_the_join_but_no_view(url, db):
    """TrajectDB 1.14.2 refuses any view to a project token, whatever is granted
    and with or without the join. The view's own statement works under one."""
    mine, theirs = uid("token-mine"), uid("token-theirs")
    db.insert_rows(
        "derived_metric_results",
        [
            _result(project, "run", result, value)
            for project, base in ((mine, 0.0), (theirs, 10.0))
            for result, value in (("done", base + 1), ("abandoned", base + 2))
        ],
    )
    db.insert_rows(
        "derived_metric_commits",
        [_commit(project, "run", "done", 1) for project in (mine, theirs)],
    )
    db.command(
        "CREATE VIEW IF NOT EXISTS w5b_plain_view AS "
        "SELECT r.* FROM derived_metric_results AS r"
    )
    views = ("derived_metrics", "w5b_plain_view")
    for table in (*views, "derived_metric_results", "derived_metric_commits"):
        db.command(f"GRANT SELECT ON {table} TO {SQL_WORKBENCH_ROLE}")
    reader = TrajectDbClient(url, read_only=True, require_auth_token=True)
    token = mint_project_token(mine, secret=SECRET)
    for view in views:
        with pytest.raises(TrajectDbPermissionError):
            reader.query(f"SELECT value FROM {view}", auth_token=token)

    (statement,) = [
        text
        for text in split_statements((DEFAULT_SCHEMA_DIR / "004_derived_metrics.sql").read_text())
        if "VIEW derived_metrics AS" in text
    ]
    select = statement.split("VIEW derived_metrics AS", 1)[1]
    rows = reader.query(select, auth_token=token).as_dicts()
    assert [(r["project_id"], r["result_id"], r["value"]) for r in rows] == [
        (mine, "done", 1.0)
    ]


def test_the_view_has_the_columns_added_after_it(db):
    """``schema_install`` adds columns once 004 has made the view."""
    for statement in extension_statements():
        db.command(statement)
    project = uid("metrics-extended")
    row = {**_result(project, "run", "done", 1.0), "metric_version": 7}
    db.insert_rows("derived_metric_results", [row])
    db.insert_rows("derived_metric_commits", [_commit(project, "run", "done", 1)])
    found = db.query(
        "SELECT metric_version, value FROM derived_metrics WHERE project_id = {p:String}",
        {"p": project},
    )
    assert found.rows == [(7, 1.0)]


def test_applying_004_again_replaces_a_view_without_the_join(url, db):
    project = uid("metrics-old-view")
    db.insert_rows("derived_metric_results", [_result(project, "run", "x", 1.0)])
    db.command(
        "CREATE OR REPLACE VIEW derived_metrics AS "
        "SELECT r.* FROM derived_metric_results AS r"
    )
    assert _shown(db, project) == [("run", "x", 1.0)]
    # As the schema runner records a file that has changed since.
    db.insert_rows(
        "fi_schema_migrations",
        [{"filename": "004_derived_metrics.sql", "checksum": "older"}],
    )
    applied = SchemaApplier(TrajectDBHTTP(url, api_key=ADMIN_KEY)).apply(
        selected=["004_derived_metrics.sql"], force=True
    )
    assert [item["status"] for item in applied] == ["applied"]
    assert _shown(db, project) == []


# -- P2-2: the session and the user of a collector span --------------------------------


def _collector_span(project: str, trace: str, span: str, **fields) -> dict:
    """The row of the collector: it does not repeat its columns as attributes."""
    return {
        "project_id": project,
        "trace_id": trace,
        "span_id": span,
        "name": span,
        "start_ns": START_NS,
        "end_ns": START_NS + SECOND,
        "is_deleted": 0,
        "_version": 1,
        **fields,
    }


@pytest.fixture(scope="module")
def identities(db):
    project = uid("identities")
    session, user = uid("identity-session"), uid("identity-user")
    held = {"trace_session_id": session, "end_user_id": user}
    from_python = span_row(
        {
            "id": "python",
            "trace_id": uid("identity-python"),
            "project_id": project,
            "name": "python",
            "start_time": START,
            "end_time": START + timedelta(seconds=1),
            **held,
        },
        ingested_at_ns=1,
    )
    db.insert_rows(
        "spans",
        [
            _collector_span(project, uid("identity-collector"), "collector", **held),
            from_python,
            _collector_span(project, uid("identity-none"), "neither"),
        ],
    )
    return SimpleNamespace(project=project, session=session, user=user)


def test_a_session_and_a_user_are_read_from_the_built_in_columns(db, identities):
    assert read_column("trace_session_id") == "session_id"
    assert read_column("end_user_id", "s.") == "s.user_id"
    assert read_column("observation_type") == "attributes['observation_type']"
    assert read_column("name") == "name"
    assert read_columns("name, trace_session_id, release") == (
        "name, session_id AS trace_session_id, attributes['release'] AS release"
    )
    rows = db.query(
        f"SELECT {read_columns('span_id, trace_session_id, end_user_id')} FROM spans "
        "WHERE project_id = {p:String} AND trace_session_id != '' ORDER BY span_id",
        {"p": identities.project},
    ).rows
    assert rows == [
        ("collector", identities.session, identities.user),
        ("python", identities.session, identities.user),
    ]
    # What was read before: nothing for the collector's span.
    old = db.query(
        "SELECT attributes['trace_session_id'] FROM spans "
        "WHERE project_id = {p:String} AND span_id = 'collector'",
        {"p": identities.project},
    ).rows
    assert old == [(None,)]


@pytest.mark.parametrize("column", ["trace_session_id", "end_user_id"])
def test_the_filter_and_the_lists_find_a_collector_span(db, identities, column):
    asked = identities.session if column == "trace_session_id" else identities.user
    counted = db.query(
        f"SELECT count() FROM spans WHERE project_id = {{p:String}} "
        f"AND {native_column(column)} = {{asked:String}}",
        {"p": identities.project, "asked": asked},
    ).scalar()
    assert counted == 2
    leaf = {
        "column_id": column,
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": asked,
        },
    }
    window = {
        "column_id": "start_time",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"],
        },
    }
    for builder in (SpanListQueryBuilder, TraceListQueryBuilder):
        sql, params = builder(identities.project, filters=[window, leaf]).build()
        rows = db.query(sql, params).as_dicts()
        assert {row["id"] for row in rows} == {"collector", "python"}
        assert {row["trace_session_id"] for row in rows} == {identities.session}


# -- P2-3: a timed-out query stops on the server ----------------------------------------

_SLOW_ROWS = 20_000


@pytest.fixture(scope="module")
def slow(db):
    db.command(
        "CREATE TABLE IF NOT EXISTS w5b_slow (id UInt64, project_id String) "
        "ENGINE = MergeTree() ORDER BY id"
    )
    db.insert_rows(
        "w5b_slow", ({"id": n, "project_id": uid("slow")} for n in range(_SLOW_ROWS))
    )
    db.command(f"GRANT SELECT ON w5b_slow TO {SQL_WORKBENCH_ROLE}")
    db.command("GRANT SELECT ON w5b_slow TO app")
    divisors = iter(range(7, 1000))

    def statement() -> tuple[str, str]:
        """A read of many seconds, and the text that finds it in the server."""
        marker = f"x % {next(divisors)} = 3"
        return (
            f"SELECT sum(length(arrayFilter(x -> {marker}, range(20000)))) "
            "FROM w5b_slow",
            marker,
        )

    return statement


def _running(db, marker: str) -> list[tuple]:
    rows = db.query(
        "SELECT query_id, query FROM system.processes", cancellable=False
    ).rows
    return [row for row in rows if marker in row[1]]


@pytest.fixture
def one_key(url, monkeypatch):
    """``get_trajectdb_client`` with ``TRAJECTDB_API_KEY`` as the only key."""

    def configured(key: str):
        config = dict(settings.TRAJECTDB)
        for role in ("", "READER_", "ADMIN_"):
            config[f"TRAJECTDB_{role}API_KEY"] = ""
            config[f"TRAJECTDB_{role}API_KEY_FILE"] = ""
        config |= {
            "TRAJECTDB_URL": url,
            "TRAJECTDB_DATABASE": "default",
            "TRAJECTDB_CA_CERT": "",
            "TRAJECTDB_API_KEY": key,
        }
        monkeypatch.setattr(settings, "TRAJECTDB", config)
        client_module.close_trajectdb_clients()
        return client_module.get_trajectdb_client

    yield configured
    client_module.close_trajectdb_clients()


@pytest.mark.parametrize("role", ["app", "reader", "sql_workbench"])
def test_with_one_key_a_timed_out_query_is_killed(db, slow, one_key, role):
    client = one_key(ADMIN_KEY)(role)
    options = {}
    if role == "sql_workbench":
        options["auth_token"] = mint_project_token(uid("slow"), secret=SECRET)
    sql, marker = slow()
    with pytest.raises(TrajectDbTimeoutError):
        client.query(sql, timeout_seconds=0.7, **options)
    gave_up = time.monotonic()
    while _running(db, marker) and time.monotonic() - gave_up < 4:
        time.sleep(0.05)
    assert _running(db, marker) == []


def test_a_key_that_may_not_kill_is_asked_once(db, slow, one_key):
    client = one_key(APP_KEY)("app")
    sql, marker = slow()
    try:
        assert client._can_kill()
        with pytest.raises(TrajectDbTimeoutError):
            client.query(sql, timeout_seconds=0.7)
        waited = time.monotonic()
        while client._can_kill() and time.monotonic() - waited < 5:
            time.sleep(0.05)
        assert not client._can_kill()
        # Why the kill matters: the server goes on without anybody waiting.
        assert _running(db, marker)
    finally:
        for server_id, _ in _running(db, marker):
            db._run_atql(f"KILL QUERY WHERE query_id = '{server_id}'", read=False)
    # Reads go on, without the comment that keeps them out of the result cache.
    assert client.query("SELECT count() FROM w5b_slow").scalar() == _SLOW_ROWS
    client._kill_refused_until = 0.0
    assert client._can_kill()


# -- P2-5: the observed catalog does not grow with every sighting -------------------------

_KEY = {
    "organization_id": uid("org"),
    "workspace_id": uid("workspace"),
    "project_id": uid("observed"),
    "source_kind": "custom_attribute",
    "attribute_key": "team",
    "attribute_type": "string",
}


def _seen(day: int) -> dict:
    moment = f"2026-12-{day:02d} 00:00:00.000000"
    return {"first_seen": moment, "last_seen": moment}


@pytest.mark.parametrize("table", ["keys", "values"])
def test_a_key_or_value_seen_again_keeps_one_row(db, table):
    name = f"fi_observed_attribute_{table}"
    engine = db.query(
        "SELECT engine FROM system.tables WHERE name = {name:String}", {"name": name}
    ).scalar()
    assert engine == "ReplacingMergeTree"

    def row(value: str, day: int) -> dict:
        shared = {**_KEY, **_seen(day)}
        if table == "keys":
            return {**shared, "attribute_key": value, "key_folded": value}
        return {
            **shared,
            "value_fingerprint": f"print-{value}",
            "value_json": f'"{value}"',
            "value_search_text_folded": value,
        }

    # In several inserts, and an old sighting that arrives last.
    for day in (3, 5, 4, 2):
        db.insert_rows(name, [row("core", day), row("edge", day)])
    db.insert_rows(name, [row("once", 1)])
    own = f"FROM {name} WHERE project_id = {{p:String}}"
    params = {"p": _KEY["project_id"]}
    named = "attribute_key" if table == "keys" else "value_search_text_folded"

    def stored() -> list[tuple]:
        return db.query(
            f"SELECT {named}, formatDateTime(last_seen, '%d') {own} ORDER BY {named}",
            params,
        ).rows

    expected = [("core", "05"), ("edge", "05"), ("once", "01")]
    assert stored() == expected
    db.command(f"OPTIMIZE TABLE {name} FINAL")
    assert stored() == expected
    on_disk = db.query(
        "SELECT sum(rows) FROM system.parts WHERE table = {name:String}", {"name": name}
    ).scalar()
    assert on_disk == 3


# -- P2-8: a merged session is read and erased whole ------------------------------------

CHAT, NEIGHBOUR = uid("project-chat"), uid("project-neighbour")
_OLD = sorted([uid("old-a"), uid("old-b")])
KEPT, OTHER_OLD, NEW = _OLD[0], _OLD[1], uid("new")
ALONE = uid("alone")
MERGED = (KEPT, OTHER_OLD, NEW)
T_KEPT, T_OTHER, T_NEW, T_BOTH, T_ALONE, T_THEIRS = (
    uid(f"chat-trace-{n}") for n in range(6)
)


@pytest.fixture
def chat(db, monkeypatch):
    """Four traces of one session, under the three ids it was merged from; one
    of them has spans under two. Every reader uses this server, and Postgres has
    one more trace, under the id nobody asks for."""

    def one(trace: str, span: str, at: int, session: str, **fields) -> dict:
        return _collector_span(
            fields.pop("project_id", CHAT),
            trace,
            span,
            trace_session_id=session,
            start_ns=START_NS + at * SECOND,
            end_ns=START_NS + (at + 1) * SECOND,
            _version=time.time_ns(),
            **fields,
        )

    db.insert_rows(
        "spans",
        [
            one(T_KEPT, "kept", 0, KEPT, cost_usd=0.1, input_tokens=1),
            one(T_OTHER, "other", 10, OTHER_OLD, cost_usd=0.2, status="ERROR"),
            one(T_NEW, "new", 20, NEW, cost_usd=0.3),
            one(T_BOTH, "both-1", 30, KEPT),
            one(T_BOTH, "both-2", 31, NEW, parent_span_id="both-1"),
            one(T_ALONE, "alone", 40, ALONE, cost_usd=5.0),
            one(T_THEIRS, "theirs", 0, OTHER_OLD, project_id=NEIGHBOUR),
        ],
    )
    db.insert_rows(
        "trace_session_id_remap",
        [
            {"old_id": old, "new_id": NEW, "project_id": CHAT, "version": 1}
            for old in (KEPT, OTHER_OLD)
        ],
    )
    for module in (client_module, query_service, span_reader):
        monkeypatch.setattr(module, "get_trajectdb_client", lambda role="app": db)

    asked: list[dict] = []

    def rows(**conditions):
        asked.append(conditions)
        held = {uid("pg-trace"): OTHER_OLD, uid("pg-alone"): ALONE}
        ids = [t for t, s in held.items() if s in conditions["session_id__in"]]
        return SimpleNamespace(values_list=lambda *_, **__: ids)

    monkeypatch.setattr(
        session_traces,
        "Trace",
        SimpleNamespace(no_workspace_objects=SimpleNamespace(filter=rows)),
    )
    request = SimpleNamespace(
        organization=SimpleNamespace(id=uid("org"), pk=uid("org")),
        workspace=SimpleNamespace(id=uid("ws"), pk=uid("ws")),
        user=SimpleNamespace(id=1, pk=1, is_authenticated=True),
        org_api_key=None,
    )
    project = SimpleNamespace(id=CHAT, pk=CHAT, organization_id=uid("org"))

    def page(resource, expression=None, **options):
        return public.list_resource(
            request,
            project,
            resource,
            filter_expression=expression,
            start_time=START - timedelta(days=1),
            end_time=START + timedelta(days=1),
            **options,
        )

    return SimpleNamespace(
        page=page,
        get=lambda session: public.get_resource(project, "threads", session),
        project=project,
        asked=asked,
    )


@pytest.mark.parametrize("session", MERGED)
def test_a_merged_thread_is_read_by_any_of_its_ids(chat, session):
    thread = chat.get(session)
    assert thread["id"] == session
    assert (thread["trace_count"], thread["run_count"]) == (4, 5)
    assert (thread["error_count"], thread["cost"]) == (1, 0.6)
    assert thread["latency_ms"] == 32_000


def test_an_unmerged_and_an_unknown_thread(chat):
    alone = chat.get(ALONE)
    assert (alone["trace_count"], alone["cost"]) == (1, 5.0)
    assert chat.get(uid("nobody")) is None


def test_the_thread_list_has_a_merged_session_once(chat):
    page = chat.page("threads")
    assert [(t["id"], t["trace_count"]) for t in page.data] == [(ALONE, 1), (KEPT, 4)]
    first = chat.page("threads", limit=1)
    assert [t["id"] for t in first.data] == [ALONE] and first.has_more
    rest = chat.page("threads", limit=1, cursor=first.next_cursor)
    assert [t["id"] for t in rest.data] == [KEPT] and not rest.has_more


@pytest.mark.parametrize("session", MERGED)
def test_a_session_filter_covers_every_merged_id(chat, session):
    runs = {r["id"] for r in chat.page("runs", f'eq(session_id, "{session}")').data}
    assert runs == {"kept", "other", "new", "both-1", "both-2"}
    traces = chat.page("traces", f'eq(session_id, "{session}")').data
    assert {t["id"] for t in traces} == {T_KEPT, T_OTHER, T_NEW, T_BOTH}
    threads = chat.page("threads", f'eq(session_id, "{session}")').data
    assert [(t["id"], t["trace_count"]) for t in threads] == [(KEPT, 4)]
    others = chat.page("runs", f'neq(session_id, "{session}")').data
    assert {r["id"] for r in others} == {"alone"}


@pytest.mark.parametrize("session", MERGED)
def test_deleting_a_merged_session_leaves_none_of_its_traces(db, chat, session):
    whole = sorted([T_KEPT, T_OTHER, T_NEW, T_BOTH])
    assert session_traces.merged_session_ids(session.upper()) == sorted(MERGED)
    assert session_traces.stored_session_trace_ids(CHAT, session, 100) == whole
    found = session_traces.live_session_trace_ids(chat.project, session, 100)
    # Postgres is asked for every id as well.
    assert found == sorted([*whole, uid("pg-trace")])
    assert chat.asked[-1] == {
        "project": chat.project,
        "session_id__in": sorted(MERGED),
        "deleted": False,
    }
    assert len(session_traces.live_session_trace_ids(chat.project, session, 2)) == 2

    deletes.delete_traces(CHAT, found, client=db)
    left = db.query(
        "SELECT project_id, trace_id FROM spans "
        "WHERE project_id IN {projects:Array(String)} ORDER BY project_id",
        {"projects": [CHAT, NEIGHBOUR]},
    ).rows
    assert sorted(left) == sorted([(CHAT, T_ALONE), (NEIGHBOUR, T_THEIRS)])
    assert all(chat.get(one) is None for one in MERGED)
    assert session_traces.stored_session_trace_ids(CHAT, session, 100) == []


def test_an_unread_merge_table_is_not_taken_for_an_unmerged_session(chat, monkeypatch):
    monkeypatch.setattr(session_traces, "SESSION_REMAP", "no_such_remap_table")
    with pytest.raises(TrajectDbError):
        session_traces.live_session_trace_ids(chat.project, KEPT, 100)
    assert chat.asked == []


def test_a_session_is_never_widened_to_the_spans_without_one(db, chat):
    session, nil = uid("merged-with-nil"), str(uuid.UUID(int=0))
    db.insert_rows(
        "trace_session_id_remap",
        [
            {"old_id": session, "new_id": nil, "project_id": CHAT, "version": 1},
            {"old_id": uid("nil-too"), "new_id": nil, "project_id": CHAT, "version": 1},
        ],
    )
    assert session_traces.merged_session_ids(session) == sorted(
        [session, uid("nil-too")]
    )


# -- P2-11: a tombstone has the form the collector looks for -----------------------------

# ``deletedTracesQuery`` of fi-collector/pkg/tdbwriter/deleted_traces.go.
COLLECTOR_SQL = (
    "SELECT DISTINCT trace_id FROM deleted_traces"
    " WHERE project_id = {project_id:String} AND trace_id IN {trace_ids:Array(String)}"
)
_FORMS = {
    "dashed": str,
    "32 digits": lambda value: value.replace("-", ""),
    "upper case": str.upper,
    "32 upper case": lambda value: value.replace("-", "").upper(),
    "braces and spaces": lambda value: f" {{{value}}} ",
}


@pytest.mark.parametrize("form", _FORMS)
def test_the_collector_finds_what_retention_removed(url, db, form):
    project, trace = uid(f"retention-{form}"), uid(f"retention-trace-{form}")
    db.insert_rows("spans", [_collector_span(project, trace, "root")])
    typed = _FORMS[form]
    http = TrajectDBHTTP(url, api_key=ADMIN_KEY)
    item = retention.RetentionItem(typed(project), typed(trace))
    result = retention.run_retention(http, [item], dry_run=False, cleanup_tables=())
    assert (result.purged, result.tombstones) == (1, 1)
    held = db.query(COLLECTOR_SQL, {"project_id": project, "trace_ids": [trace]})
    assert held.rows == [(trace,)]
    assert deletes.live_span_counts(project, [trace], client=db) == {}
    assert deletes.tombstoned_traces([(project, trace)], client=db) == {(project, trace)}


def test_a_tombstone_written_alone_has_that_form_too(url, db):
    http = TrajectDBHTTP(url, api_key=ADMIN_KEY)
    project, trace = uid("tombstone-alone"), uid("tombstone-alone-trace")
    items = [
        retention.RetentionItem(project, uuid.UUID(trace).hex),
        # An id that is no UUID is stored by the writers as it was sent.
        retention.RetentionItem(project, "Call-17"),
    ]
    assert retention.append_tombstones(http, items) == 2
    asked = {"project_id": project, "trace_ids": [trace, "Call-17"]}
    assert sorted(db.query(COLLECTOR_SQL, asked).rows) == sorted(
        [(trace,), ("Call-17",)]
    )


@pytest.mark.parametrize(
    ("project", "trace"),
    [
        ("", "t"),
        ("  ", "t"),
        ("p", ""),
        ("p", " "),
        ("p", "0" * 32),
        ("p", f"{{{uuid.UUID(int=0)}}}"),
    ],
)
def test_an_unusable_id_is_refused_before_anything_is_written(project, trace):
    nowhere = SimpleNamespace(execute=lambda sql: pytest.fail(f"sent {sql}"))
    item = retention.RetentionItem(project, trace)
    with pytest.raises(ValueError, match="_id"):
        retention.run_retention(nowhere, [item], dry_run=False)
    with pytest.raises(ValueError, match="_id"):
        retention.append_tombstones(nowhere, [item])
