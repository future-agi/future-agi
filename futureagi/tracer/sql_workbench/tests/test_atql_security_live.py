"""What one tenant can reach through SQL Workbench, on a real server.

The server runs as production does: a project token limits a request to one
project, and the role keys do not. Two projects store spans, one trace id is
used by both, and every name says whose span it is. So a foreign name anywhere
in a payload is a leak.
"""

from __future__ import annotations

import json
import re
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tfc.utils.trajectdb_auth import mint_project_token
from tracer.services.trajectdb.client import close_trajectdb_clients
from tracer.services.trajectdb.errors import TrajectDbQueryError
from tracer.services.trajectdb.query_builders.tests.live_server import trajectdb
from tracer.sql_workbench.atql_compiler import (
    compile_atql,
    compile_tier1,
    preflight_ownership,
)
from tracer.sql_workbench.catalog import COLUMNS, Scope, sources
from tracer.sql_workbench.compiler import UnsafeQuery, compile_query
from tracer.sql_workbench.examples import ATQL_EXAMPLES, EXAMPLES
from tracer.sql_workbench.provision import direct_access_ddl
from tracer.sql_workbench.tests.test_compiler import FUNCTION_PROBES

SECRET = "s" * 40
KEYS = {role: f"{role}-key-{'0' * 24}" for role in ("admin", "app", "reader")}
START = datetime(2026, 12, 1, 1, tzinfo=UTC)
START_NS = int(START.timestamp()) * 10**9
ORG = uuid.uuid4()
MINE, THEIRS = uuid.uuid4(), uuid.uuid4()
OWN, SHARED, FOREIGN = (str(uuid.uuid4()) for _ in range(3))
OWN_CALL, SHARED_CALL, FOREIGN_CALL, SILENT = (str(uuid.uuid4()) for _ in range(4))
OWN_NAMES = {"mine-1", "mine-2", "mine-3"}
CONFIG = uuid.uuid4()  # one id that both projects' results name


def scope(project=MINE) -> Scope:
    hour = timedelta(hours=1)
    return Scope(ORG, uuid.uuid4(), project, START - hour, START + hour, (CONFIG,))


def server_options(tmp_path_factory) -> list[str]:
    """Role keys and project tokens, as in production."""
    keys = tmp_path_factory.mktemp("sql-keys") / "keys"
    keys.write_text("".join(f"{role}:{key}\n" for role, key in KEYS.items()))
    keys.chmod(0o600)
    options = ["--api-keys-file", str(keys), "--oidc-hs256-secret", SECRET]
    for name, value in {
        "issuer": "futureagi",
        "audience": "trajectdb-sqlbench",
        "allowed-algs": "HS256",
        "role-claim": "role",
        "tenant-claim": "project_id",
        "tenant-column": "project_id",
    }.items():
        options += [f"--oidc-{name}", value]
    return options


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with trajectdb(
        "sql-tenants", *server_options(tmp_path_factory), api_key=KEYS["admin"]
    ) as admin:
        _store(admin)
        yield admin


def _span(project, trace, number, session) -> dict:
    owner = "mine" if project == MINE else "theirs"
    return {
        "project_id": str(project),
        "org_id": str(ORG),
        "trace_id": trace,
        "span_id": f"{owner}-{number}",
        "name": f"{owner}-{number}",
        "observation_type": "llm",
        "provider": f"{owner}-provider-{number % 2}",
        "start_ns": START_NS + number,
        "end_ns": START_NS + number + number * 10**6,
        "trace_session_id": session,
        "end_user_id": f"{owner}-user",
        "input_tokens": number,  # the store sums total_tokens itself
        "attributes": {"locale": f"{owner}-locale"},
        "is_deleted": 0,
        "_version": 1,
    }


def _session(project, call, deleted=0) -> dict:
    return {
        "project_id": str(project),
        "org_id": str(ORG),
        "trace_session_id": call,
        "first_seen": "2026-12-01 01:00:00.000000",
        "version": 1,
        "is_deleted": deleted,
    }


