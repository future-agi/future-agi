"""The way back: an export of ``rollback`` into the legacy ClickHouse."""

import json
import time

import pytest

from futureagi_migrate.cli import main
from futureagi_migrate.journal import StateJournal
from futureagi_migrate.restore_rows import STASH_ATTRIBUTE, clickhouse_span_row, clickhouse_time, clickhouse_value
from futureagi_migrate.rollback import export_reverse_delta
from futureagi_migrate.rows import epoch_ns, legacy_span_row
from futureagi_migrate.tests.mock_clickhouse import MockClickHouse
from futureagi_migrate.tests.test_live_end_to_end_migration import (  # noqa: F401
    EVAL, ORG, P1, P2, PORT, SPAN_COLUMNS, TIME, UUID, feedback, put, rows, run, seed, span, stores, trace_id, with_schema,
)

# After the versions of the seeds, but for the three that lie in 2027.
CUT = 1_798_500_000_000_000_000
AFTER = CUT + 5_000_000_000


def sid(n):
    return f"{n:016x}"


# -- one row ---------------------------------------------------------------------


def exported(n=1, **fields):
    """What TrajectDB shows of a migrated span: one map for all attributes."""
    row = legacy_span_row({name: value for name, value in span(n).items() if not name.startswith(("payload", "item_scope")) and not name.endswith("hashes")})
    shown = {**json.loads(row["resource_attrs"]), **row["attrs_number"], **{k: bool(v) for k, v in row["attrs_bool"].items()}, **row["attrs_string"],
             "plan": "pro", "service_name": "svc", "_version": row["_version"], "is_deleted": False}
    return {
        **{name: row[name] for name in ("project_id", "trace_id", "span_id", "id", "parent_span_id", "name", "observation_type", "service_name", "status", "status_message", "model",
                                        "provider", "operation_name", "org_id", "input", "output", "tags", "events", "resource_attrs", "attributes_extra", "metadata", "cost_usd")},
        "start_ns": str(epoch_ns(row["start_time"])), "end_ns": str(epoch_ns(row["end_time"])), "duration_ms": 60_530.865, "input_tokens": str(row["input_tokens"]),
        "output_tokens": str(row["output_tokens"]), "total_tokens": str(row["total_tokens"]), "attributes": shown, "environment": "default", "release": "",
        "prompt_version": "", "_version": str(row["_version"]), "ingested_at_ns": str(row["ingested_at_ns"]), "is_deleted": 0, **fields,
    }


def test_a_span_comes_back_in_its_old_columns():
    was, back = {**span(1), "parent_span_id": ""}, clickhouse_span_row(  # It was all zeros, which says none.
exported(1), SPAN_COLUMNS)
    same = ("project_id", "trace_id", "id", "parent_span_id", "name", "observation_type", "service_name", "start_time", "end_time", "latency_ms", "org_id", "status",
            "status_message", "model", "provider", "prompt_tokens", "completion_tokens", "total_tokens", "cost", "attrs_string", "attrs_number", "attrs_bool", "metadata",
            "input", "output", "created_at", "is_deleted", "_version", "end_user_id", "trace_session_id", "prompt_label_id")
    assert {name: back.get(name) for name in same} == {name: was[name] for name in same}
    assert back["resource_attrs"] == {"service.name": "svc"} and json.loads(back["attributes_extra"]) == json.loads(was["attributes_extra"])
    assert json.loads(back["tags"]) == ["a", "b"]
    [event] = json.loads(back["span_events"])
    assert event == {"name": "retry", "timestamp": "2026-12-01 10:00:00.000001", "attributes": {"try": 1}}
    assert set(back) <= set(SPAN_COLUMNS)


def test_the_names_and_marks_of_the_migration_go():
    shown = exported(1)["attributes"]
    row = exported(1, attributes={**shown, "attr.project_id": P2, "attr.fi.is_root": "0", "mine": 1.5, "plan": "another"},
                   resource_attrs='{"service.name": "svc", "attr.id": "x"}', attributes_extra='{"attr.is_deleted": 1, "deep": [1]}')
    back = clickhouse_span_row(row, SPAN_COLUMNS)
    assert back["attrs_string"]["project_id"] == P2 and back["project_id"] == P1
    # A sender's own mark does not come back as the server's.
    assert back["attrs_string"]["attr.fi.is_root"] == "0" and not {"fi.is_root", "fi.tags", "id", "input"} & set(back["attrs_string"])
    assert back["resource_attrs"] == {"service.name": "svc", "id": "x"} and json.loads(back["attributes_extra"]) == {"is_deleted": 1, "deep": [1]}
    assert back["attrs_number"]["mine"] == 1.5 and back["attrs_string"]["plan"] == "another"


