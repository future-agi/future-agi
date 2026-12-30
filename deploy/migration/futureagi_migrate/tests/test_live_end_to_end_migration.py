"""The whole migration against a mock ClickHouse and a real TrajectDB 1.14.2."""

import contextlib
import hashlib
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import time
import urllib.request

import pytest

from futureagi_migrate.cli import main
from futureagi_migrate.journal import StateJournal
from futureagi_migrate.tests.mock_clickhouse import MockClickHouse

BINARY = pathlib.Path(os.environ.get("TRAJECTDB_TEST_BINARY", "/Users/nikhilpareek/work/fagi-trajectdb/bin/trajectdb"))
# Another port, with a directory of its own, lets parts of this file run side by side.
PORT = int(os.environ.get("TRAJECTDB_TEST_PORT", "14471"))
HEALTH = PORT + 1
DATA = pathlib.Path("/tmp/fagi-tdb-migreal-test" + ("" if PORT == 14471 else f"-{PORT}"))
P1, P2 = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
ORG, EVAL = "99999999-9999-4999-8999-999999999999", "77777777-7777-4777-8777-777777777777"
UUID, TIME = "UUID", "DateTime64(6, 'UTC')"
SECRET = "source-password-1"

SPAN_COLUMNS = {
    "project_id": UUID, "observation_type": "LowCardinality(String)", "service_name": "LowCardinality(String)", "start_time": TIME,
    "trace_id": "String", "id": "String", "parent_span_id": "String", "name": "String", "end_time": f"Nullable({TIME})", "latency_ms": "Int32",
    "org_id": "Nullable(UUID)", "end_user_id": "Nullable(UUID)", "trace_session_id": "Nullable(UUID)", "prompt_label_id": "Nullable(UUID)",
    "status": "LowCardinality(String)", "status_message": "String", "model": "LowCardinality(String)", "provider": "LowCardinality(String)",
    "prompt_tokens": "Int32", "completion_tokens": "Int32", "total_tokens": "Int32", "cost": "Float64",
    "attrs_string": "Map(LowCardinality(String), String)", "attrs_number": "Map(LowCardinality(String), Float64)", "attrs_bool": "Map(LowCardinality(String), UInt8)",
    "attributes_extra": "String", "resource_attrs": "JSON(max_dynamic_paths=512)", "metadata": "JSON(max_dynamic_paths=256)",
    "input": "String", "output": "String", "tags": "String", "span_events": "String",
    "input_item_hashes": "Array(String)", "output_item_hashes": "Array(String)", "tool_def_hashes": "Array(String)",
    "item_scope_id": "String", "payload_encoding": "LowCardinality(String)", "payload_envelope": "String",
    "created_at": TIME, "updated_at": TIME, "is_deleted": "UInt8", "_version": "UInt64",
}


def trace_id(n):
    return f"00000000-0000-4000-8000-{n:012d}"