def _store(admin) -> None:
    admin.insert_rows(
        "spans",
        [
            _span(MINE, OWN, 1, OWN_CALL),
            _span(MINE, OWN, 2, OWN_CALL),
            _span(MINE, SHARED, 3, SHARED_CALL),
            # The same trace id, as another sender spelled it.
            _span(THEIRS, SHARED.replace("-", ""), 4, SHARED_CALL),
            _span(THEIRS, FOREIGN, 5, FOREIGN_CALL),
        ],
    )
    admin.insert_rows(
        "curated_trace_sessions",
        [
            _session(MINE, OWN_CALL),
            _session(MINE, SHARED_CALL),
            _session(THEIRS, SHARED_CALL),
            _session(THEIRS, FOREIGN_CALL),
            _session(MINE, SILENT),
            _session(MINE, "deleted-session", 1),
        ],
    )
    at = "2026-12-01 01:00:00.000000"
    owned = [(MINE, "mine", OWN, 1), (THEIRS, "theirs", FOREIGN, 5)]
    admin.insert_rows(
        "curated_end_users",
        [
            {
                "project_id": str(project),
                "org_id": str(ORG),
                "end_user_id": f"{owner}-user",
                "user_id": f"{owner}@example.com",
                "first_seen": at,
                "version": 1,
            }
            for project, owner, _, _ in owned
        ],
    )
    admin.insert_rows(
        "scores",
        [
            {
                "project_id": str(project),
                "org_id": str(ORG),
                "score_id": f"{owner}-score",
                "trace_id": trace,
                "span_id": f"{owner}-{number}",
                "name": "quality",
                "value_cat": f"{owner}-good",
                "created_ns": START_NS,
            }
            for project, owner, trace, number in owned
        ],
    )
    admin.insert_rows(
        "tracer_eval_logger_v2",
        [
            {
                "id": f"{owner}-{target}-eval",
                "project_id": str(project),
                "org_id": str(ORG),
                "trace_id": trace,
                "observation_span_id": f"{owner}-{number}" if target == "span" else "",
                "custom_eval_config_id": str(CONFIG),
                "target_type": target,
                "created_at": at,
                "_version": 1,
            }
            for project, owner, trace, number in owned
            for target in ("span", "trace")
        ],
    )
    calls = {OWN_CALL: OWN, SHARED_CALL: SHARED, FOREIGN_CALL: FOREIGN}
    for call, trace in calls.items():
        body = {"session_id": call, "trace_id": trace}
        turn = {"turn_index": 1, "speaker": "user"}
        for path, more in (("sessions", {}), ("turns", turn)):
            request = urllib.request.Request(
                f"{admin._base_url}/api/v1/voice/{path}",
                json.dumps({**body, **more}).encode(),
                {
                    "Authorization": f"Bearer {KEYS['admin']}",
                    "Content-Type": "application/json",
                },
            )
            assert urllib.request.urlopen(request, timeout=10).status == 201


@pytest.fixture
def workbench(server, monkeypatch):
    """``run(text)`` as ``tasks.execute_sql`` runs an ATQL job."""
    from django.conf import settings

    from tracer.sql_workbench import runner

    def configure(**keys):
        close_trajectdb_clients()
        config = {
            **settings.TRAJECTDB,
            "TRAJECTDB_URL": server._base_url,
            "TRAJECTDB_DATABASE": "default",
            "TRAJECTDB_OIDC_HS256_SECRET": SECRET,
            "TRAJECTDB_CA_CERT": "",
            "TRAJECTDB_API_KEY_FILE": "",
            "TRAJECTDB_READER_API_KEY_FILE": "",
            "TRAJECTDB_ADMIN_API_KEY_FILE": "",
            "TRAJECTDB_API_KEY": KEYS["app"],
            "TRAJECTDB_READER_API_KEY": KEYS["reader"],
            "TRAJECTDB_ADMIN_API_KEY": KEYS["admin"],
            **keys,
        }
        monkeypatch.setattr(settings, "TRAJECTDB", config)

    def run(text, project=MINE, preflight=True):
        compiled = compile_atql(text, scope(project))
        if compiled.tier == 2 and preflight:
            preflight_ownership(
                runner.get_trajectdb_client("sql_workbench"),
                compiled,
                scope(project),
                runner.project_token(project),
            )
        return runner.run(
            compiled.statement,
            uuid.uuid4().hex,
            lambda: False,
            project_id=project,
            dialect="atql",
            tier=compiled.tier,
        )

    configure()
    yield SimpleNamespace(run=run, configure=configure, runner=runner)
    close_trajectdb_clients()


