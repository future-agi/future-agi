"""Spans converted in several processes: the same copy, and one journal."""

import json
import os
import pathlib
import pickle
import subprocess
import sys

import pytest

from futureagi_migrate.adapters import ClickHouseSource, Credentials, TrajectDBTarget, encoded
from futureagi_migrate.engine import Unit
from futureagi_migrate.journal import StateJournal
from futureagi_migrate.parallel import PART_BYTES, Done, Part, Work, copy_part, parts_of, parts_of_hours, process_count, stage_rows
from futureagi_migrate.phases import _groups, expected_schema
from futureagi_migrate.rows import ROOT_MARK, TAGS_MARK, epoch_ns, legacy_span_row, shard_span_row
from futureagi_migrate.schema import DEFAULT_SCHEMA_DIR
from futureagi_migrate.tests import test_live_end_to_end_migration as live
from futureagi_migrate.tests.test_live_end_to_end_migration import (  # noqa: F401
    BINARY, DATA, P1, P2, PORT, SECRET, levels, rows, run, span, stores, trace_id, trajectdb, with_schema,
)
from futureagi_migrate.tests.test_live_old_rows_and_scale import SECRET_TEXT, bad_spans, quarantined, sid

BULK = ("--trajectdb-binary", str(BINARY), "--cutoff-ts", "2027-01-01T00:00:00Z")


def test_the_number_of_processes():
    assert process_count("3") == 3 and process_count(1) == 1 and 1 <= process_count("auto") <= 16
    for bad in ("0", "-1", "65", "many", ""):
        with pytest.raises(ValueError, match="--processes"):
            process_count(bad)


@pytest.mark.parametrize("n, of", [(0, 1), (10, 1), (11, 2), (95, 10), (10**9, 86_400)])
def test_the_parts_of_a_day_are_the_day(n, of):
    unit = Unit(P1, "2026-12-05")
    parts = parts_of(unit, n, 10)
    assert len(parts) == of and {part.name for part in parts} == {unit.name}
    edges = [part._edges() for part in parts]
    assert edges[0][0] == epoch_ns("2026-12-05") and edges[-1][1] == epoch_ns("2026-12-06")
    assert all(a[1] == b[0] and a[0] < a[1] for a, b in zip(edges, edges[1:]))
    if of == 1:  # A whole day asks as it did before there were parts.
        assert (parts[0].source_where(), parts[0].target_where()) == (unit.source_where(), unit.target_where())
    if of == 2:
        assert parts[1].source_where().endswith("start_time >= '2026-12-05 12:00:00.000000' AND start_time < '2026-12-06 00:00:00.000000'")
        assert parts[0].target_where().endswith(f"start_ns >= {edges[0][0]} AND start_ns < {edges[0][1]}")


def test_small_days_share_a_file_and_large_ones_have_their_own():
    small, large = [Unit(P1, f"2026-12-{day:02d}") for day in range(1, 21)], Unit(P2, "2026-12-01")
    sizes = {**dict.fromkeys(small, 10), large: 1000}
    groups = _groups([part for unit, n in sizes.items() for part in parts_of(unit, n, 100)], sizes, 100)
    assert [number for number, _ in groups] == list(range(len(groups)))
    assert sum(len(parts) for _, parts in groups) == 30 and [len(parts) for _, parts in groups] == [10, 10] + [1] * 10