def span(n, **fields):
    day, version = 1 + n % 3, 1_798_000_000_000_000_000 + n
    return {
        "project_id": P1 if n % 4 else P2, "observation_type": "llm" if n % 2 else "chain", "service_name": "svc",
        "start_time": f"2026-12-0{day} 10:00:{n % 60:02d}.123456", "end_time": f"2026-12-0{day} 10:01:{n % 60:02d}.654321", "latency_ms": 60_531,
        "trace_id": trace_id(n // 5), "id": f"{n:016x}", "parent_span_id": "" if n % 5 == 0 else f"{n - 1:016x}", "name": f"step {n}",
        "org_id": ORG, "end_user_id": None, "trace_session_id": None, "prompt_label_id": None, "status": "ERROR" if n % 7 == 0 else "OK",
        "status_message": "boom" if n % 7 == 0 else "", "model": "gpt-5" if n % 2 else "", "provider": "openai",
        "prompt_tokens": 10 + n, "completion_tokens": n, "total_tokens": 10 + 2 * n, "cost": 0.1 * n,
        "attrs_string": {"region": "eu", "n": str(n)}, "attrs_number": {"score": n / 3}, "attrs_bool": {"cached": n % 2},
        "attributes_extra": '{"deep": {"list": [1, 2.5, "x"]}}', "resource_attrs": {"service": {"name": "svc"}}, "metadata": {"plan": "pro"},
        "input": f'quest\\ion "{n}"\nünï', "output": f"answer {n}", "tags": '["a", {"name": "b"}]',
        "span_events": '[{"name": "retry", "timestamp": "2026-12-01 10:00:00.000001", "attributes": {"try": 1}}]',
        "input_item_hashes": [], "output_item_hashes": [], "tool_def_hashes": [], "item_scope_id": "", "payload_encoding": "inline", "payload_envelope": "",
        "created_at": "2026-12-09 00:00:00.000000", "updated_at": "2026-12-09 00:00:00.000001", "is_deleted": 0, "_version": version, **fields,
    }


FULL_INPUT = '[{"role":"user","content":"the whole question"}]'


def seed(mock):
    """Rows with everything that has gone wrong with such rows before."""
    replacing = "ReplicatedReplacingMergeTree"
    hour = "project_id, observation_type, service_name, substr(start_time, 1, 13), trace_id, id"
    mock.create("spans", SPAN_COLUMNS, engine=replacing, key="project_id, observation_type, service_name, toStartOfHour(start_time), trace_id, id",
                unique=hour, version="_version", sign="is_deleted", derived=("input_length", "llm_request_model"))
    mock.insert("spans", *(span(n) for n in range(1, 60)))
    item = '{"role":"user","content":"the whole question"}'
    checksum = hashlib.sha256(FULL_INPUT.encode()).digest()[:16].hex()
    mock.insert(
        "spans",
        # A name a sender chose would move the span to another customer.
        span(60, attrs_string={"project_id": P2, "ORG_ID": "evil", "region": "eu"}, attributes_extra='{"is_deleted": 1}'),
        # Only a preview in the row, the content apart.
        span(61, input="[{\"role\":...", input_item_hashes=["h" * 32], item_scope_id="scope", payload_encoding="items_v1",
             payload_envelope=json.dumps({"v": 2, "in": {"g": ["[", "]"], "r": "m", "x": checksum}}),
             attributes_extra='{"__fi_promoted_input_key": "input.value", "__fi_promoted_input_json": true}'),
        # An older version, a deleted span, one whose type changed, empty fields.
        span(62, name="old"), span(62, name="new", _version=1_799_000_000_000_000_000),
        span(63), span(63, is_deleted=1, _version=1_799_000_000_000_000_000),
        span(64, observation_type="unknown", name="stale"), span(64, observation_type="tool", name="fresh", _version=1_799_000_000_000_000_000),
        span(65, end_time=None, status="", observation_type="", metadata={}, tags="[]", span_events="[]", attrs_string={"metadata": "own"}, total_tokens=999, prompt_label_id=EVAL),
        # The sender's own metadata attribute beside the column: one that adds, one that differs.
        span(68, metadata={"project_id": P2, "is_deleted": 1, "_version": 1, "org_id": "evil", "plan": "pro"}, resource_attrs={"project_id": P2, "id": "x", "service": {"name": "svc"}}),
        span(66, attrs_string={"metadata": '{"plan": "pro", "seat": 4}'}), span(67, attrs_string={"metadata": '{"plan": "free"}'}),
    )
    mock.create("trajectory_items", {"project_id": UUID, "scope_id": "String", "item_hash": "FixedString(32)", "content": "String", "persisted_at": TIME},
                engine=replacing, key="project_id, scope_id, item_hash", version="persisted_at")
    mock.insert("trajectory_items", {"project_id": P1, "scope_id": "scope", "item_hash": "h" * 32, "content": item, "persisted_at": "2026-12-01 00:00:00.000000"})
    text = "Nullable(String)"
    mock.create("traces", {"id": UUID, "project_id": UUID, "name": text, "session_id": "Nullable(UUID)", "external_id": text, "tags": "String", "metadata": "String",
                           "input": "String", "created_at": TIME, "updated_at": TIME, "is_deleted": "UInt8", "_version": "UInt64"},
                engine=replacing, key="project_id, id", version="_version", sign="is_deleted")
    mock.insert("traces", *({"id": trace_id(n), "project_id": P1, "name": None if n == 3 else f"Checkout {n}", "session_id": None, "external_id": None, "tags": '["vip"]',
                             "metadata": '{"plan":"pro"}', "input": "q", "created_at": "2026-12-01 09:00:00.000000", "updated_at": "2026-12-01 09:00:00.000000", "is_deleted": 0, "_version": 50 + n} for n in range(13)))
    mock.create("saved_tags", {"project_id": UUID, "entity_type": "LowCardinality(String)", "entity_id": "String", "tags": "String", "organization_id": UUID,
                               "workspace_id": "Nullable(UUID)", "updated_by": "Nullable(UUID)", "version": TIME, "is_deleted": "UInt8"},
                engine=replacing, key="project_id, entity_type, entity_id", version="version", sign="is_deleted")
    mock.insert("saved_tags", *({"project_id": P1, "entity_type": "trace", "entity_id": trace_id(n), "tags": '["vip"]', "organization_id": ORG, "workspace_id": None,
                                 "updated_by": None, "version": f"2026-12-02 00:00:0{n}.000005", "is_deleted": 0} for n in range(3)))
    mock.create("end_users", {"project_id": UUID, "end_user_id": UUID, "organization_id": UUID, "user_id": "String", "user_id_type": "LowCardinality(Nullable(String))",
                              "metadata": "String", "first_seen": TIME, "version": TIME, "is_deleted": "UInt8"}, engine=replacing, key="project_id, end_user_id", version="version")
    mock.insert("end_users", {"project_id": P1, "end_user_id": EVAL, "organization_id": ORG, "user_id": "ann", "user_id_type": None, "metadata": "{}",
                              "first_seen": "2026-12-01 00:00:00.000000", "version": "2026-12-01 00:00:00.000001", "is_deleted": 0})
    mock.create("feedbacks", {"id": UUID, "eval_id": UUID, "vector": "Array(Float32)", "metadata.key": "Array(String)", "metadata.value": "Array(Nullable(String))", "deleted": "UInt8"},
                engine=replacing, key="id")
    mock.insert("feedbacks", *(feedback(n) for n in range(8)), feedback(7, id="dead", deleted=1, vector=[9.0, 9.0, 9.0]))
    mock.create("spans_per_session", {"project_id": UUID, "span_count": "AggregateFunction(count)"}, engine="AggregatingMergeTree", key="project_id")
    mock.insert("spans_per_session", {"project_id": P1, "span_count": "?"})
    mock.create("tracer_eval_logger", {"id": UUID}, engine=replacing, key="id")
    mock.insert("tracer_eval_logger", {"id": EVAL})


def feedback(n, **fields):
    meta = {"organization_id": ORG if n < 5 else P2, "feedback_id": f"f{n}", "feedback_input": "question", "project_id": "not a column", "feedback": None}
    return {"id": f"00000000-0000-4000-9000-{n:012d}", "eval_id": EVAL, "vector": [0.1 + n, 0.2, 1.0 / (n + 1)], "metadata.key": list(meta), "metadata.value": list(meta.values()), "deleted": 0, **fields}


def target(sql):
    with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}/", data=sql.encode(), method="POST"), timeout=30) as response:
        return response.read().decode()