def test_what_had_no_column_in_trajectdb_is_unpacked():
    kept = {"prompt_label_id": EVAL, "end_time": "2026-11-01 00:00:00.000000", "not_finite": {"score": "inf", "x": "nan or inf"}}
    shown = {**exported(1)["attributes"], "gen_ai.usage.total_tokens": 999}
    back = clickhouse_span_row(exported(1, attributes=shown, attributes_extra=json.dumps({"fi.legacy": kept}), metadata="a word"), SPAN_COLUMNS)
    assert back["prompt_label_id"] == EVAL and back["end_time"] == kept["end_time"] and back["total_tokens"] == 999
    assert back["attrs_number"]["score"] == "inf" and back["attrs_number"]["x"] == "nan"
    assert back["metadata"] == {} and back["attrs_string"]["metadata"] == "a word" and back["attributes_extra"] == "{}"


def test_wrapped_and_legacy_tags_and_numeric_events_round_trip():
    # Wrapped {"values": [...]} tags round-trip as a clean JSON list in ClickHouse.
    wrapped_row = legacy_span_row({
        **{k: v for k, v in span(1).items() if not k.startswith(("payload", "item_scope")) and not k.endswith("hashes")},
        "tags": '{"values": ["prod", {"name": "vip"}]}',
        "span_events": '[{"name": "ns", "timestamp": 1796119200123456789, "attributes": {"k": "v"}}]',
    })
    back_wrapped = clickhouse_span_row(exported(1, tags=wrapped_row["tags"], events=wrapped_row["events"]), SPAN_COLUMNS)
    assert json.loads(back_wrapped["tags"]) == ["prod", "vip"]
    assert json.loads(back_wrapped["span_events"]) == [
        {"name": "ns", "timestamp": "2026-12-01 10:00:00.123456", "attributes": {"k": "v"}}
    ]

    # Unexpected dict tags preserved under fi.legacy round-trip back to the original object.
    back_odd = clickhouse_span_row(
        exported(1, tags=[], attributes_extra=json.dumps({"fi.legacy": {"tags": {"legacy": 1}}})),
        SPAN_COLUMNS,
    )
    assert json.loads(back_odd["tags"]) == {"legacy": 1}

    # If post-cutover edits populated tags in TrajectDB, those edits win over stale fi.legacy tags.
    back_edited = clickhouse_span_row(
        exported(1, tags=["edited"], attributes_extra=json.dumps({"fi.legacy": {"tags": {"legacy": 1}}})),
        SPAN_COLUMNS,
    )
    assert json.loads(back_edited["tags"]) == ["edited"]

    # An exported row whose tags field is itself wrapped {"values": [...]} is unwrapped cleanly.
    back_export_wrapped = clickhouse_span_row(exported(1, tags={"values": ["x", "y"]}), SPAN_COLUMNS)
    assert json.loads(back_export_wrapped["tags"]) == ["x", "y"]


def test_what_the_old_table_has_no_place_for_is_kept_and_not_dropped():
    row = exported(1, workspace_id=EVAL, release="1.2", trace_session_id="no uuid", observation_type="CUSTOM")
    back = clickhouse_span_row(row, SPAN_COLUMNS)
    assert json.loads(back["attributes_extra"])[STASH_ATTRIBUTE] == {"workspace_id": EVAL, "release": "1.2", "trace_session_id": "no uuid"}
    assert back["trace_session_id"] is None and back["observation_type"] == "unknown"
    newer = clickhouse_span_row(row, {**SPAN_COLUMNS, "workspace_id": "Nullable(UUID)", "release": "String", "environment": "String"})
    assert (newer["workspace_id"], newer["release"], newer["environment"]) == (EVAL, "1.2", "default")