def test_byte_aware_parts_and_groups_split_heavy_days_and_single_hour_spikes():
    heavy = Unit(P1, "2026-12-05")
    gib = 1024**3
    # 43,000 spans * 1 MiB (~43 GiB): row budget alone gives 1 part, byte budget (256 MiB) splits into 172 parts!
    parts = parts_of(heavy, 43_000, 100_000, byte_size=43 * gib, part_bytes=PART_BYTES)
    assert len(parts) == 172
    edges = [p._edges() for p in parts]
    assert edges[0][0] == epoch_ns("2026-12-05") and edges[-1][1] == epoch_ns("2026-12-06")
    assert all(a[1] == b[0] and a[0] < a[1] for a, b in zip(edges, edges[1:]))
    # Normal day stays 1 part.
    assert len(parts_of(heavy, 10_000, 100_000, byte_size=10 * 1024**2, part_bytes=PART_BYTES)) == 1

    # Single-hour 43 GiB spike in hour 14: empty hours 0..13 & 15..23 coalesce to 1 part each,
    # hour 14 splits into 172 parts of ~256 MiB each, covering [0, 86400) contiguously.
    hourly = parts_of_hours(heavy, {14: (43_000, 43 * gib)}, part_rows=100_000, part_bytes=PART_BYTES)
    assert len(hourly) == 174
    h_parts = [p for p, _, _ in hourly]
    assert (h_parts[0].start_s, h_parts[0].end_s) == (0, 14 * 3600)
    assert (h_parts[-1].start_s, h_parts[-1].end_s) == (15 * 3600, 86400)
    assert all(14 * 3600 <= p.start_s < p.end_s <= 15 * 3600 for p in h_parts[1:-1])
    h_edges = [p._edges() for p in h_parts]
    assert h_edges[0][0] == epoch_ns("2026-12-05") and h_edges[-1][1] == epoch_ns("2026-12-06")
    assert all(a[1] == b[0] and a[0] < a[1] for a, b in zip(h_edges, h_edges[1:]))
    assert "start_time >= '2026-12-05 14:00:00.000000'" in h_parts[1].source_where()

    # _groups packs by both rows AND bytes (512 MiB ceiling -> 2 x 256 MiB parts per task, not all 10 in 1 task).
    est_rows = {p: r for p, r, _ in hourly}
    est_bytes = {p: b for p, _, b in hourly}
    groups = _groups(h_parts[:11], {heavy: 43_000}, 500_000, part_rows=est_rows, part_bytes=est_bytes, max_bytes=512 * 1024**2)
    assert len(groups) == 5 and sum(len(plist) for _, plist in groups) == 11


def test_stage_rows_encodes_each_span_once_and_rotates_by_file_bytes(tmp_path, monkeypatch):
    from futureagi_migrate import parallel as mig_parallel
    from futureagi_migrate.engine import Superseded, source_tables
    from futureagi_migrate.quarantine import Quarantine
    from futureagi_migrate.tests.mock_clickhouse import MockClickHouse

    mock = MockClickHouse()
    try:
        live.seed(mock)
        source = ClickHouseSource(mock.url, retries=0)
        tables = source_tables(source)
        sup = Superseded(source)
        calls = 0
        real_encoded = mig_parallel.encoded

        def counted_encoded(row):
            nonlocal calls
            calls += 1
            return real_encoded(row)

        monkeypatch.setattr(mig_parallel, "encoded", counted_encoded)
        stage = tmp_path / "staged"
        stage.mkdir()
        work = Work(source, tables["spans"], sup, stage=str(stage), file_rows=500_000, file_bytes=8_000, has_search_index=True, compress="none")
        journal = StateJournal(":memory:")
        try:
            done = Done()
            stage_rows(work, Quarantine(journal, limit=10), done, 0, [Part(P1, "2026-12-01", 0, 1)])
        finally:
            journal.close()
        # Exactly 2 encodes per span (1 search-index row + 1 shard row), never 3!
        assert done.rows > 5 and done.search_index_rows == done.rows
        assert calls == done.rows * 2
        # Tight file_bytes rotated output into multiple files even though file_rows=500_000!
        assert len(done.files) > 1
    finally:
        mock.close()


def test_the_stores_are_made_again_in_another_process():
    credentials = Credentials("me", "secret", "key")
    source = pickle.loads(pickle.dumps(ClickHouseSource("http://h:1", credentials, database="old", retries=2)))
    target = TrajectDBTarget("http://h:2", credentials, retries=3)
    again = pickle.loads(pickle.dumps(target))
    assert (source.url, source.database, source.retries, source._headers["Authorization"][:5]) == ("http://h:1", "old", 2, "Basic")
    assert again._headers == target._headers and again._retries == 3
    # Two processes that send the same rows must not share an Idempotency-Key.
    assert again._run != target._run