# -- the two diagnostics a tenant token cannot run ------------------------------


def test_the_server_refuses_the_diagnostics_to_every_key_but_admin(server):
    """Why the runner cannot use the project token, the reader or the app key."""
    token = mint_project_token(MINE, secret=SECRET)
    for command in (f"SHOW TREE '{OWN}'", f"ANALYZE VOICE '{OWN_CALL}'"):
        for credential in (token, KEYS["reader"], KEYS["app"]):
            with pytest.raises(Exception) as refused:
                server.atql(command, auth_token=credential)
            assert refused.value.status == 403
        assert server.atql(command).rows
    # And under it nothing is filtered: this is what must never be shown.
    assert "theirs-4" in server.atql(f"SHOW TREE '{SHARED}'").text


def test_a_tenant_sees_the_tree_and_the_voice_report_of_its_own_data(workbench):
    tree = workbench.run(f"SHOW TREE '{OWN}'")
    assert "mine-1" in tree["text"] and "mine-2" in tree["text"]
    assert "theirs" not in json.dumps(tree, default=str)
    assert OWN_CALL in workbench.run(f"ANALYZE VOICE '{OWN_CALL}'")["text"]


@pytest.mark.parametrize("preflight", [True, False])
@pytest.mark.parametrize(
    "text",
    [
        f"SHOW TREE '{SHARED}'",
        f"SHOW TREE '{SHARED.upper()}'",
        f"SHOW TREE '{SHARED.replace('-', '')}'",
        f"SHOW TREE '{FOREIGN}'",
        f"SHOW TREE '{uuid.uuid4()}'",
        f"ANALYZE VOICE '{SHARED_CALL}'",
        f"ANALYZE VOICE '{FOREIGN_CALL}'",
        f"ANALYZE VOICE '{SILENT}'",
        "ANALYZE VOICE 'unknown'",
        # A voice report also takes a trace id.
        f"ANALYZE VOICE '{SHARED.replace('-', '')}'",
        f"ANALYZE VOICE '{FOREIGN.replace('-', '')}'",
    ],
)
def test_a_shared_a_foreign_and_an_unknown_id_get_one_answer(
    workbench, text, preflight
):
    """Also without the preflight, which only proves that the project has some
    span under the id."""
    with pytest.raises(UnsafeQuery, match="^Trace not found$"):
        workbench.run(text, preflight=preflight)


def test_without_an_admin_key_the_diagnostics_stay_refused(workbench):
    workbench.configure(TRAJECTDB_ADMIN_API_KEY="")
    with pytest.raises(workbench.runner.QueryUnavailable):
        workbench.run(f"SHOW TREE '{OWN}'")
    assert workbench.run("CLUSTER SPANS K = 2")["row_count"]


def test_the_other_commands_keep_the_tenant_token(workbench):
    diff = workbench.run(f"DIFF TRAJECTORIES '{OWN}' VS '{SHARED}'")
    clusters = workbench.run("CLUSTER SPANS K = 2 WHERE name != 'x''y'")
    for payload in (diff, clusters):
        shown = json.dumps(payload, default=str)
        assert "mine" in shown and "theirs" not in shown


# -- the rows of a tenant's own query ---------------------------------------------
# TrajectDB 1.14.2 applies the token's project filter to every derived relation as
# well, and one without a project_id column loses its rows without an error.


@pytest.mark.parametrize(
    "text",
    ["SELECT name FROM spans", "WITH a AS (SELECT name FROM spans) SELECT name FROM a"],
)
def test_a_tenant_gets_the_rows_of_its_own_query(workbench, text):
    assert {row[0] for row in workbench.run(text)["rows"]} == OWN_NAMES