def rows(sql):
    return [json.loads(line) for line in target(sql + " FORMAT JSONEachRow").splitlines()]


@contextlib.contextmanager
def trajectdb(log_path, **environment):
    if not BINARY.exists():
        pytest.skip("live TrajectDB v1.14.2 binary unavailable")
    for port in (PORT, HEALTH):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                pytest.fail(f"port {port} is in use by another process")
    with log_path.open("w") as log:
        server = subprocess.Popen(
            [str(BINARY), "serve", "--data", str(DATA), "--bind", f"127.0.0.1:{PORT}", "--health-bind", f"127.0.0.1:{HEALTH}",
             "--allow-insecure-bind", "--max-query-memory-mb", "512", "--drain-secs", "0"],
            stdout=log, stderr=subprocess.STDOUT, env={**os.environ, **environment},
        )
        try:
            for _ in range(200):
                assert server.poll() is None, log_path.read_text()[-2000:]
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{HEALTH}/readyz", timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.1)
            yield
        finally:
            server.send_signal(signal.SIGTERM)
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


@pytest.fixture(scope="session")
def with_schema(tmp_path_factory):
    """A data directory whose schema is applied, which takes seconds, once."""
    kept = tmp_path_factory.mktemp("schema")
    shutil.rmtree(DATA, ignore_errors=True)
    try:
        with trajectdb(kept / "server.log"):
            assert main(["--state-dir", str(kept / "state"), "--target-url", f"http://127.0.0.1:{PORT}", "schema"]) == 0
        shutil.copytree(DATA, kept / "data")
    finally:
        shutil.rmtree(DATA, ignore_errors=True)
    return kept / "data"


