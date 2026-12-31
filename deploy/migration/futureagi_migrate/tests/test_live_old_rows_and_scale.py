"""What a rehearsal with a real ClickHouse and 2.4 million spans found: rows that
stopped the run, statements that grew with the table, and a check that could
never pass. Against a mock ClickHouse and a real TrajectDB 1.14.2."""

import json
import os
import subprocess
import sys

import pytest

from futureagi_migrate.adapters import AdapterError, TrajectDBTarget
from futureagi_migrate.engine import Copier, MigrationError, Table, TableReader, Unit, target_marks, target_tables
from futureagi_migrate.journal import StateJournal
from futureagi_migrate.routing import REBUILT_METRIC_TABLES, SAVED_METRIC_TABLES
from futureagi_migrate.tables import spec_for
from futureagi_migrate.tests.mock_clickhouse import NOT_UTF8
from futureagi_migrate.tests.test_live_end_to_end_migration import (  # noqa: F401
    EVAL, ORG, P1, P2, PORT, TIME, UUID, feedback, levels, put, rows, run, span, stores, trace_id, with_schema,
)

NEWER = 1_799_000_000_000_000_000
SECRET_TEXT = "what the customer wrote"


def sid(n):
    return f"{n:016x}"


def bad_spans():
    """Each kind of old span that TrajectDB cannot hold, with a word of its reason."""
    gone = {"input_item_hashes": ["g" * 32], "item_scope_id": "scope", "payload_encoding": "items_v1",
            "payload_envelope": json.dumps({"v": 2, "in": {"g": ["", ""], "r": "m", "x": "0" * 32}})}
    return {
        "UTF-8": span(101, input=f"{SECRET_TEXT} {NOT_UTF8}"),
        "attributes_extra is not JSON": span(102, attributes_extra=SECRET_TEXT),
        "tags is not a list": span(103, tags=json.dumps(SECRET_TEXT)),
        "out of range": span(104, span_events='[{"name": "e", "timestamp": 42}]'),
        "1970-01-01": span(105, start_time="1970-01-01 00:00:00.000000", end_time=None),
        "which TrajectDB replaces": span(106, id="0" * 16),
        "are gone": span(107, **gone),
        "does not match": span(108, end_time=SECRET_TEXT),
    }


def quarantined(tmp_path):
    path = tmp_path / "state" / "quarantine.jsonl"
    assert path.stat().st_mode & 0o777 == 0o600
    return [json.loads(line) for line in path.read_text().splitlines()]


def error_vector(n, size):
    meta = {"organization_id": ORG, "error_detail_pk": f"e{n}", "error_id": f"e{n}"}
    return {"id": f"00000000-0000-4000-a000-{n:012d}", "eval_id": P1, "vector": [0.5] * size, "metadata.key": list(meta), "metadata.value": list(meta.values()), "deleted": 0}