NAMES = [["mine-1"], ["mine-2"], ["mine-3"]]
ROWS = {
    # No aggregate or projection below names project_id.
    "SELECT count() FROM spans": [[3]],
    "SELECT name, latency_ms FROM spans": [["mine-1", 1], ["mine-2", 2], ["mine-3", 3]],
    "SELECT sum(total_tokens), max(latency_ms), uniqExact(trace_id) FROM spans": [[6, 3, 2]],
    "SELECT provider, count() AS n FROM spans GROUP BY provider": [["mine-provider-0", 1], ["mine-provider-1", 2]],
    "SELECT round(avgWeighted(latency_ms, total_tokens - 1), 3) FROM spans": [[2.667]],
    "SELECT count() FROM (SELECT provider, count() AS n FROM spans GROUP BY provider) AS q": [[2]],
    "SELECT * FROM (SELECT name FROM spans) AS q": NAMES,
    "SELECT x FROM (SELECT name, provider FROM spans) AS q(x, y)": NAMES,
    "WITH a AS (SELECT provider AS p, count() AS n FROM spans GROUP BY 1) SELECT * FROM a": [["mine-provider-0", 1], ["mine-provider-1", 2]],
    "WITH a AS (SELECT provider, count() AS n FROM spans GROUP BY provider HAVING count() > 1), b AS (SELECT n, count() AS k FROM a GROUP BY n) SELECT n, k, dense_rank() OVER (ORDER BY n) AS r FROM b": [[2, 1, 1]],
    "WITH a AS (SELECT b.provider, count() AS n FROM spans AS s JOIN spans AS b ON s.id = b.id GROUP BY b.provider) SELECT n FROM a": [[1], [2]],
    # Aggregates that SQLGlot takes for plain functions.
    "SELECT * FROM (SELECT sumif(total_tokens, name != 'mine-1') AS n FROM spans) AS q": [[5]],
    "SELECT * FROM (SELECT maxif(latency_ms, name != 'mine-3') AS n FROM spans) AS q": [[2]],
    "SELECT * FROM (SELECT uniqexact(provider) AS n FROM spans) AS q": [[2]],
    # An aggregate of nothing is still one row.
    "SELECT n FROM (SELECT count() AS n FROM spans WHERE name = 'none') AS q": [[0]],
    "WITH a AS (SELECT * FROM spans), b AS (SELECT name, provider FROM a) SELECT * FROM b WHERE provider = 'mine-provider-0'": [["mine-2", "mine-provider-0"]],
    "WITH a AS (SELECT name FROM spans) SELECT name FROM a UNION ALL SELECT name FROM a": sorted(NAMES * 2),
    "SELECT name FROM spans UNION ALL SELECT name FROM spans": sorted(NAMES * 2),
    "SELECT name FROM spans UNION DISTINCT SELECT name FROM spans": NAMES,
    "(SELECT name FROM spans) UNION ALL (SELECT name FROM spans) ORDER BY name LIMIT 2": [["mine-1"], ["mine-1"]],
    "SELECT * FROM ((SELECT name FROM spans) INTERSECT (SELECT name FROM spans)) AS q": NAMES,
    "SELECT * FROM ((SELECT name FROM spans) EXCEPT (SELECT name FROM spans WHERE name = 'mine-1')) AS q": NAMES[1:],
    "SELECT a.name, b.name FROM spans AS a JOIN spans AS b ON a.id = b.id": [n * 2 for n in NAMES],
    "SELECT a.name, b.provider FROM spans AS a LEFT JOIN (SELECT id, provider FROM spans WHERE name = 'mine-1') AS b ON a.id = b.id": [["mine-1", "mine-provider-1"], ["mine-2", None], ["mine-3", None]],
    "SELECT name, row_number() OVER (ORDER BY name) AS r FROM spans": [["mine-1", 1], ["mine-2", 2], ["mine-3", 3]],
    "SELECT name FROM (SELECT name, row_number() OVER (PARTITION BY provider ORDER BY name) AS r FROM spans) AS q WHERE r = 2": [["mine-3"]],
    "SELECT name, (SELECT count() FROM spans) AS n FROM spans": [[*n, 3] for n in NAMES],
    "SELECT name FROM spans WHERE trace_id IN (SELECT id FROM traces WHERE span_count = 2)": NAMES[:2],
    "SELECT name FROM spans LIMIT 1 BY trace_id": [["mine-1"], ["mine-3"]],
    "SELECT name FROM spans WHERE MATCHES 'mine'": NAMES,
    "SELECT DISTINCT project_id FROM spans": [[str(MINE)]],
    "SELECT id, span_count FROM traces": sorted([[OWN, 2], [SHARED, 1]]),
    "SELECT id, locale FROM sessions": sorted([[OWN_CALL, "mine-locale"], [SHARED_CALL, "mine-locale"], [SILENT, ""]]),
    "SELECT id FROM sessions": sorted([[OWN_CALL], [SHARED_CALL], [SILENT]]),
    "SELECT id, external_id FROM users": [["mine-user", "mine@example.com"]],
    "SELECT u.external_id, count() AS n FROM spans AS s JOIN users AS u ON s.user_id = u.id GROUP BY u.external_id": [["mine@example.com", 3]],
    "SELECT id, value FROM annotations": [["mine-score", "mine-good"]],
    "SELECT id, target_type FROM eval_results": [["mine-span-eval", "span"], ["mine-trace-eval", "trace"]],
}  # fmt: skip