def shown():
    columns = "project_id, trace_id, span_id, name, observation_type, start_ns, end_ns, input_tokens, output_tokens, cost_usd, status, status_message, tags, events, attributes, metadata, _version"
    return sorted(json.dumps(row, sort_keys=True) for row in rows(f"SELECT {columns} FROM spans"))


def test_the_same_copy_from_several_processes(stores, run, tmp_path, monkeypatch):  # noqa: F811
    # Parts of a few spans, so that a day is shared by processes.
    monkeypatch.setattr("futureagi_migrate.parallel.parts_of", lambda unit, n: parts_of(unit, n, 5))
    wrong = bad_spans()
    stores.insert("spans", *wrong.values())
    code, result, err = run("--processes", "3", "backfill")
    assert code == 0, err
    spans = result["tables"]["spans"]
    assert spans["rows"] == 67 and spans["units_copied"] == spans["units"] and spans["superseded"] == 1
    # The rows of every process are on the one list, by name and without content.
    assert result["quarantined"]["tables"] == {"spans": len(wrong)}
    assert {entry["row"]["id"] for entry in quarantined(tmp_path)} == {row["id"] for row in wrong.values()} and SECRET_TEXT not in json.dumps(quarantined(tmp_path))
    first = shown()
    code, result, err = run("verify")
    assert code == 0, err + json.dumps(result, indent=1)
    for processes in ("1", "3"):  # Nothing left to do for either way.
        assert run("--processes", processes, "backfill")[1]["rows"] == 0
    # What changes later is found, and removed, by the processes as well.
    stores.insert("spans", span(5, name="renamed", _version=1_799_000_000_000_000_001), span(6, is_deleted=1, _version=1_799_000_000_000_000_001))
    stores.change("DELETE FROM spans WHERE id = ?", sid(7))
    code, result, err = run("--processes", "3", "catchup")
    assert code == 0 and (result["tables"]["spans"]["rows"], result["tables"]["spans"]["tombstones"]) == (1, 2), err
    assert run("verify")[0] == 0 and len(shown()) == len(first) - 2


def test_one_process_makes_what_three_make(stores, run, tmp_path):  # noqa: F811
    """Against the test above: a copy without processes, then every span sent
    again by them, which changes none."""
    assert run("backfill")[0] == 0
    one = shown()
    journal = StateJournal(tmp_path / "state" / "migration_state.sqlite")
    journal.write("DELETE FROM watermarks WHERE name LIKE 'spans:%'")
    journal.close()
    live.target("DELETE FROM spans WHERE project_id != ''")
    if rows("SELECT count() AS n FROM spans") != [{"n": "0"}]:
        pytest.fail("the spans are still there")
    code, result, err = run("--processes", "3", "backfill")
    assert code == 0 and result["tables"]["spans"]["rows"] == 67, err
    assert shown() == one


def test_an_error_in_one_process_stops_all_and_the_next_run_goes_on(stores, run, tmp_path):  # noqa: F811
    stores.break_next = "ORDER BY trace_id, id"
    code, _, err = run("--processes", "3", "backfill")
    assert code == 1 and "broke off" in err
    journal = StateJournal(tmp_path / "state" / "migration_state.sqlite")
    assert not journal.read("SELECT 1 FROM receipts WHERE name = 'backfill'")
    before = int(rows("SELECT count() AS n FROM spans")[0]["n"])
    # A part that was told to stop is no part that is done.
    assert sum(mark["done"]["n"] for _, mark in journal.watermarks("spans:") if isinstance(mark, dict) and "done" in mark) <= before
    journal.close()
    code, result, err = run("--processes", "3", "backfill")
    assert code == 0 and before + result["tables"]["spans"]["rows"] == 67, err
    assert run("verify")[0] == 0