def test_two_ways_to_write_one_path_do_not_stop_the_row():
    """ClickHouse 25.3: "Duplicate path found during parsing JSON object: a.b"."""
    both = {"tier": 2, "a.b": 1, "a": {"b": 3, "c": {}}}
    back = clickhouse_span_row(exported(1, metadata=json.dumps(both)), SPAN_COLUMNS)
    assert back["metadata"] == {"tier": 2, "a.b": 3, "a.c": {}} and json.loads(back["attributes_extra"])[STASH_ATTRIBUTE] == {"metadata": both}
    # And of a name beside one below it, it takes both and shows one.
    back = clickhouse_span_row(exported(1, resource_attrs='{"service": "flat", "service.name": "svc"}'), SPAN_COLUMNS)
    assert json.loads(back["attributes_extra"])[STASH_ATTRIBUTE] == {"resource_attrs": {"service": "flat", "service.name": "svc"}}


@pytest.mark.parametrize("value, kind, out", [
    ("", "Nullable(UUID)", None), ("", "LowCardinality(Nullable(String))", None), (None, "String", ""), ("7", "UInt64", 7), (None, "Int32", 0),
    ("1796169601000005000", TIME, "2026-12-02 00:00:01.000005"), ("2026-12-02 00:00:01", "SimpleAggregateFunction(min, DateTime64(3, 'UTC'))", "2026-12-02 00:00:01.000"),
    (P1.upper(), "UUID", P1), ('{"x": null}', "Map(String, Nullable(Float64))", {"x": None}), (None, "Array(Float32)", []), ({"a": 1}, "String", '{"a": 1}'),
])
def test_a_value_as_its_column_takes_it(value, kind, out):
    assert clickhouse_value(value, kind, "c") == out


@pytest.mark.parametrize("value, kind", [(1 << 31, "Int32"), (-1, "UInt8"), ("p", "UUID"), ("", "UUID"), ("soon", TIME), (None, TIME)])
def test_a_value_clickhouse_would_change_is_refused(value, kind):
    with pytest.raises(ValueError):
        clickhouse_value(value, kind, "c")


def test_a_time_is_cut_and_never_rounded():
    assert clickhouse_time(1_999_999_999) == "1970-01-01 00:00:01.999999" and clickhouse_time(1_999_999_999, 0) == "1970-01-01 00:00:01"


# -- the export is checked first ---------------------------------------------------


class Reader:
    def __init__(self, tables):
        self.tables = tables

    def rows_after(self, t_cut_ns, table=None):
        return self.tables[table]

    def is_whole(self, t_cut_ns, table):
        return False


DESCRIBED = {
    "spans": {"engine": "Native", "key": ["project_id", "start_ns"], "columns": {"project_id": "String"}},
    "deleted_traces": {"engine": "MergeTree", "key": ["project_id", "trace_id"], "columns": {"project_id": "String", "trace_id": "String"}},
}


def an_export(path, *spans, gone=(), others=()):
    export_reverse_delta(
        Reader({"spans": spans, "deleted_traces": others}), t_cut_ns=CUT, tables=["spans", "deleted_traces"], output_dir=path,
        deleted=lambda table: gone if table == "spans" else (), described=DESCRIBED,
    )
    return path