def test_old_rows_that_cannot_be_copied_are_set_aside_by_name(stores, run, tmp_path):  # noqa: F811
    wrong = bad_spans()
    stores.insert("spans", *wrong.values())
    # nan and inf are no JSON numbers. The span is copied, and says what it had.
    stores.insert("spans", span(110, attrs_number={"score": "nan", "top": "inf", "ok": 1.5}, cost="nan"))
    # A second feedback under one key, and a vector of a size the column does not take.
    stores.insert("feedbacks", feedback(1, id="00000000-0000-4000-9000-00000000ffff", vector=[4.0, 4.0, 4.0]))
    stores.create("error_embeddings", {"id": UUID, "eval_id": UUID, "vector": "Array(Float32)", "metadata.key": "Array(String)", "metadata.value": "Array(Nullable(String))", "deleted": "UInt8"},
                  engine="ReplacingMergeTree", key="id")
    stores.insert("error_embeddings", *(error_vector(n, 384) for n in (1, 2)), error_vector(3, 768), error_vector(4, 384))

    # One too many stops the run, and it still says which rows they are.
    code, _, err = run("--max-quarantine-rows", "2", "backfill")
    assert code == 1 and "--max-quarantine-rows is 2" in err and SECRET_TEXT not in err
    assert len(quarantined(tmp_path)) >= 3

    for _ in range(2):  # The same rows again, and each only once.
        code, result, err = run("backfill")
        assert code == 0, err
        assert result["quarantined"]["tables"] == {"error_embeddings": 1, "feedbacks": 1, "spans": len(wrong)}
        assert result["quarantined"]["rows"] == len(wrong) + 2 and "were set aside" in err
    found = quarantined(tmp_path)
    assert SECRET_TEXT not in json.dumps(found)
    for reason, row in wrong.items():
        [entry] = [e for e in found if e["table"] == "spans" and e["row"]["trace_id"] == row["trace_id"] and e["row"]["id"] == row["id"]]
        assert reason in entry["reason"], entry
        assert entry["row"]["project_id"] == row["project_id"] and entry["row"]["_version"] == row["_version"]
    [vector] = [e for e in found if e["table"] == "error_embeddings"]
    assert vector["row"]["id"] == error_vector(3, 1)["id"] and "expected 384, got 768" in vector["reason"]
    [second] = [e for e in found if e["table"] == "feedbacks"]
    assert second["row"]["id"].endswith("ffff") and "same key" in second["reason"]

    assert rows("SELECT count() AS n FROM spans") == [{"n": "68"}] and rows("SELECT count() AS n FROM error_embeddings FINAL") == [{"n": "3"}]
    [kept] = rows(f"SELECT attributes, attributes_extra, cost_usd FROM spans WHERE span_id = '{sid(110)}'")
    assert kept["attributes"]["ok"] == 1.5 and "score" not in kept["attributes"] and kept["cost_usd"] == 0
    assert json.loads(kept["attributes_extra"])["fi.legacy"]["not_finite"] == {"score": "nan", "top": "inf"}

    code, result, err = run("verify")
    assert code == 0, err + json.dumps(result, indent=1)
    assert levels(result)["V1"]["details"]["quarantined_not_copied"] == result_counts(wrong)

    # A copied span gets a newer state that is bad: the old one may not pass for it.
    stores.insert("spans", span(7, tags="123", _version=NEWER))
    # And one is put right at the source.
    stores.insert("spans", span(103, tags='["fine"]', _version=NEWER))
    code, _, err = run("freeze")
    assert code == 0, err
    code, result, err = run("catchup")
    assert code == 0 and result["quarantined"]["tables"]["spans"] == len(wrong), err
    assert (result["tables"]["spans"]["rows"], result["tables"]["spans"]["tombstones"]) == (1, 1)
    assert rows(f"SELECT count() AS n FROM spans WHERE span_id = '{sid(7)}'") == [{"n": "0"}]
    assert rows(f"SELECT tags FROM spans WHERE span_id = '{sid(103)}'") == [{"tags": ["fine"]}]
    for phase in ("populate", "verify", "cutover"):
        code, result, err = run(phase)
        assert code == 0, err + json.dumps(result, indent=1)
    assert result["quarantined"]["rows"] == len(wrong) + 2
    # They are missing in the target, and nobody deleted them there.
    code, result, err = run("--output", str(tmp_path / "back"), "rollback")
    assert code == 0 and not any(result["deleted"].values()), err


def result_counts(wrong):
    return {"error_embeddings": 1, "feedbacks": 1, "spans": len(wrong)}


def test_verify_makes_no_excuse_of_its_own(stores, run):  # noqa: F811
    """A bad row that no copy set aside is a difference, not a crash and no pass."""
    assert run("backfill")[0] == 0
    stores.insert("spans", *(row for row in bad_spans().values()))
    code, result, err = run("verify")
    assert code == 2, err
    assert levels(result)["V1"]["status"] == levels(result)["V3"]["status"] == levels(result)["V4"]["status"] == "DRIFT"
    found = {example["span_id"]: example for example in levels(result)["V4"]["examples"]}
    assert set(found) == {row["id"] for row in bad_spans().values()}
    assert found[sid(101)]["cannot_be_read"] == "its text is not UTF-8" and found[sid(103)]["cannot_be_read"] == "tags is not a list"
    assert found[sid(105)]["missing_in"] == "target" and found["0" * 16]["missing_in"] == "target"
    assert SECRET_TEXT not in json.dumps(result)


def observed(key, project=P1, **fields):
    return {"organization_id": ORG, "workspace_id": "w", "project_id": project, "source_kind": "custom_attribute", "attribute_key": key, "attribute_type": "string",
            "key_folded": key, "first_seen": "2026-12-01 00:00:00.000000", "last_seen": "2026-12-02 00:00:00.000000", **fields}