def test_the_limit_of_rows_set_aside_is_one_for_all_processes(stores, run, tmp_path):  # noqa: F811
    stores.insert("spans", *bad_spans().values())
    code, _, err = run("--processes", "3", "--max-quarantine-rows", "2", "backfill")
    assert code == 1 and "--max-quarantine-rows is 2" in err and SECRET_TEXT not in err
    assert len(quarantined(tmp_path)) >= 3
    code, result, err = run("--processes", "3", "backfill")
    assert code == 0 and result["quarantined"]["tables"] == {"spans": len(bad_spans())}, err


def test_the_command_itself_starts_processes(stores, tmp_path):  # noqa: F811
    """As an operator runs it: a new interpreter, whose main module the
    processes must not run again."""
    package = pathlib.Path(live.__file__).parents[2]
    done = subprocess.run(
        [sys.executable, "-m", "futureagi_migrate", "--state-dir", str(tmp_path / "state"), "--source-url", stores.url, "--target-url", f"http://127.0.0.1:{PORT}",
         "--skip-postgres=test", "--processes", "2", "backfill"],
        env={**os.environ, "PYTHONPATH": str(package)}, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["tables"]["spans"]["rows"] == 67
    assert SECRET not in done.stdout + done.stderr and not (tmp_path / "state" / "migration.lock").exists()


# -- bulk ----------------------------------------------------------------------------


def staged(out):
    return sorted((line for file in (out / "staged").glob("spans-*.jsonl") for line in file.read_text().splitlines()), key=lambda line: json.loads(line)["span_id"])


def spoofed():
    """A sender's attributes with the names of the two marks."""
    return span(120, attrs_string={"fi.is_root": "1", "FI.TAGS": "[]", "region": "eu"}, parent_span_id="f" * 16, tags='["real"]')


def test_bulk_makes_shards_that_backfill_and_verify_accept(stores, run, tmp_path):  # noqa: F811
    wrong = bad_spans()
    stores.insert("spans", spoofed(), *wrong.values())
    results = {}
    for processes in ("1", "3"):
        out, cold = tmp_path / f"bulk{processes}", tmp_path / f"cold{processes}"
        code, result, err = run(*BULK, "--processes", processes, "--bulk-out-dir", str(out), "--shards", "1", "--object-store", f"file://{cold}", "--bulk-arg=--segment-rows=1000", "bulk")
        assert code == 0, err
        assert result["spans"] == sum(result["per_shard"]) == 68 and result["quarantined"]["tables"] == {"spans": len(wrong)}
        # The shards are in the cold store, each with its manifest.
        assert result["published"]["object_store"] == f"file://{cold}" and result["published"]["objects"] > 0
        assert len(list(cold.rglob("shard_0/manifests/_latest"))) == 1 and list(cold.rglob("*.tseg"))
        results[processes] = staged(out)
    assert results["1"] == results["3"]
    staged_rows = {row["span_id"]: row for row in map(json.loads, results["3"])}
    for row in staged_rows.values():
        assert row["attrs_string"][ROOT_MARK] == ("0" if row["parent_span_id"] else "1")
        assert json.loads(row["attrs_string"][TAGS_MARK]) == row["tags"]
    assert staged_rows[sid(120)]["attrs_string"]["attr.fi.is_root"] == "1" and staged_rows[sid(120)]["attrs_string"]["attr.FI.TAGS"] == "[]"


@pytest.fixture
def shards(with_schema, tmp_path, monkeypatch):  # noqa: F811
    """A server on shards that ``bulk`` made, in place of the other fixture's."""
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", SECRET)
    for name in ("CLICKHOUSE_URL", "TRAJECTDB_URL", "TRAJECTDB_API_KEY", "TRAJECTDB_ADMIN_API_KEY", "TRAJECTDB_PG_DSN"):
        monkeypatch.delenv(name, raising=False)
    mock = live.MockClickHouse(password=SECRET)
    live.seed(mock)
    yield mock
    mock.close()
    live.shutil.rmtree(DATA, ignore_errors=True)


def test_shards_are_served_and_filled_up(shards, tmp_path, capsys):
    """The whole way of a large store: bulk, serve, backfill, verify."""
    def call(*args):
        code = live.main(["--state-dir", str(tmp_path / "state"), "--source-url", shards.url, "--target-url", f"http://127.0.0.1:{PORT}", "--skip-postgres=test", "--quiet-seconds", "0", *args])
        out, err = capsys.readouterr()
        return code, json.loads(out) if out.strip() else {}, err

    shards.insert("spans", spoofed(), *bad_spans().values())
    out = tmp_path / "bulk"
    code, result, err = call(*BULK, "--processes", "2", "--bulk-out-dir", str(out), "--shards", "1", "bulk")
    assert code == 0 and result["published"] == {}, err
    live.shutil.rmtree(DATA, ignore_errors=True)
    live.shutil.copytree(out / "shards" / "shard_0", DATA)
    # Written while the shards were made.
    shards.insert("spans", span(130))
    with trajectdb(tmp_path / "shard.log"):
        assert call("schema")[0] == 0
        code, result, err = call("--processes", "2", "backfill")
        assert code == 0, err
        # Every span of the shards was compared and none sent again.
        assert result["tables"]["spans"]["rows"] == 1 and result["target_had_rows"] == [], result["tables"]["spans"]
        assert result["tables"]["traces"]["rows"] == 13 and result["quarantined"]["tables"] == {"spans": len(bad_spans())}
        code, result, err = call("verify")
        assert code == 0 and result["tables"]["spans"] == 69, err + json.dumps(result, indent=1)
        assert all(level["status"] == "PASS" for name, level in levels(result).items() if name != "V6")
        roots = rows(f"SELECT span_id FROM spans WHERE attributes['{ROOT_MARK}'] = '1'")
        assert roots and sid(120) not in {row["span_id"] for row in roots}
        for phase in ("freeze", "catchup", "populate", "verify", "cutover"):
            code, result, err = call(phase)
            assert code == 0, err + json.dumps(result, indent=1)
    code, _, err = call(*BULK, "--bulk-out-dir", str(tmp_path / "late"), "bulk")
    assert code == 3 and "after the cutover" in err


def test_every_added_column_a_copy_fills_is_in_a_shard():
    """One that the schema gets later must not be lost in silence either."""
    row = legacy_span_row({name: value for name, value in span(2).items() if not name.startswith(("payload", "item_scope")) and not name.endswith("hashes")})
    made = shard_span_row(row)
    kept = {*made["attrs_string"], *made["attrs_number"], *made["attrs_bool"]}
    filled = expected_schema(DEFAULT_SCHEMA_DIR)[1] & set(row)
    # The converter knows these two itself.
    assert {"metadata", "release", "resource_attrs"} < filled and filled - {"_version", "is_deleted"} <= kept


def test_a_shard_holds_what_an_insert_stores(with_schema, tmp_path):  # noqa: F811
    """``bulk-convert`` does not know the columns that the application's schema
    adds, and a server read them as empty: the metadata, the resource and more."""
    evil = {"project_id": P2, "is_deleted": 1, "_version": 1, "org_id": "evil", "ingested_at_ns": 3, "release": "meta", "input": "evil", "trace_id": "evil", "name": "evil", "model": "evil"}
    legacy = [
        span(1), span(2, release="1.2", environment="prod", workspace_id=live.EVAL, project_version_id=live.EVAL, custom_eval_config_id=live.EVAL, semconv_source="otel",
                      eval_status="done", prompt_version_id=live.EVAL, operation_name="chat"),
        span(3, metadata={"a": {"b": 1}, "l": [1, 2], "n": None, "t": True, "i": 12345678901234567, "region": "other", "s": ""}),
        span(4, resource_attrs={"service": {"name": "svc2"}, "host": {"id": "h", "list": [1]}, "num": 4, "region": "r"}),
        span(5, attributes_extra='{"x": 1, "deep": {"a": [1]}, "nul": null, "arr": ["q"], "bo": false, "region": "zz", "metadata": "whole"}'),
        span(6, metadata={}, attrs_string={"metadata": "own", "environment": "mine", "service_name": "theirs", "release": "r9"}),
        span(8, attrs_string={**dict.fromkeys(("is_deleted", "_version", "ingested_at_ns", "cost_unknown"), "7"), "project_id": P2, "fi.is_root": "1", "fi.cost.kind": "unknown"}, attributes_extra=json.dumps(evil)),
        span(9, metadata=evil), span(11, resource_attrs=evil), span(12, total_tokens=999, prompt_label_id=live.EVAL, end_time=None, tags="[]", span_events="[]"),
        span(13, resource_attrs={}, attributes_extra="{}", metadata={"k": 'ünï\n"q"'}, attrs_number={"neg": -5, "tiny": 0.1}),
    ]
    sent = [legacy_span_row({name: value for name, value in row.items() if not name.startswith(("payload", "item_scope")) and not name.endswith("hashes")}) for row in legacy]
    (tmp_path / "spans.jsonl").write_bytes(b"".join(encoded(shard_span_row(row)) for row in sent))
    subprocess.run([str(BINARY), "bulk-convert", "--spans", str(tmp_path / "spans.jsonl"), "--shards", "1", "--cutoff-ts", "2027-01-01T00:00:00Z", "--out-dir", str(tmp_path / "out")],
                   check=True, capture_output=True, timeout=60)
    found = {}
    try:
        for way, data in (("shard", tmp_path / "out" / "shard_0"), ("insert", with_schema)):
            live.shutil.rmtree(DATA, ignore_errors=True)
            live.shutil.copytree(data, DATA)
            with trajectdb(tmp_path / f"{way}.log"):
                if way == "insert":
                    live.target("INSERT INTO spans FORMAT JSONEachRow\n" + "".join(encoded(row).decode() for row in sent))
                else:
                    assert live.main(["--state-dir", str(tmp_path / "state"), "--target-url", f"http://127.0.0.1:{PORT}", "schema"]) == 0
                found[way] = {row["span_id"]: row for row in rows("SELECT *, status_message, operation_name FROM spans")}
    finally:
        live.shutil.rmtree(DATA, ignore_errors=True)
    assert len(found["insert"]) == len(sent) and found["shard"] == found["insert"]


@pytest.mark.parametrize("options, said", [
    (("--object-store", "bucket/prefix"), "gs://bucket/prefix"), (("--object-store", "gs://"), "gs://bucket/prefix"), (("--object-store", "s3://key:secret@bucket/x"), "no credentials"),
    (("--trajectdb-binary", "/no/such/trajectdb"), "no program"), (("--bulk-arg=--gcs-access-token=abc",), "every user of this host"), (("--bulk-arg=--no-verify",), "--no-verify"),
])
def test_bulk_refuses_before_the_export_what_would_fail_after_it(shards, tmp_path, capsys, options, said):
    out = tmp_path / "bulk"
    code = live.main(["--state-dir", str(tmp_path / "state"), "--source-url", shards.url, *BULK, "--bulk-out-dir", str(out), *options, "bulk"])
    err = capsys.readouterr().err
    assert code == 3 and said in err and "secret" not in err.replace(SECRET, "") and not out.exists() and shards.queries == []


def test_shards_that_were_not_published_need_no_second_export(shards, tmp_path, capsys):
    (tmp_path / "a-file").write_text("")
    out = tmp_path / "bulk"
    code = live.main(["--state-dir", str(tmp_path / "state"), "--source-url", shards.url, *BULK, "--bulk-out-dir", str(out), "--shards", "1", "--object-store", f"file://{tmp_path}/a-file/x", "bulk"])
    err = capsys.readouterr().err
    assert code == 1 and "were not published" in err and "--publish-only" in err and (out / "shards" / "shard_0").is_dir()


def test_a_process_keeps_nothing_open_that_is_the_parents(tmp_path):
    """The one way a worker says what it did is its answer."""
    import futureagi_migrate.parallel as parallel

    with pytest.raises(AssertionError):
        copy_part(parts_of(Unit(P1, "2026-12-01"), 1)[0])
    assert "sqlite" not in pathlib.Path(parallel.__file__).read_text().split('"""', 2)[2]
    assert trace_id(1) and not list(tmp_path.iterdir())