@pytest.fixture
def stores(request, tmp_path, monkeypatch):
    for name in ("CLICKHOUSE_URL", "TRAJECTDB_URL", "TRAJECTDB_API_KEY", "TRAJECTDB_ADMIN_API_KEY", "TRAJECTDB_PG_DSN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", SECRET)
    shutil.rmtree(DATA, ignore_errors=True)
    if "whole" not in request.node.name:  # That one starts from an empty server.
        shutil.copytree(request.getfixturevalue("with_schema"), DATA)
    mock = MockClickHouse(password=SECRET)
    try:
        with trajectdb(tmp_path / "trajectdb.log"):
            seed(mock)
            yield mock
            assert not mock.refused, mock.refused
    finally:
        mock.close()
        shutil.rmtree(DATA, ignore_errors=True)


@pytest.fixture
def run(stores, tmp_path, capsys):
    def call(*args, postgres=False):
        given = ["--state-dir", str(tmp_path / "state"), "--source-url", stores.url, "--target-url", f"http://127.0.0.1:{PORT}", "--quiet-seconds", "0"]
        code = main([*given, *([] if postgres else ["--skip-postgres=test"]), *args])
        out, err = capsys.readouterr()
        assert SECRET not in out + err
        return code, json.loads(out) if out.strip() else {}, err

    return call


def levels(result):
    return {level["level"]: level for level in result["levels"]}