def test_keys_that_share_their_first_part_are_counted_apart(stores, run):  # noqa: F811
    """V1 counted ``uniqExact(a, b)``, of which TrajectDB counts only ``a``: one
    organization with three attributes was 3 at the source and 1 in the target."""
    seen = "SimpleAggregateFunction({}, DateTime64(6, 'UTC'))"
    stores.create("observed_attribute_keys", {
        **dict.fromkeys(("organization_id", "workspace_id", "project_id", "source_kind", "attribute_key", "attribute_type", "key_folded"), "String"),
        "first_seen": seen.format("min"), "last_seen": seen.format("max"),
    }, engine="AggregatingMergeTree", key="organization_id, workspace_id, project_id, source_kind, attribute_key, attribute_type")
    stores.insert("observed_attribute_keys", *(observed(key, project) for key in ("a", "b", "c") for project in (P1, P2)))
    assert run("backfill")[0] == 0
    [counted] = rows("SELECT uniqExact(organization_id, attribute_key) AS first_only, uniqExact((organization_id, attribute_key)) AS pairs FROM fi_observed_attribute_keys")
    assert (counted["pairs"], counted["first_only"]) == ("3", "1"), "TrajectDB counts several arguments now: the comment in live_verify.py is out of date"
    code, result, err = run("verify")
    assert code == 0, err + json.dumps(result, indent=1)
    assert result["tables"]["observed_attribute_keys"] == 6
    # And one that is missing is still found.
    live().execute("DELETE FROM fi_observed_attribute_keys WHERE attribute_key = 'b'")
    code, result, _ = run("--levels", "V1", "verify")
    assert code == 2 and levels(result)["V1"]["examples"][0]["target"] == 4


def live():
    return TrajectDBTarget(f"http://127.0.0.1:{PORT}", retries=0)


def trace(project, trace, **fields):
    return {"project_id": project, "trace_id": trace, "name": f"{project}/{trace}", "tags": "[]", "metadata": "{}", "version": 5, "is_deleted": 0, **fields}


def test_a_lookup_finds_pairs_and_not_their_parts(stores):  # noqa: F811
    target, asked = live(), []
    query = target.query
    target.query = lambda sql: asked.append(sql) or query(sql)
    for project, name in (("p1", "t1"), ("p1", "t2"), ("p2", "t1"), ("p3", "t'3|"), ("p|1", "t")):
        put("curated_traces", trace(project, name))
    spec = spec_for("traces")
    reader = TableReader(None, spec, Table("traces", "ReplacingMergeTree", 1, 1, ("project_id", "id"), {"id": "UUID", "project_id": "UUID", "_version": "UInt64"}), target_tables(live())["curated_traces"])
    found = reader.lookup(target, [trace(*key) for key in (("p1", "t1"), ("p2", "t2"), ("p3", "t'3|"), ("p", "1|t"), ("p|1", "t9"), ("p7", "t"))])
    # (p2, t2) is not there, though both of its parts are. (p|1, t) is there and
    # was not asked for: each part was, and joined it looks like (p, 1|t).
    assert {key: [row["name"] for row in old] for key, old in found.items()} == {("p1", "t1"): ["p1/t1"], ("p3", "t'3|"): ["p3/t'3|"]}
    assert "(project_id, trace_id) IN" not in asked[-1] and "`project_id` IN (" in asked[-1] and "`trace_id` IN (" in asked[-1]


def test_only_the_very_rows_that_are_gone_are_deleted(stores, run, tmp_path):  # noqa: F811
    """The keys of two deleted rows also make two pairs that are still there."""
    pairs = [(P1, 201), (P1, 202), (P2, 201), (P2, 202)]
    base = {"tags": "[]", "metadata": "{}", "input": "", "created_at": "2026-12-01 09:00:00.000000", "updated_at": "2026-12-01 09:00:00.000000", "is_deleted": 0, "_version": 1}
    stores.insert("traces", *({"id": trace_id(n), "project_id": project, **base} for project, n in pairs))
    assert run("backfill")[0] == 0
    stores.change("DELETE FROM traces WHERE (project_id = ? AND id = ?) OR (project_id = ? AND id = ?)", P1, trace_id(201), P2, trace_id(202))
    code, result, err = run("catchup")
    assert code == 0 and result["tables"]["traces"]["tombstones"] == 2, err
    left = rows(f"SELECT project_id, trace_id FROM curated_traces FINAL WHERE trace_id IN ('{trace_id(201)}', '{trace_id(202)}') ORDER BY project_id")
    assert [(row["project_id"], row["trace_id"]) for row in left] == [(P1, trace_id(202)), (P2, trace_id(201))]