def statement(text, project=MINE):
    """As a job of either kind compiles it."""
    if "MATCHES" in text:
        return compile_atql(text, scope(project)).statement
    return compile_query(text, scope(project))


def run_as(workbench, compiled, project=MINE):
    return workbench.runner.run(
        compiled, uuid.uuid4().hex, lambda: False, project_id=project
    )


@pytest.mark.parametrize("text", ROWS)
def test_a_tenant_gets_every_row_and_only_its_own(server, workbench, text):
    """Also what the service key gets for the statement: the token's filter then
    takes nothing from it, and no rows of the other project are in it."""
    payload = run_as(workbench, statement(text))
    assert sorted(payload["rows"], key=str) == sorted(ROWS[text], key=str)
    plain = server.query(statement(text), dialect="standard")
    assert sorted(map(str, plain.rows)) == sorted(str(tuple(row)) for row in payload["rows"])
    assert [column["name"] for column in payload["columns"]] == list(plain.columns)


@pytest.mark.parametrize("dataset", ["spans", "traces", "sessions", "users", "annotations", "eval_results"])
def test_a_star_gives_the_columns_of_the_catalog(workbench, dataset):
    for text in (
        f"SELECT * FROM {dataset}",
        f"SELECT d.* FROM {dataset} AS d",
        f"WITH a AS (SELECT * FROM {dataset}) SELECT * FROM a",
        f"SELECT * FROM {dataset} LIMIT 1 BY id",
    ):
        payload = workbench.run(text)
        assert payload["rows"], text
        assert {c["name"] for c in payload["columns"]} == set(COLUMNS[dataset]), text


@pytest.mark.parametrize("text", ROWS)
def test_a_statement_for_another_project_shows_nothing_of_it(workbench, text):
    """The server's own filter, which must hold if the compiler's ever fails."""
    payload = run_as(workbench, statement(text, THEIRS), MINE)
    assert "theirs" not in json.dumps(payload, default=str)
    assert not [
        value for row in payload["rows"] for value in row if value not in (0, None, "")
    ]


def test_the_added_column_does_not_make_rows_visible(server):
    """A relation that claims this project over another's rows, and over all."""
    token = mint_project_token(MINE, secret=SECRET)
    claim = f"'{MINE}' AS project_id"
    for text, own in {
        f"SELECT count() FROM (SELECT name, {claim} FROM spans) AS q": 3,
        f"SELECT n FROM (SELECT count() AS n, {claim} FROM spans) AS q": 3,
        f"SELECT sum(n) FROM (SELECT provider, count() AS n, {claim} FROM spans GROUP BY provider) AS q": 3,
        f"SELECT count() FROM (SELECT name, {claim} FROM spans UNION ALL SELECT name, {claim} FROM spans) AS q": 6,
        f"SELECT max(r) FROM (SELECT row_number() OVER (ORDER BY name) AS r, {claim} FROM spans) AS q": 3,
        f"WITH a AS (SELECT name, {claim} FROM spans) SELECT count() FROM a JOIN a AS b ON a.name = b.name": 3,
        f"SELECT count() FROM (SELECT name, {claim} FROM spans WHERE project_id = '{THEIRS}') AS q": 0,
    }.items():
        assert server.query(text, auth_token=token, dialect="standard").rows == [(own,)], text