def test_the_whole_migration(stores, run, tmp_path):
    code, result, _ = run("preflight")
    assert code == 3 and "schema" in result["checks"]["target_schema"]["error"]
    assert run("schema")[0] == 0
    code, result, _ = run("preflight")
    assert code == 0, result
    assert result["checks"]["source"]["version"] == "24.8.4.13" and result["checks"]["target"]["version"] == "1.14.2"
    assert set(result["checks"]["tables"]["copied"]) == {"spans", "traces", "saved_tags", "end_users", "feedbacks"}
    assert result["checks"]["tables"]["from_postgres"] == {"tracer_eval_logger": 1}
    assert result["checks"]["tables"]["not_copied"]["spans_per_session"]["rows"] == 1

    # Nothing was copied yet: every level that compares rows must say so.
    code, result, _ = run("verify")
    assert code == 2 and {k for k, v in levels(result).items() if v["status"] == "DRIFT"} >= {"V1", "V2", "V3", "V4", "V7"}
    assert run("catchup")[0] == 3

    assert run("--dry-run", "backfill")[1]["would_copy"]["spans"] == {"to": "spans", "rows": 71}
    assert rows("SELECT count() AS n FROM spans") == [{"n": "0"}]
    stores.fail_next = 2  # Busy twice: retried.
    code, result, err = run("--batch-rows", "7", "backfill")
    assert code == 0, err
    assert result["executed"] and result["tables"]["spans"]["rows"] == 67 and result["tables"]["spans"]["superseded"] == 1
    assert {name: t["rows"] for name, t in result["tables"].items() if name != "spans"} == {"traces": 13, "saved_tags": 3, "end_users": 1, "feedbacks": 8}

    # Again: nothing to do.
    assert run("backfill")[1]["rows"] == 0

    code, result, err = run("verify")
    assert code == 0, err + json.dumps(result, indent=1)
    assert result["status"] == "PASS" and result["tables"] == {"spans": 67, "traces": 13, "saved_tags": 3, "end_users": 1, "feedbacks": 8}
    found = levels(result)
    assert found["V6"]["status"] == "SKIPPED" and all(found[v]["status"] == "PASS" and found[v]["checked"] > 0 for v in ("V1", "V2", "V3", "V4", "V7"))

    check_stored_rows()

    # Changes at the source while the application still runs on it.
    stores.insert("spans", span(70), span(5, name="renamed", _version=1_799_000_000_000_000_001), span(6, is_deleted=1, _version=1_799_000_000_000_000_001))
    stores.insert("saved_tags", {"project_id": P1, "entity_type": "trace", "entity_id": trace_id(0), "tags": "[]", "organization_id": ORG, "version": "2026-12-03 00:00:00.000000", "is_deleted": 1})
    stores.change("UPDATE feedbacks SET deleted = 1 WHERE id = ?", feedback(2)["id"])
    assert run("--levels", "V1", "verify")[0] == 2
    assert run("cutover")[0] == 3
    code, result, err = run("freeze")
    assert code == 0, err
    code, result, err = run("catchup")
    assert code == 0, err
    assert (result["tables"]["spans"]["rows"], result["tables"]["spans"]["tombstones"]) == (2, 1)
    assert result["tables"]["saved_tags"]["tombstones"] == result["tables"]["feedbacks"]["tombstones"] == 1
    code, result, err = run("populate")
    assert code == 0, err
    assert "OPTIMIZED" in result["optimize"] and result["smoke"]["spans_in_newest_trace"] > 0
    code, result, err = run("verify")
    assert code == 0, err + json.dumps(result, indent=1)
    assert result["tables"]["spans"] == 67 and result["tables"]["feedbacks"] == 7
    # A deletion without a version is a change; a merge in the background is none.
    stores.change("UPDATE feedbacks SET deleted = 1 WHERE id = ?", feedback(3)["id"])
    code, _, err = run("cutover")
    assert code == 3 and "feedbacks" in err
    stores.change("UPDATE feedbacks SET deleted = 0 WHERE id = ?", feedback(3)["id"])
    stores.change("DELETE FROM spans WHERE name = 'old' OR id = ? AND is_deleted = 0", f"{63:016x}")
    code, result, err = run("cutover")
    assert code == 0, err
    assert result["t_cut_ns"] > 0

    # What was copied may no longer be written over; what came since can leave.
    assert run("catchup")[0] == run("backfill")[0] == 3
    new = {"project_id": P1, "trace_id": "after", "span_id": "after", "id": "after", "start_time": "2026-12-20 00:00:00.000000", "_version": 1, "is_deleted": 0, "ingested_at_ns": time.time_ns(), "attributes": {}}
    target("INSERT INTO spans FORMAT JSONEachRow\n" + json.dumps(new))
    code, result, _ = run("--output", str(tmp_path / "back"), "rollback")
    assert code == 0 and result["rows"] == 1 and result["legacy_store_written"] is False
    assert run("decommission")[0] == 3
    state = (tmp_path / "state" / "migration_state.sqlite").read_bytes()
    assert SECRET.encode() not in state


def check_stored_rows():
    def one(span_id):
        [row] = rows(f"SELECT * FROM spans WHERE span_id = '{span_id:016x}'")
        return row

    guarded, joined, bare = one(60), one(61), one(65)
    assert guarded["project_id"] == P1 if 60 % 4 else P2
    assert guarded["org_id"] == ORG and guarded["is_deleted"] == 0 and guarded["attributes"]["attr.project_id"] == P2
    assert joined["input"] == FULL_INPUT and joined["payload_encoding"] == "inline"
    assert json.loads(joined["attributes_extra"])["input.value"] == json.loads(FULL_INPUT)
    assert one(62)["name"] == "new" and one(64)["name"] == "fresh"
    assert rows(f"SELECT count() AS n FROM spans WHERE span_id = '{63:016x}'") == [{"n": "0"}]
    assert bare["attributes"]["metadata"] == "own" and bare["attributes"]["gen_ai.usage.total_tokens"] == 999
    assert json.loads(bare["attributes_extra"])["fi.legacy"] == {"prompt_label_id": EVAL}
    assert json.loads(one(66)["metadata"]) == {"plan": "pro", "seat": 4}
    assert json.loads(one(67)["metadata"]) == {"plan": "pro"} and json.loads(one(67)["attributes_extra"])["metadata"] == '{"plan": "free"}'
    both = one(68)  # Neither its metadata nor its resource can move it.
    assert (both["project_id"], both["org_id"], both["is_deleted"], both["_version"]) == (P2, ORG, 0, str(span(68)["_version"]))
    assert json.loads(both["metadata"])["plan"] == "pro" and json.loads(both["resource_attrs"])["attr.project_id"] == P2
    plain = one(1)
    assert plain["tags"] == ["a", "b"] and plain["events"][0]["timestamp_ns"] == 1_796_119_200_000_001_000
    assert plain["start_ns"] == "1796205601123456000" and plain["resource_attrs"] == '{"service.name": "svc"}'
    assert plain["ingested_at_ns"] == "1796774400000000000"
    # A time became the number the column holds, not text in a number column.
    assert rows(f"SELECT version FROM saved_tags FINAL WHERE entity_id = '{trace_id(1)}'") == [{"version": "1796169601000005000"}]
    [user] = rows("SELECT org_id, user_id, user_id_type, version FROM curated_end_users FINAL")
    assert user == {"org_id": ORG, "user_id": "ann", "user_id_type": "", "version": "1796083200000001000"}
    vectors = rows("SELECT organization_id, item_key, id, metadata_json FROM feedbacks FINAL ORDER BY item_key")
    assert [v["item_key"] for v in vectors] == [f"f{n}:question" for n in range(8)]
    assert "dead" not in {v["id"] for v in vectors} and json.loads(vectors[0]["metadata_json"])["project_id"] == "not a column"