@pytest.fixture
def legacy(monkeypatch):
    for name in ("CLICKHOUSE_URL", "TRAJECTDB_URL", "TRAJECTDB_PG_DSN", "CLICKHOUSE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    mock = MockClickHouse()
    seed(mock)
    yield mock
    mock.close()


@pytest.fixture
def back(legacy, tmp_path, capsys):
    """``rollback-apply`` alone needs no TrajectDB."""
    def call(*args, state="state"):
        code = main(["--state-dir", str(tmp_path / state), "--source-url", legacy.url, "--rollback-dir", str(tmp_path / "back"), *args, "rollback-apply"])
        out, err = capsys.readouterr()
        return code, json.loads(out) if out.strip() else {}, err

    return call


def live(mock, n):
    return [dict(row) for row in mock.db.execute('SELECT * FROM "spans__final" WHERE id = ?', (sid(n),)).fetchall()]


def damage(path, how):
    file, manifest = path / "spans.jsonl", path / "rollback_receipt.json"
    told = json.loads(manifest.read_text())
    if how == "a changed byte":
        file.write_bytes(file.read_bytes().replace(b"step 100", b"step 900"))
    elif how == "a row less":
        file.write_bytes(b"".join(file.read_bytes().splitlines(keepends=True)[:-1]))
    elif how == "no file":
        file.unlink()
    elif how == "a changed file of another table":
        (path / "deleted_traces.jsonl").write_text("{}\n")
    elif how == "a wrong count":
        manifest.write_text(json.dumps({**told, "rows": {**told["rows"], "spans": 5}}))
    elif how == "a file without a hash":
        told["sha256"].pop("spans.deleted.jsonl")
        manifest.write_text(json.dumps(told))
    elif how == "an older form":
        manifest.write_text(json.dumps({k: v for k, v in {**told, "schema": "futureagi.rollback.v2"}.items() if k != "tables"}))
    elif how == "not verified":
        manifest.write_text(json.dumps({**told, "verified": False}))
    elif how == "no manifest":
        manifest.unlink()
    elif how == "a manifest that is cut off":
        manifest.write_text(manifest.read_text()[:40])
    elif how == "a link":
        file.rename(path / "elsewhere")
        file.symlink_to(path / "elsewhere")


@pytest.mark.parametrize("how, said", [
    ("a changed byte", "SHA-256"), ("a row less", "SHA-256"), ("no file", "missing"), ("a changed file of another table", "deleted_traces.jsonl"), ("a wrong count", "manifest says 5"),
    ("a file without a hash", "hash and a count"), ("an older form", "run `rollback` again"), ("not verified", "verified"), ("no manifest", "no finished export"),
    ("a manifest that is cut off", "cannot be read"), ("a link", "missing"),
])
def test_a_damaged_export_is_refused_before_clickhouse_is_asked(legacy, back, tmp_path, how, said):
    gone = {"project_id": P1, "trace_id": trace_id(0), "id": sid(1), "start_time": span(1)["start_time"], "_version": span(1)["_version"]}
    an_export(tmp_path / "back", exported(100), exported(101), gone=[gone])
    damage(tmp_path / "back", how)
    for option in ("--confirm-restore", "--dry-run"):
        code, result, err = back(option)
        assert code == 3 and said in err and not result
    assert legacy.queries == []


def test_another_export_than_the_journal_knows_is_refused(legacy, back, tmp_path):
    an_export(tmp_path / "back", exported(100))
    (tmp_path / "state").mkdir()
    journal = StateJournal(tmp_path / "state" / "migration_state.sqlite")
    journal.receipt("rollback", {"executed": True, "sha256": {"spans.jsonl": "0" * 64}, "t_cut_ns": CUT})
    journal.close()
    code, _, err = back("--confirm-restore")
    assert code == 3 and "journal" in err and legacy.queries == []


def test_it_writes_only_when_told_to(legacy, back, tmp_path):
    an_export(tmp_path / "back", exported(100))
    code, _, err = back()
    assert code == 3 and "--confirm-restore" in err and legacy.queries == []
    code, result, _ = back("--dry-run")
    assert code == 0 and result["status"] == "WOULD_RESTORE" and result["inserted"] == 1 and result["executed"] is False
    assert not legacy.inserts and not live(legacy, 100)
    code, result, _ = back("--confirm-restore")
    assert code == 0 and result["status"] == "RESTORED" and result["legacy_store_written"] is True and len(live(legacy, 100)) == 1


def test_a_store_that_is_not_there_or_not_the_right_one_is_refused(legacy, back, tmp_path):
    an_export(tmp_path / "back", exported(100), others=[{"project_id": P1, "trace_id": "t"}])
    code, _, err = back("--confirm-restore")
    assert code == 3 and "ClickHouse has no table deleted_traces" in err and "--accept-loss" in err and not legacy.inserts
    code, result, err = back("--confirm-restore", "--accept-loss", "deleted_traces")
    assert code == 0 and result["accepted_loss"] == {"deleted_traces": 1}, err
    assert back("--confirm-restore", "--accept-loss", "spans")[0] == 3
    # Shared source-only --accept-loss (e.g. a ClickHouse backup table) is accepted without waiving TrajectDB-only tables.
    legacy.create("spans_pre_ch25_backup", {"id": "String"}, engine="MergeTree", key="id")
    legacy.insert("spans_pre_ch25_backup", {"id": "b1"})
    code, _, err = back("--confirm-restore", "--accept-loss", "spans_pre_ch25_backup")
    assert code == 3 and "ClickHouse has no table deleted_traces" in err
    code, result, err = back("--confirm-restore", "--accept-loss", "spans_pre_ch25_backup", "--accept-loss", "deleted_traces")
    assert code == 0 and result["accepted_loss"] == {"deleted_traces": 1}, err
    code, _, err = back("--confirm-restore", "--accept-loss", "totally_unknown_typo", "--accept-loss", "deleted_traces")
    assert code == 3 and "totally_unknown_typo" in err
    legacy.change("UPDATE system_tables SET engine = 'MergeTree' WHERE name = 'spans'")
    code, _, err = back("--confirm-restore", "--accept-loss", "deleted_traces")
    assert code == 3 and "keeps every version" in err
    assert main(["--state-dir", str(tmp_path / "s"), "--source-url", "http://127.0.0.1:1", "--retries", "0", "--rollback-dir", str(tmp_path / "back"), "--confirm-restore", "rollback-apply"]) == 1


def test_a_row_without_a_place_stops_it_before_the_first_write(legacy, back, tmp_path):
    an_export(tmp_path / "back", exported(100), exported(101, project_id="p"), exported(102, input_tokens=str(1 << 40)))
    code, _, err = back("--confirm-restore")
    assert code == 3 and "2 rows" in err and "project_id is not a UUID" in err and "does not fit" in err and not legacy.inserts
    code, result, err = back("--confirm-restore", "--max-unrestorable-rows", "2")
    assert code == 0 and result["unrestorable"]["rows"] == 2, err
    assert result["tables"]["spans"] | {"exported": 3, "inserted": 1, "rejected": 2, "already_there": 0} == result["tables"]["spans"]


def test_a_changed_type_or_start_leaves_no_second_copy(legacy, back, tmp_path):
    """The old sorting key has the type, the service and the hour in it."""
    changed = exported(5, observation_type="tool", name="now a tool", start_ns=str(epoch_ns("2026-12-03 15:00:00.000001")), _version=str(AFTER), ingested_at_ns=str(AFTER))
    assert len(live(legacy, 5)) == 1
    an_export(tmp_path / "back", changed)
    code, result, err = back("--confirm-restore")
    assert code == 0 and result["tables"]["spans"]["replaced"] == 1, err
    [row] = live(legacy, 5)
    assert (row["name"], row["observation_type"], row["start_time"], row["_version"]) == ("now a tool", "tool", "2026-12-03 15:00:00.000001", AFTER)
    assert back("--confirm-restore")[1]["inserted"] == 0 and len(live(legacy, 5)) == 1


def test_a_lost_answer_and_a_busy_server_store_nothing_twice(legacy, back, tmp_path):
    an_export(tmp_path / "back", *(exported(n) for n in range(100, 110)))
    count = lambda: legacy.db.execute("SELECT count(*) FROM spans").fetchone()[0]  # noqa: E731
    before = count()
    legacy.lose_answers = 2
    code, result, err = back("--confirm-restore", "--batch-rows", "4")
    assert code == 0 and result["inserted"] == 10, err
    assert count() == before + 10
    legacy.fail_next = 2
    assert back("--confirm-restore")[1]["inserted"] == 0 and count() == before + 10


def test_a_later_state_in_clickhouse_stays(legacy, back, tmp_path):
    """After a finished restore the old release goes on writing."""
    gone = {"project_id": P1, "trace_id": trace_id(0), "id": sid(1), "start_time": span(1)["start_time"], "_version": span(1)["_version"]}
    an_export(tmp_path / "back", exported(100, _version=str(AFTER)), gone=[gone])
    code, result, _ = back("--confirm-restore")
    assert code == 0 and result["deleted"] == 1 and not live(legacy, 1)
    legacy.insert("spans", span(100, name="later", _version=AFTER + 10**12), span(1, name="again", _version=AFTER + 10**12))
    code, result, _ = back("--confirm-restore")
    assert code == 0 and result["inserted"] == result["deleted"] == 0 and result["tables"]["spans"]["kept_newer"] == 1
    assert live(legacy, 100)[0]["name"] == "later" and live(legacy, 1)[0]["name"] == "again"


# -- both stores ---------------------------------------------------------------------


def final(mock, table):
    return [dict(row) for row in mock.db.execute(f'SELECT * FROM "{table}__final"').fetchall()]


def test_everything_since_the_cutover_goes_back(stores, run, tmp_path):  # noqa: F811
    # These seeds have a version after today; this is about what comes after the cutover.
    stores.change("DELETE FROM spans WHERE _version >= 1799000000000000000")
    for phase in ("backfill", "freeze", "catchup", "populate", "verify", "cutover"):
        code, result, err = run(phase)
        assert code == 0, err + json.dumps(result)
    before = {row["id"]: row for row in final(stores, "spans")}
    now = time.time_ns()
    base = {"project_id": P1, "is_deleted": 0, "ingested_at_ns": now, "attributes": {}}
    # A new span, as the new release writes one, and a changed one.
    put("spans", {**base, "trace_id": trace_id(500), "span_id": "aa" * 8, "id": "aa" * 8, "name": "new", "observation_type": "llm", "service_name": "svc2", "start_time": "2026-12-30 23:59:59.999999",
                  "end_time": "2026-12-31 00:00:01.000000", "input_tokens": 7, "output_tokens": 5, "cost_usd": 0.25, "status": "ERROR", "status_message": "it broke", "tags": ["x"], "model": "m",
                  "input": "in", "output": "out", "metadata": '{"tier": 2}', "resource_attrs": '{"service.name": "svc2"}', "_version": now,
                  "events": [{"name": "e", "timestamp_ns": 1_796_119_200_000_001_000, "attributes": {"k": "v"}}],
                  "attrs_string": {"region": "us", "attr.org_id": "sent", "fi.is_root": "1", "fi.tags": '["x"]', "project_id": P1}, "attrs_number": {"score": 0.5}, "attrs_bool": {"ok": True}})
    [old] = rows(f"SELECT * FROM spans WHERE span_id = '{sid(2)}'")
    put("spans", {**base, "project_id": old["project_id"], "trace_id": old["trace_id"], "span_id": sid(2), "id": sid(2), "start_ns": int(old["start_ns"]), "end_ns": int(old["end_ns"]), "name": "renamed",
                  "observation_type": "agent", "service_name": "svc", "_version": now + 1, "status": "OK", "input_tokens": 1, "output_tokens": 2})
    # The new release erases a trace, and deletes one span.
    purged = {n for n in range(10, 15)}
    from futureagi_migrate.tests.test_live_end_to_end_migration import target
    target(f"PURGE TRACE '{trace_id(2)}'")
    [gone] = rows(f"SELECT project_id, trace_id, start_ns FROM spans WHERE span_id = '{sid(1)}'")
    put("spans", {**base, **gone, "span_id": sid(1), "id": sid(1), "start_ns": int(gone["start_ns"]), "_version": now + 2, "is_deleted": 1})
    # Tags saved, changed and deleted.
    tag = {"entity_type": "trace", "project_id": P1, "organization_id": ORG, "is_deleted": 0}
    put("saved_tags", {**tag, "entity_id": "new", "tags": '["n"]', "version": now})
    put("saved_tags", {**tag, "entity_id": trace_id(0), "tags": '["changed"]', "version": now})
    put("saved_tags", {**tag, "entity_id": trace_id(1), "tags": "[]", "version": now, "is_deleted": 1})
    # A trace renamed; a feedback embedded again under a new id; one deleted.
    [trace] = rows(f"SELECT * FROM curated_traces FINAL WHERE trace_id = '{trace_id(4)}'")
    put("curated_traces", {**trace, "name": "Renamed", "version": now})
    [vector] = rows("SELECT * FROM feedbacks FINAL WHERE item_key = 'f1:question'")
    again = "00000000-0000-4000-9000-0000000000aa"
    put("feedbacks", {**vector, "id": again, "vector": [0.25, 0.5, 0.75], "_version": time.time_ns()})
    [dead] = rows("SELECT * FROM feedbacks FINAL WHERE item_key = 'f2:question'")
    put("feedbacks", {**dead, "is_deleted": 1, "_version": time.time_ns()})
    code, result, err = run("rollback")
    assert code == 0 and result["status"] == "EXPORTED_NOT_RESTORED", err
    assert result["rows"]["spans"] == 2 and result["deleted"]["spans"] == 1 + len(purged & {int(i, 16) for i in before})
    assert not stores.inserts

    code, result, err = run("--dry-run", "rollback-apply")
    assert code == 0 and result["status"] == "WOULD_RESTORE" and not stores.inserts, err
    planned = {name: (t["inserted"], t["deleted"]) for name, t in result["tables"].items()}
    stores.lose_answers = 1
    code, result, err = run("--confirm-restore", "rollback-apply")
    assert code == 0 and result["status"] == "RESTORED" and result["known_to_the_journal"], err
    assert {name: (t["inserted"], t["deleted"]) for name, t in result["tables"].items()} == planned
    assert planned["spans"] == (2, 6) and planned["saved_tags"] == (2, 1) and planned["feedbacks"] == (1, 1) and planned["curated_traces"] == (1, 0)

    spans = {row["id"]: row for row in final(stores, "spans")}
    assert set(spans) == set(before) - {sid(1), *(sid(n) for n in purged)} | {"aa" * 8}
    assert len(final(stores, "spans")) == len(spans)
    untouched = set(spans) - {"aa" * 8, sid(2)}
    assert {i: spans[i] for i in untouched} == {i: before[i] for i in untouched}
    new = spans["aa" * 8]
    assert (new["start_time"], new["end_time"], new["latency_ms"]) == ("2026-12-30 23:59:59.999999", "2026-12-31 00:00:01.000000", 1000)
    assert (new["prompt_tokens"], new["completion_tokens"], new["total_tokens"], new["cost"], new["_version"]) == (7, 5, 12, 0.25, now)
    assert (new["status"], new["status_message"], new["name"], new["input"], new["output"], json.loads(new["tags"])) == ("ERROR", "it broke", "new", "in", "out", ["x"])
    assert json.loads(new["attrs_string"]) == {"region": "us", "org_id": "sent"} and json.loads(new["attrs_number"]) == {"score": 0.5} and json.loads(new["attrs_bool"]) == {"ok": 1}
    assert json.loads(new["metadata"]) == {"tier": 2} and json.loads(new["span_events"])[0]["attributes"] == {"k": "v"}
    assert (spans[sid(2)]["name"], spans[sid(2)]["observation_type"], spans[sid(2)]["_version"]) == ("renamed", "agent", now + 1)
    marks = {row["id"]: row for row in stores.db.execute("SELECT id, is_deleted, _version, observation_type FROM spans WHERE is_deleted = 1").fetchall()}
    assert marks[sid(1)]["_version"] == before[sid(1)]["_version"] + 1 and marks[sid(1)]["observation_type"] == before[sid(1)]["observation_type"]
    assert {row["entity_id"]: row["tags"] for row in final(stores, "saved_tags")} == {"new": '["n"]', trace_id(0): '["changed"]', trace_id(2): '["vip"]'}
    assert {row["id"]: row["name"] for row in final(stores, "traces")}[trace_id(4)] == "Renamed"
    vectors = {row["id"]: json.loads(row["vector"]) for row in final(stores, "feedbacks") if not row["deleted"]}
    assert vectors[again] == [0.25, 0.5, 0.75] and feedback(1)["id"] not in vectors and feedback(2)["id"] not in vectors and len(vectors) == 7
    meta = next(row for row in final(stores, "feedbacks") if row["id"] == again)
    assert dict(zip(json.loads(meta["metadata.key"]), json.loads(meta["metadata.value"])))["organization_id"] == ORG

    # Again, and again from a journal that never saw it: nothing is left to do.
    written, first = len(stores.inserts), result["first_restored_at_ns"]
    code, result, _ = run("--confirm-restore", "rollback-apply")
    assert code == 0 and (result["inserted"], result["deleted"], result["first_restored_at_ns"]) == (0, 0, first)
    assert result["rows"] == sum(t["already_there"] for t in result["tables"].values()) and len(stores.inserts) == written
    assert run("report")[1]["receipts"][-1]["name"] == "rollback-apply"
    # The comparison made for the migration calls both stores equal again.
    code, result, err = run("verify")
    assert code == 0, err + json.dumps(result, indent=1)
    # An export after it would take what the old release writes for deleted.
    code, _, err = run("rollback")
    assert code == 3 and "written to since the cutover" in err