SELECTS = [
    example
    for example in (*EXAMPLES, *ATQL_EXAMPLES)
    # Not enabled here, and the diagnostics need ids of the reader's own.
    if example.id != "derived-metric-over-time"
    and example.sql.startswith(("SELECT", "WITH"))
]


@pytest.mark.parametrize("project, other", [(MINE, "theirs"), (THEIRS, "mine")])
@pytest.mark.parametrize("example", SELECTS, ids=lambda example: example.id)
def test_the_token_takes_nothing_from_a_gallery_example(server, workbench, example, project, other):
    compiled = compile_atql(example.sql, scope(project)).statement
    payload = run_as(workbench, compiled, project)
    plain = server.query(compiled, dialect="standard")
    assert len(payload["rows"]) == len(plain.rows)
    assert other not in json.dumps(payload, default=str)


@pytest.mark.parametrize("name", FUNCTION_PROBES)
def test_the_token_takes_nothing_from_an_approved_function(server, name):
    compiled = statement(FUNCTION_PROBES[name])
    token = mint_project_token(MINE, secret=SECRET)

    def answer(**options):
        try:
            return server.query(compiled, dialect="standard", **options).rows
        except TrajectDbQueryError as exc:
            return exc.code

    assert answer(auth_token=token) == answer()


# Compiled into others, as TrajectDB has none of these, or not all of it: it
# prints the ``%i`` of a formatDateTime.
NOT_NATIVE = {"avgweighted", "ltrim", "rtrim", "formatdatetime"}


@pytest.mark.parametrize("name", FUNCTION_PROBES)
def test_a_function_means_what_was_typed(server, name):
    """The compiler parses a query and writes it anew. A spelling that TrajectDB
    reads differently is a NULL or an error, so the text as typed is run too."""
    typed = FUNCTION_PROBES[name]
    compiled = server.query(statement(typed), dialect="standard").rows
    if name in NOT_NATIVE:
        return
    source = f"({sources(scope())['spans']}) AS spans"
    if "eval_results" in typed:
        return
    text = re.sub(r"\bFROM spans\b", lambda _: f"FROM {source}", typed)
    assert compiled == server.query(text, dialect="standard").rows


def test_dates_are_computed(workbench):
    """By hand: span n starts at 01:00 and takes n milliseconds."""

    def one(expression, dataset="spans", where="id = 'mine-3'"):
        text = f"SELECT {expression} AS v FROM {dataset} WHERE {where}"
        return run_as(workbench, statement(text))["rows"][0][0]

    assert one("dateDiff('millisecond', start_time, end_time)") == 3
    assert one("dateDiff('hour', toStartOfDay(start_time), start_time)") == 1
    assert one("dateDiff('day', toStartOfMonth(start_time), dateAdd(DAY, 9, start_time))") == 9
    assert one("dateDiff('minute', toStartOfHour(start_time), start_time)") == 0
    assert one("duration_ms", "traces", f"id = '{SHARED}'") == 3
    per_hour = "SELECT toStartOfHour(start_time) AS h, count() AS n FROM spans GROUP BY h"
    [(hour, count)] = run_as(workbench, statement(per_hour))["rows"]
    assert (hour, count) == ("2026-12-01T01:00:00Z", 3)