def put(table, row):
    target(f"INSERT INTO {table} FORMAT JSONEachRow\n" + json.dumps(row))


@pytest.fixture
def copied(run):
    assert run("backfill")[0] == run("verify")[0] == 0
    return run


BAD = {"attributes": {}, "is_deleted": 0, "ingested_at_ns": 1}


@pytest.mark.parametrize("drift, caught_by", [
    ("a changed span", {"V3", "V4"}), ("a missing span", {"V1", "V2", "V3", "V4"}), ("a span of an unknown day", {"V1"}),
    ("a changed cost", {"V2", "V3", "V4"}), ("a vector", {"V3", "V4", "V7"}), ("a tag", {"V3", "V4"}), ("a source row", {"V1", "V3", "V4"}),
])
def test_every_drift_is_exit_code_two(stores, copied, drift, caught_by):
    [stored] = rows(f"SELECT * FROM spans WHERE span_id = '{1:016x}'")
    new = {"project_id": stored["project_id"], "trace_id": stored["trace_id"], "span_id": stored["span_id"], "id": stored["id"],
           "start_time": "2026-12-02 10:00:01.123456", "_version": int(stored["_version"]) + 1, **BAD}
    if drift == "a changed span":
        put("spans", {**new, "output": "tampered"})
    elif drift == "a missing span":
        put("spans", {**new, "is_deleted": 1})
    elif drift == "a span of an unknown day":
        put("spans", {**new, "span_id": "x", "id": "x", "trace_id": "x", "start_time": "2026-11-01 00:00:00.000000"})
    elif drift == "a changed cost":
        put("spans", {**new, "cost_usd": 100.0})
    elif drift == "a vector":
        [vector] = rows("SELECT * FROM feedbacks FINAL WHERE item_key = 'f1:question'")
        put("feedbacks", {**vector, "vector": [5.0, -1.0, 2.0], "_version": int(vector["_version"]) + 1})
    elif drift == "a tag":
        [tag] = rows(f"SELECT * FROM saved_tags FINAL WHERE entity_id = '{trace_id(1)}'")
        put("saved_tags", {**tag, "tags": '["other"]', "version": int(tag["version"]) + 1})
    else:
        stores.insert("traces", {"id": trace_id(90), "project_id": P1, "tags": "[]", "metadata": "{}", "input": "", "created_at": "2026-12-01 09:00:00.000000", "updated_at": "2026-12-01 09:00:00.000000", "is_deleted": 0, "_version": 1})
    code, result, _ = copied("verify")
    assert code == 2
    assert {k for k, v in levels(result).items() if v["status"] == "DRIFT"} >= caught_by, result
    assert "tampered" not in json.dumps(result)
    assert copied("cutover")[0] == 3