def test_a_span_without_a_version_is_still_marked_right(stores):  # noqa: F811
    """The attribute is the fast way to ``_version``, and is not always there."""
    day, base = Unit("marks", "2026-12-02"), {"project_id": "marks", "start_time": "2026-12-02 10:00:00.000000", "attributes": {}, "is_deleted": 0}
    put("spans", {**base, "trace_id": "t", "span_id": "a", "id": "a", "_version": 1_799_000_000_000_000_123, "ingested_at_ns": 7})
    [mark] = target_marks(live(), day, "start_ns", "ingested_at_ns")
    assert (int(mark["_version"]), int(mark["ingested_at_ns"]), int(mark["start_ns"])) == (1_799_000_000_000_000_123, 7, 1_796_205_600_000_000_000)
    put("spans", {**base, "trace_id": "t", "span_id": "b", "id": "b"})
    assert {row["span_id"]: int(row["_version"]) for row in target_marks(live(), day)} == {"a": 1_799_000_000_000_000_123, "b": 0}


def metric_tables(stores):  # noqa: F811
    """The 15 tables as the last ClickHouse release had them, as far as it matters:
    a column the target lacks, or a state of an aggregate."""
    ids = {"org_id": UUID, "workspace_id": UUID, "project_id": UUID}
    at = "2026-12-01 00:00:00.000000"
    for name in REBUILT_METRIC_TABLES:
        odd = {"uniq_state": "AggregateFunction(uniqCombined64, String)"} if name.endswith("buckets") else {"fencing_epoch": "UInt32"}
        stores.create(name, {**ids, "unit_id": "String", **odd}, engine="ReplacingMergeTree", key="project_id, unit_id")
        stores.insert(name, {"org_id": ORG, "workspace_id": ORG, "project_id": P1, "unit_id": "u", next(iter(odd)): 1})
    stores.create("derived_metric_inputs", {
        **ids, "snapshot_id": UUID, "unit_id": "String", "session_id": "String", "user_id": "String", "cohort": "String", "day": "Date", "input_values": "Map(String, Nullable(Float64))",
        "probability": "Nullable(Float64)", "invalid_probability": "UInt8", "source_rows": "UInt64", "sampling_scope": "String", "sampling_stratum": "String", "population_size": "Nullable(UInt64)",
    }, engine="MergeTree", key="org_id, workspace_id, project_id, snapshot_id, unit_id")
    stores.insert("derived_metric_inputs", *({
        "org_id": ORG, "workspace_id": ORG, "project_id": P1, "snapshot_id": EVAL, "unit_id": f"u{n}", "session_id": "s", "user_id": "ann", "cohort": "c", "day": "2026-12-01",
        "input_values": {"x": n / 3, "none": None}, "probability": None if n else 0.25, "invalid_probability": 0, "source_rows": n, "sampling_scope": "", "sampling_stratum": "", "population_size": n or None,
    } for n in range(3)))
    stores.create("derived_metric_results", {
        **ids, "metric_id": UUID, "metric_version": "UInt32", "run_id": UUID, "result_id": UUID, "rollup": "String", "group_key": "String", "value": "Nullable(Float64)", "numerator": "Nullable(Float64)",
        "denominator": "Nullable(Float64)", "status": "String", "unit_count": "UInt64", "valid_count": "UInt64", "missing_count": "UInt64", "invalid_probability_count": "UInt64",
        "window_start": TIME, "window_end": TIME, "as_of": TIME, "source_run_id": "String", "definition_hash": "String", "sampling_scope": "String",
    }, engine="MergeTree", key="org_id, workspace_id, project_id, metric_id, run_id, result_id, rollup, group_key")
    stores.insert("derived_metric_results", {
        "org_id": ORG, "workspace_id": ORG, "project_id": P1, "metric_id": EVAL, "metric_version": 3, "run_id": EVAL, "result_id": EVAL, "rollup": "all", "group_key": "", "value": 0.5, "numerator": 1.0,
        "denominator": 2.0, "status": "ok", "unit_count": 2, "valid_count": 2, "missing_count": 0, "invalid_probability_count": 0, "window_start": at, "window_end": at, "as_of": at,
        "source_run_id": "r", "definition_hash": "h", "sampling_scope": "",
    })
    stores.create("derived_metric_commits", {**ids, "metric_id": UUID, "run_id": UUID, "result_id": UUID, "committed_at": TIME, "version": "UInt64"},
                  engine="ReplacingMergeTree", key="org_id, workspace_id, project_id, metric_id, run_id", version="version")
    stores.insert("derived_metric_commits", {"org_id": ORG, "workspace_id": ORG, "project_id": P1, "metric_id": EVAL, "run_id": EVAL, "result_id": EVAL, "committed_at": at, "version": 1})