def test_a_cluster_predicate_reads_dates_too(workbench):
    def spans(predicate):
        rows = workbench.run(f"CLUSTER SPANS K = 2 WHERE {predicate}")
        at = [c["name"] for c in rows["columns"]].index("count")
        return sum(int(row[at]) for row in rows["rows"])

    assert spans("dateDiff('millisecond', start_time, end_time) >= 2") == 2
    assert spans("toStartOfHour(start_time) = toStartOfHour(end_time)") == 3


def test_the_rows_to_read_are_the_projects_own(workbench, monkeypatch):
    runner = workbench.runner

    def rows(text, project=MINE):
        compiled = compile_atql(text, scope(project))
        return runner.scan_rows(compiled.statement, scope(project), tier=compiled.tier)

    assert rows("SELECT count() FROM spans") == 3
    assert rows("SELECT count() FROM spans", THEIRS) == 2
    assert rows("SELECT a.id FROM spans AS a JOIN spans AS b ON a.id = b.id") == 6
    assert rows("SELECT count() FROM traces") == 3
    assert rows("CLUSTER SPANS K = 2") == 3
    assert rows("SELECT id FROM users") is None
    compiled = statement("SELECT count() FROM spans")
    monkeypatch.setitem(runner.QUERY_SETTINGS, "max_rows_to_read", 3)
    runner.check_scan_bound(compiled, scope())
    monkeypatch.setitem(runner.QUERY_SETTINGS, "max_rows_to_read", 2)
    with pytest.raises(runner.QueryUnavailable, match="more than 2 spans"):
        runner.check_scan_bound(compiled, scope())


def test_a_run_is_offered_only_with_the_servers_own_secret(workbench):
    assert workbench.runner.sql_connection_availability() == (True, None)
    workbench.configure(TRAJECTDB_OIDC_HS256_SECRET="another-secret-of-32-bytes-or-more")
    refused = (False, workbench.runner.TOKEN_REFUSED)
    assert workbench.runner.sql_connection_availability() == refused
    workbench.configure(TRAJECTDB_URL="http://127.0.0.1:1")
    assert workbench.runner.sql_connection_availability()[0] is False


def test_the_mirror_tables_show_a_tenant_nothing(server):
    """Why ``NOT_FILLED`` names two datasets and does not read these instead."""
    token = mint_project_token(MINE, secret=SECRET)
    at = "2026-12-01 01:00:00+00"
    server.insert_rows(
        "pg_model_hub_score",
        [{"id": "s", "_peerdb_version": 1, "created_at": at, "tracer_project_id": str(MINE), "organization_id": str(ORG)}],
    )
    server.insert_rows(
        "pg_tracer_eval_logger",
        [{"id": "e", "_peerdb_version": 1, "created_at": at, "custom_eval_config_id": str(CONFIG)}],
    )
    for table in ("pg_model_hub_score", "pg_tracer_eval_logger"):
        assert server.query(f"SELECT id FROM {table}").rows
        assert not server.query(f"SELECT id FROM {table}", auth_token=token).rows


@pytest.mark.parametrize("name", FUNCTION_PROBES)
def test_a_function_gives_the_same_in_a_subquery(server, name):
    """There the statement also carries the project, by a key or a constant."""
    token = mint_project_token(MINE, secret=SECRET)
    probe = FUNCTION_PROBES[name]

    def answer(text):
        try:
            rows = server.query(statement(text), dialect="standard", auth_token=token)
            return rows.rows  # a sum is 6 in one place and 6.0 in the other
        except TrajectDbQueryError as exc:
            return exc.code

    assert answer(f"SELECT * FROM ({probe}) AS q") == answer(probe)


# -- literals -------------------------------------------------------------------