def test_an_interrupted_copy_goes_on_where_it_stopped(stores, run, tmp_path):
    stores.break_next = "ORDER BY trace_id, id"
    code, _, err = run("--batch-rows", "3", "backfill")
    assert code == 1 and "broke off" in err
    assert not StateJournal(tmp_path / "state" / "migration_state.sqlite").db.execute("SELECT 1 FROM receipts WHERE name = 'backfill'").fetchall()
    before = int(rows("SELECT count() AS n FROM spans")[0]["n"])
    code, result, err = run("backfill")
    assert code == 0, err
    assert before + result["tables"]["spans"]["rows"] == 67
    assert run("verify")[0] == 0


def test_rows_deleted_outright_at_the_source_go(stores, copied):
    stores.create("end_user_id_remap", {"old_id": UUID, "new_id": UUID, "version": TIME}, engine="ReplacingMergeTree", key="old_id", version="version")
    stores.insert("end_user_id_remap", *({"old_id": trace_id(n), "new_id": EVAL, "version": "2026-12-01 00:00:00.000000"} for n in (1, 2)))
    assert copied("catchup")[0] == copied("verify")[0] == 0
    # What the application already wrote there itself is not the tool's to remove.
    put("spans", {"project_id": P1, "trace_id": "new", "span_id": "new", "id": "new", "start_time": "2026-12-02 00:00:00.000000", "_version": 1, "ingested_at_ns": time.time_ns(), "attributes": {}, "is_deleted": 0})
    stores.change("DELETE FROM spans WHERE id = ?", f"{1:016x}")
    stores.change("DELETE FROM spans WHERE project_id = ? AND start_time LIKE '2026-12-03%'", P2)
    stores.change("DELETE FROM saved_tags WHERE entity_id = ?", trace_id(1))
    stores.change("DELETE FROM feedbacks WHERE id = ?", feedback(4)["id"])
    stores.change("DELETE FROM end_user_id_remap WHERE old_id = ?", trace_id(2))
    assert copied("verify")[0] == 2
    code, result, err = copied("catchup")
    assert code == 0, err
    assert {name: t["tombstones"] for name, t in result["tables"].items() if t["tombstones"]} == {"spans": 7, "saved_tags": 1, "feedbacks": 1, "end_user_id_remap": 1}
    assert rows("SELECT count() AS n FROM spans WHERE trace_id = 'new'") == [{"n": "1"}]
    code, result, _ = copied("verify")
    assert code == 2 and result["tables"]["spans"] == int(rows("SELECT count() AS n FROM spans")[0]["n"]) - 1
    put("spans", {"project_id": P1, "trace_id": "new", "span_id": "new", "id": "new", "start_time": "2026-12-02 00:00:00.000000", "_version": 2, "attributes": {}, "is_deleted": 1})
    assert copied("verify")[0] == 0


def test_the_source_must_be_at_rest(stores, copied):
    stores.change("INSERT INTO system_mutations VALUES (0)")
    code, _, err = copied("freeze")
    assert code == 3 and "mutations" in err
    stores.change("DELETE FROM system_mutations")
    assert copied("freeze")[0] == 0
    # populate and cutover need the catch-up after the freeze.
    assert copied("populate")[0] == 3
    assert copied("catchup")[0] == copied("populate")[0] == 0
    stores.insert("spans", span(80))
    assert copied("cutover")[0] == 3
    assert copied("verify")[0] == 2


def test_rows_without_a_way_stop_the_run(stores, run):
    stores.create("customer_notes", {"id": "String"}, engine="MergeTree", key="id")
    stores.insert("customer_notes", {"id": "1"})
    code, result, _ = run("preflight")
    assert code == 3 and "customer_notes: 1 rows and no route" in result["checks"]["tables"]["error"]
    assert run("backfill")[0] == 3
    code, result, _ = run("--accept-loss", "customer_notes", "backfill")
    assert code == 0 and result["accepted_loss"] == {"customer_notes": 1}
    stores.change("UPDATE trajectory_items SET content = 'lost'")
    stores.insert("spans", span(61, _version=1_799_000_000_000_000_000, input_item_hashes=["h" * 32], item_scope_id="scope", payload_encoding="items_v1",
                                payload_envelope='{"v": 2, "in": {"g": ["", ""], "r": "m", "x": "00"}}'))
    code, _, err = run("--accept-loss", "customer_notes", "catchup")
    assert code == 1 and "checksum" in err