def test_saved_metric_results_are_copied_and_the_rest_is_named(stores, run):  # noqa: F811
    metric_tables(stores)
    code, result, _ = run("preflight")
    tables = result["checks"]["tables"]
    assert code == 3 and len(REBUILT_METRIC_TABLES) + len(SAVED_METRIC_TABLES) == 15
    # Every table with its reason, however long the list gets, and the way on.
    assert all(any(problem.startswith(f"{name}: ") for problem in tables["problems"]) for name in REBUILT_METRIC_TABLES)
    assert len(tables["error"]) > 500 and all(name in tables["error"] for name in REBUILT_METRIC_TABLES)
    assert "aggregate states cannot be copied: uniq_state" in tables["error"] and "fencing_epoch" in tables["error"]
    assert "--skip-rebuildable-derived-metrics" in tables["error"] and "PostgreSQL still records them as computed" in tables["error"]
    assert not any(problem.startswith(SAVED_METRIC_TABLES) for problem in tables["problems"])
    code, _, err = run("backfill")
    assert code == 3 and "--skip-rebuildable-derived-metrics" in err

    skip = "--skip-rebuildable-derived-metrics"
    code, result, _ = run(skip, "preflight")
    assert code == 0, result
    assert result["checks"]["tables"]["rebuilt_after_the_switch"] == dict.fromkeys(REBUILT_METRIC_TABLES, 1)
    code, result, err = run(skip, "backfill")
    assert code == 0 and result["rebuilt_after_the_switch"], err
    assert {name: result["tables"][name]["rows"] for name in SAVED_METRIC_TABLES} == {"derived_metric_inputs": 3, "derived_metric_results": 1, "derived_metric_commits": 1}
    assert run(skip, "backfill")[1]["rows"] == 0
    [saved] = rows("SELECT metric_version, numerator, denominator, definition_hash FROM derived_metric_results")
    assert saved == {"metric_version": 3, "numerator": 1.0, "denominator": 2.0, "definition_hash": "h"} or saved["metric_version"] == "3"
    code, result, err = run(skip, "verify")
    assert code == 0, err + json.dumps(result, indent=1)
    # The option is for these tables alone.
    stores.create("customer_notes", {"id": "String"}, engine="MergeTree", key="id")
    stores.insert("customer_notes", {"id": "1"})
    code, result, _ = run(skip, "preflight")
    assert code == 3 and result["checks"]["tables"]["problems"] == ["customer_notes: 1 rows and no route in routing.py"]


@pytest.mark.parametrize("workers", ["1", "8"])
def test_any_number_of_workers_makes_the_same_copy(stores, run, workers):  # noqa: F811
    stores.insert("spans", *(span(n, start_time=f"2026-11-{1 + n % 28:02d} 10:00:00.000000", end_time=f"2026-11-{1 + n % 28:02d} 10:00:01.000000") for n in range(1000, 1400)))
    code, result, err = run("--workers", workers, "--batch-rows", "50", "backfill")
    assert code == 0 and result["tables"]["spans"]["rows"] == 467, err
    assert result["tables"]["spans"]["units_copied"] == result["tables"]["spans"]["units"] > 28
    code, result, err = run("--workers", workers, "verify")
    assert code == 0 and result["tables"]["spans"] == 467, err


def test_the_first_error_of_several_workers_is_the_one_that_is_told(tmp_path):
    copier = Copier(None, None, StateJournal(tmp_path / "j.sqlite"), workers=4)
    started = []

    def part(n):
        started.append(n)
        if n == 3:
            raise AdapterError("the third one")
        return n

    with pytest.raises(AdapterError, match="the third one"):
        list(copier.each(part, range(200)))
    assert len(started) < 200
    with pytest.raises(MigrationError):
        copier._go_on()


def test_a_run_goes_on_after_one_that_was_killed(stores, run, tmp_path):  # noqa: F811
    """The lock of a killed run needs no option, and ``status`` needs no lock."""
    state = tmp_path / "state"
    assert run("backfill")[0] == 0
    code = "import os, pathlib, sys; from futureagi_migrate.journal import MigrationLock; MigrationLock(pathlib.Path(sys.argv[1])).acquire(phase='catchup'); os._exit(9)"
    subprocess.run([sys.executable, "-c", code, str(state / "migration.lock")], check=False, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    code, result, _ = run("status")
    assert code == 0 and result["lock"]["state"] == "dead" and result["lock"]["phase"] == "catchup" and "backfill" in result["receipts"]
    code, _, err = run("catchup")
    assert code == 0 and "the lock of a run that is gone was replaced" in err
    assert run("status")[1]["lock"] is None