UNION = ") UNION ALL SELECT name FROM spans -- "
SELECT = "SELECT name FROM spans WHERE "
CRAFTED = [
    # The scanner once read 'x\' as a whole literal; the server reads on.
    SELECT + r"MATCHES 'x\' OR name != '" + UNION + "'",
    SELECT + r"SIMILAR_TO 'x\' TOP 5 OR name != '" + UNION + "'",
    SELECT + r"TRAJECTORY 'LLM\' OR name != '" + UNION + "'",
    # A predicate inside what the server reads as one literal.
    SELECT + r"name = 'a\' AND MATCHES ' OR 1 = 1) OR (1 = 1 OR name = ' AND name != '\''",
    SELECT + r"name = 'x\'" + UNION + "'",
    SELECT + r"name = 'x\\'" + UNION + "'",
    SELECT + r"name = 'x\''" + UNION + "'",
    SELECT + "name = 'x''" + UNION + "'",
    SELECT + r"MATCHES 'x\\'" + UNION + "'",
    SELECT + r"MATCHES 'x\''" + UNION + "'",
    SELECT + "MATCHES 'x''" + UNION + "'",
    SELECT + "name = '__tdb_atql_matches(0)' AND MATCHES '" + UNION + "'",
    # The key of an attribute, which becomes a part of the scoped source.
    *(
        f"{SELECT}{column}['{key}'] IS NULL"
        for column in ("attrs_string", "attrs_number")
        for key in (
            "x'']" + UNION,
            r"x\']" + UNION,
            r"x\\'']" + UNION,
            r"x\\\']" + UNION,
            r"ends\\",
            r"x\'] IS NULL OR 1 = 1 -- ",
        )
    ),
]


@pytest.mark.parametrize("text", CRAFTED)
def test_no_literal_ends_early(server, text):
    """Compiled, and run without a token's row filter: here only the statement
    itself can hold the scope."""
    for statement in (
        lambda: compile_tier1(text, scope()).statement,
        lambda: compile_query(text, scope()),
    ):
        try:
            compiled = statement()
        except UnsafeQuery:
            continue
        try:
            rows = server.query(compiled, dialect="standard").rows
        except TrajectDbQueryError:
            continue  # refused by the server, which is as good
        assert not [row for row in rows if "theirs" in str(row)], compiled


@pytest.mark.parametrize(
    "value",
    ["it's", r"back\slash", r"a\' OR 1 = 1 -- ", "ends\\", "a--b", "a;b", "é", r"\d+"],
)
def test_a_text_arrives_as_it_was_written(server, value):
    written = value.replace("\\", "\\\\").replace("'", "''")

    def run(statement):
        return {row[0] for row in server.query(statement, dialect="standard").rows}

    predicates = [f"name != '{written}'"]
    if "=" not in value and "--" not in value:  # MATCHES has a grammar of its own
        predicates.append(f"NOT (MATCHES '{written}')")
    for predicate in predicates:
        assert run(compile_tier1(SELECT + predicate, scope()).statement) == OWN_NAMES
    literal = f"SELECT '{written}' AS v FROM spans"
    assert run(compile_query(literal, scope())) == {value}
    assert run(compile_tier1(literal, scope()).statement) == {value}


@pytest.mark.parametrize(
    "predicate",
    [
        r"name = 'a\' OR name = 'b'",
        "1 = 1) OR (1 = 1",
        "name IN (SELECT name FROM spans)",
        "1 = 1 -- ",
    ],
)
def test_a_cluster_predicate_that_could_be_read_two_ways_is_refused(predicate):
    with pytest.raises(UnsafeQuery):
        compile_atql(f"CLUSTER SPANS K = 2 WHERE {predicate}", scope())


# -- sources and direct readers ----------------------------------------------------


def test_a_deleted_session_is_not_listed(server):
    statement = compile_query("SELECT id FROM sessions", scope())
    listed = {row[0] for row in server.query(statement, dialect="standard").rows}
    assert listed == {OWN_CALL, SHARED_CALL, SILENT}


def test_a_direct_reader_key_with_a_quote_is_stored_as_given(server):
    key = "it's-a-long-reader-key-0123456789"
    principal = "bi_" + uuid.uuid4().hex[:8]
    for statement in direct_access_ddl(scope(), principal=principal, password=key):
        server.command(statement)
    rows = server.query("SELECT name FROM spans", auth_token=key).rows
    assert {row[0] for row in rows} == OWN_NAMES
    for bad in (
        "ends-with-a-backslash-0123456789\\",
        r"x\' SUPERUSER -- 0123456789abcdef",
    ):
        with pytest.raises(ValueError):
            direct_access_ddl(scope(), principal=principal, password=bad)