def test_postgres_is_not_passed_over_in_silence(copied):
    code, result, _ = copied("preflight", postgres=True)
    assert code == 3 and "TRAJECTDB_PG_DSN" in result["checks"]["postgres"]["error"]
    code, result, _ = copied("verify", postgres=True)
    assert code == 3 and result["status"] == "NOT_RUN" and levels(result)["V6"]["status"] == "NOT_RUN"


def test_a_server_with_keys(tmp_path, monkeypatch, capsys):
    """As every production store has: the key is sent, and never shown."""
    shutil.rmtree(DATA, ignore_errors=True)
    mock = MockClickHouse(password=SECRET)
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", SECRET)
    monkeypatch.delenv("TRAJECTDB_ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("TRAJECTDB_PG_DSN", raising=False)
    where = ["--state-dir", str(tmp_path / "state"), "--source-url", mock.url, "--target-url", f"http://127.0.0.1:{PORT}", "--skip-postgres=test"]
    try:
        with trajectdb(tmp_path / "server.log", TRAJECTDB_API_KEYS="admin:right-key-1"):
            seed(mock)
            monkeypatch.setenv("TRAJECTDB_API_KEY", "wrong-key-2")
            assert [main([*where, phase]) for phase in ("schema", "preflight", "backfill", "verify")] == [1, 3, 1, 1]
            monkeypatch.setenv("TRAJECTDB_API_KEY", "right-key-1")
            assert [main([*where, phase]) for phase in ("schema", "preflight", "backfill", "verify")] == [0, 0, 0, 0]
    finally:
        mock.close()
        shutil.rmtree(DATA, ignore_errors=True)
    said = "".join(capsys.readouterr()) + (tmp_path / "state" / "migration_state.sqlite").read_bytes().decode("latin-1")
    assert not any(secret in said for secret in ("right-key-1", "wrong-key-2", SECRET))


def test_bulk_convert_makes_the_same_spans(stores, run, tmp_path):
    out = tmp_path / "bulk"
    code, result, err = run("--trajectdb-binary", str(BINARY), "--mode", "bulk", "--bulk-out-dir", str(out), "--shards", "2", "--cutoff-ts", "2027-01-01T00:00:00Z", "backfill")
    assert code == 0, err
    assert result["spans"] == 67 and sum(result["per_shard"]) == 67
    code, _, err = run("--trajectdb-binary", str(BINARY), "--mode", "bulk", "--bulk-out-dir", str(tmp_path / "b"), "--cutoff-ts", "2027-01-01T00:00:00Z", "--broadcast-tables", "default", "backfill")
    assert code == 1 and "needs TrajectDB 1.14.10" in err


@pytest.mark.parametrize("command", ["preflight", "schema", "backfill", "catchup", "freeze", "verify", "populate", "cutover", "smoke", "rollback", "decommission"])
def test_no_phase_passes_without_its_stores(tmp_path, monkeypatch, capsys, command):
    for name in ("CLICKHOUSE_URL", "TRAJECTDB_URL"):
        monkeypatch.delenv(name, raising=False)
    assert main(["--state-dir", str(tmp_path), command]) == 3
    out, err = capsys.readouterr()
    assert "PASS" not in out and "refused" in err
    if command in ("backfill", "verify", "cutover"):  # One store is not enough either.
        assert main(["--state-dir", str(tmp_path), "--target-url", "http://127.0.0.1:1", command]) == 3


def test_nothing_compared_is_never_a_pass(tmp_path, capsys):
    where = ["--state-dir", str(tmp_path / "state"), "--fixtures", str(tmp_path), "--levels"]
    assert main([*where, "V1", "verify"]) == 3
    for name in ("source", "target"):
        (tmp_path / f"{name}.jsonl").write_text("")
    assert main([*where, "V1", "verify"]) == 3
    for name in ("source", "target"):
        (tmp_path / f"{name}.jsonl").write_text(json.dumps({"id": "1", "project_id": "p", "timestamp": "2026-01-01"}) + "\n")
    assert main([*where, "V5", "verify"]) == main([*where, "V6", "verify"]) == main([*where, "", "verify"]) == 3
    assert main([*where, "V1,V2,V3,V4", "verify"]) == 0
    capsys.readouterr()
