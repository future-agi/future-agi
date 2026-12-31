"""Live regression tests for real production ClickHouse backup fixes:
1. Wrapped ``{"values": [...]}`` and unexpected dict ``spans.tags`` + V1-V5 parity + rollback round-trip.
2. Numeric ``span_events[].timestamp`` / ``time`` (19-digit ns and s/ms/us/ns by magnitude).
3. Fast unchanged-table catchup skip and parallel chunked copying for ``property_catalog.observed_attribute_values``.
"""

from __future__ import annotations

import hashlib
import json
import time

import pytest

from futureagi_migrate import engine as mig_engine
from futureagi_migrate.adapters import TrajectDBTarget
from futureagi_migrate.live_verify import _array
from futureagi_migrate.tests import test_live_end_to_end_migration as live
from futureagi_migrate.tests.mock_clickhouse import NOT_UTF8
from futureagi_migrate.tests.test_live_end_to_end_migration import (  # noqa: F401
    BINARY, DATA, ORG, P1, P2, PORT, levels, put, rows, run, span, stores, trace_id, trajectdb, with_schema,
)

P3 = "33333333-3333-4333-8333-333333333333"
OAV_TABLE = "property_catalog.observed_attribute_values"
OAV_KEY = "organization_id, workspace_id, project_id, source_kind, attribute_key, attribute_type, value_fingerprint, value_json"


def _sid(n: int) -> str:
    return f"{n:016x}"


def _tdb() -> TrajectDBTarget:
    return TrajectDBTarget(f"http://127.0.0.1:{PORT}", retries=0)


def _create_oav(mock) -> None:
    seen = "SimpleAggregateFunction({}, DateTime64(6, 'UTC'))"
    mock.create(
        OAV_TABLE,
        {
            **dict.fromkeys(
                (
                    "organization_id", "workspace_id", "project_id", "source_kind", "attribute_key",
                    "attribute_type", "value_fingerprint", "value_json", "value_search_text_folded",
                ),
                "String",
            ),
            "first_seen": seen.format("min"),
            "last_seen": seen.format("max"),
        },
        engine="AggregatingMergeTree",
        key=OAV_KEY,
    )


def _oav_row(
    project: str,
    key: str,
    value: str,
    *,
    first_seen: str = "2026-12-01 00:00:00.000000",
    last_seen: str = "2026-12-02 00:00:00.000000",
    fingerprint: str | None = None,
) -> dict[str, str]:
    fp = fingerprint if fingerprint is not None else hashlib.sha256(f"{project}:{key}:{value}".encode()).hexdigest()[:16]
    return {
        "organization_id": ORG,
        "workspace_id": "ws-1",
        "project_id": project,
        "source_kind": "custom_attribute",
        "attribute_key": key,
        "attribute_type": "string",
        "value_fingerprint": fp,
        "value_json": json.dumps(value),
        "value_search_text_folded": value.lower(),
        "first_seen": first_seen,
        "last_seen": last_seen,
    }


def _oav_row_reads(mock) -> list[str]:
    """Queries against OAV that stream full rows rather than running an aggregate."""
    return [
        sql for sql in mock.queries
        if "observed_attribute_values" in sql
        and "SELECT `organization_id`" in sql
    ]


def test_live_wrapped_tags_and_numeric_events_pass_full_migration_and_rollback(stores, run, tmp_path):  # noqa: F811
    assert _array('{"values": ["a", "b"]}') == ["a", "b"]
    assert _array({"values": ["a"]}) == ["a"]
    assert _array('{"other": 1}') == []

    # Keep versions below wall-clock so rollback exports only post-cutover rows.
    stores.change("DELETE FROM spans WHERE _version >= 1799000000000000000")
    stores.insert(
        "spans",
        span(
            201,
            tags='{"values": ["env:prod", {"name": "tier:gold"}, "", null, 42, {"name": ""}]}',
            span_events=json.dumps([
                {"name": "ns19", "timestamp": 1_796_119_200_123_456_789, "attributes": {"unit": "ns"}},
                {"name": "us16", "timestamp": 1_796_119_200_123_456},
                {"name": "ms13", "timestamp": 1_796_119_200_123},
                {"name": "sec10", "timestamp": 1_796_119_200},
                {"name": "fsec", "timestamp": 1_796_000_000.5},
                {"name": "time_ns", "time": 1_796_119_200_123_456_789},
                {"name": "str_ns", "timestamp": "1796119200123456789"},
            ]),
        ),
        span(202, tags='{"values": []}'),
        span(203, tags="{}"),
        span(204, tags='{"legacy_key": "keep_me"}'),
        span(205, tags='{"values": ["x"], "extra": true}'),
    )

    code, result, err = run("backfill")
    assert code == 0, err
    assert result["quarantined"]["rows"] == 0, result["quarantined"]

    [wrapped] = rows(f"SELECT tags, events, attributes, attributes_extra FROM spans WHERE span_id = '{_sid(201)}'")
    assert wrapped["tags"] == ["env:prod", "tier:gold", "42"]
    assert wrapped["attributes"]["fi.tags"] == '["env:prod","tier:gold","42"]'
    assert "fi.legacy" not in json.loads(wrapped["attributes_extra"])
    assert [ev["timestamp_ns"] for ev in wrapped["events"]] == [
        1_796_119_200_123_456_789,
        1_796_119_200_123_456_000,
        1_796_119_200_123_000_000,
        1_796_119_200_000_000_000,
        1_796_000_000_500_000_000,
        1_796_119_200_123_456_789,
        1_796_119_200_123_456_789,
    ]
    [idx] = rows(f"SELECT tags_text FROM span_search_index WHERE span_id = '{_sid(201)}'")
    assert idx["tags_text"] == '["env:prod","tier:gold","42"]'

    [empty_wrapped] = rows(f"SELECT tags, attributes_extra FROM spans WHERE span_id = '{_sid(202)}'")
    assert empty_wrapped["tags"] == [] and "fi.legacy" not in json.loads(empty_wrapped["attributes_extra"])
    [empty_obj] = rows(f"SELECT tags, attributes_extra FROM spans WHERE span_id = '{_sid(203)}'")
    assert empty_obj["tags"] == [] and "fi.legacy" not in json.loads(empty_obj["attributes_extra"])
    [odd] = rows(f"SELECT tags, attributes_extra FROM spans WHERE span_id = '{_sid(204)}'")
    assert odd["tags"] == [] and json.loads(odd["attributes_extra"])["fi.legacy"] == {"tags": {"legacy_key": "keep_me"}}
    [extra] = rows(f"SELECT tags, attributes_extra FROM spans WHERE span_id = '{_sid(205)}'")
    assert extra["tags"] == ["x"] and json.loads(extra["attributes_extra"])["fi.legacy"] == {"tags": {"values": ["x"], "extra": True}}

    # Full verification (V1-V5, V7) must pass with 0 drift.
    for phase in ("verify", "freeze", "catchup", "populate", "verify", "cutover"):
        code, result, err = run(phase)
        assert code == 0, f"{phase}: {err}\n{json.dumps(result, indent=1)}"
        if phase == "verify":
            found = levels(result)
            assert all(found[v]["status"] == "PASS" for v in ("V1", "V2", "V3", "V4", "V5", "V7")), found

    # Write a post-cutover span carrying legacy tags + numeric event, export via rollback, restore, and re-verify.
    now = time.time_ns()
    put(
        "spans",
        {
            "project_id": P1, "trace_id": trace_id(900), "span_id": "bb" * 8, "id": "bb" * 8,
            "name": "post-cutover", "observation_type": "llm", "service_name": "svc",
            "start_time": "2026-12-30 12:00:00.000000", "end_time": "2026-12-30 12:00:01.000000",
            "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0, "status": "OK",
            "tags": ["post"],
            "events": [{"name": "ev", "timestamp_ns": 1_796_119_200_123_456_789, "attributes": {"k": "v"}}],
            "attributes": {}, "attrs_string": {"project_id": P1, "fi.is_root": "1", "fi.tags": '["post"]'},
            "attributes_extra": json.dumps({"fi.legacy": {"tags": {"only_if_empty": 1}}}),
            "metadata": "{}", "resource_attrs": "{}", "_version": now, "ingested_at_ns": now, "is_deleted": 0,
        },
    )
    put(
        "spans",
        {
            "project_id": P1, "trace_id": trace_id(901), "span_id": "cc" * 8, "id": "cc" * 8,
            "name": "post-odd", "observation_type": "llm", "service_name": "svc",
            "start_time": "2026-12-30 12:00:00.000000", "end_time": "2026-12-30 12:00:01.000000",
            "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0, "status": "OK",
            "tags": [],
            "events": [],
            "attributes": {}, "attrs_string": {"project_id": P1, "fi.is_root": "1", "fi.tags": "[]"},
            "attributes_extra": json.dumps({"fi.legacy": {"tags": {"preserved": 42}}}),
            "metadata": "{}", "resource_attrs": "{}", "_version": now, "ingested_at_ns": now, "is_deleted": 0,
        },
    )
    code, result, err = run("rollback")
    assert code == 0 and result["rows"]["spans"] == 2, err
    code, result, err = run("--confirm-restore", "rollback-apply")
    assert code == 0 and result["inserted"] == 2, err
    restored = {row["id"]: dict(row) for row in stores.db.execute('SELECT * FROM "spans__final" WHERE id IN (?, ?)', ("bb" * 8, "cc" * 8)).fetchall()}
    assert json.loads(restored["bb" * 8]["tags"]) == ["post"]
    assert json.loads(restored["cc" * 8]["tags"]) == {"preserved": 42}
    assert json.loads(restored["bb" * 8]["span_events"])[0]["timestamp"] == "2026-12-01 10:00:00.123456"
    code, result, err = run("verify")
    assert code == 0, err + json.dumps(result, indent=1)


def test_live_fast_catchup_skip_for_observed_attribute_values(stores, run):  # noqa: F811
    _create_oav(stores)
    stores.insert(
        OAV_TABLE,
        *(_oav_row(project, key, f"v{n}") for project in (P1, P2) for key in ("env", "model") for n in range(5)),
    )
    code, result, err = run("backfill")
    assert code == 0, err
    oav = result["tables"][OAV_TABLE]
    assert oav["read"] == 20 and oav["rows"] == 20 and not oav.get("skipped")
    assert run("verify")[0] == 0

    # Unchanged catchup must fast-skip without streaming any OAV rows from ClickHouse.
    reads_before = len(_oav_row_reads(stores))
    code, result, err = run("catchup")
    assert code == 0, err
    oav = result["tables"][OAV_TABLE]
    assert oav["skipped"] == 1 and oav["read"] == 0 and oav["rows"] == 0
    assert len(_oav_row_reads(stores)) == reads_before

    # Updating last_seen on one existing row (same count!) must invalidate the skip and sync the update.
    later = "2026-12-05 12:00:00.000000"
    stores.insert(OAV_TABLE, _oav_row(P1, "env", "v0", last_seen=later))
    code, result, err = run("catchup")
    assert code == 0, err
    assert not result["tables"][OAV_TABLE].get("skipped") and result["tables"][OAV_TABLE]["rows"] == 1
    assert run("verify")[0] == 0

    # Direct deletion in TrajectDB (source unchanged) must be detected by target count check and healed.
    _tdb().execute(f"DELETE FROM fi_observed_attribute_values WHERE project_id = '{P2}' AND attribute_key = 'env'")
    code, result, err = run("catchup")
    assert code == 0, err
    assert not result["tables"][OAV_TABLE].get("skipped") and result["tables"][OAV_TABLE]["rows"] == 5
    assert run("verify")[0] == 0

    # In-place tamper in TrajectDB (same count!) caught by verify must prevent fast-skip on next catchup.
    [tampered] = rows(f"SELECT * FROM fi_observed_attribute_values FINAL WHERE project_id = '{P1}' AND attribute_key = 'env' AND value_json = '\"v1\"'")
    put("fi_observed_attribute_values", {**tampered, "value_search_text_folded": "tampered", "last_seen": "2026-12-02 00:00:00.000000"})
    code, _, _ = run("verify")
    assert code == 2
    reads_before = len(_oav_row_reads(stores))
    code, result, err = run("catchup")
    assert code == 0, err
    assert not result["tables"][OAV_TABLE].get("skipped")
    assert len(_oav_row_reads(stores)) > reads_before

    # Hard-deleting a row at the source invalidates the watermark (OAV has no _version so orphan stays as drift).
    stores.change(f'DELETE FROM "{OAV_TABLE}" WHERE project_id = ? AND attribute_key = ? AND value_json = ?', P2, "model", '"v4"')
    code, result, err = run("catchup")
    assert code == 0, err
    assert not result["tables"][OAV_TABLE].get("skipped")
    # Because target still has 20 rows while source has 19, verify catches V1 drift and catchup won't falsely skip.
    assert run("verify")[0] == 2
    code, result, err = run("catchup")
    assert code == 0 and not result["tables"][OAV_TABLE].get("skipped"), err
    # Also verify fast-skip invalidation + tombstone removal on a versioned table (saved_tags).
    assert result["tables"]["saved_tags"].get("skipped") == 1
    stores.change("DELETE FROM saved_tags WHERE entity_id = ?", trace_id(1))
    code, result, err = run("catchup")
    assert code == 0 and not result["tables"]["saved_tags"].get("skipped") and result["tables"]["saved_tags"]["tombstones"] == 1, err


@pytest.mark.parametrize("mode", ["workers", "processes"])
def test_live_parallel_chunked_oav_copy_catchup_resume_and_quarantine(stores, run, tmp_path, monkeypatch, mode):  # noqa: F811
    # Lower chunking thresholds so realistic multi-project + elephant-project splits run fast in tests.
    monkeypatch.setattr(mig_engine, "TABLE_CHUNK_THRESHOLD", 20)
    monkeypatch.setattr(mig_engine, "TABLE_PART_ROWS", 12)
    orig_init = mig_engine.Copier.__init__

    def patched_init(self, *args, **kwargs):
        kwargs.setdefault("table_chunk_threshold", 20)
        kwargs.setdefault("table_part_rows", 12)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(mig_engine.Copier, "__init__", patched_init)

    _create_oav(stores)
    # P1: elephant project (> 12 rows) with 2 attribute_keys, one of which (> 12 rows) forces value_fingerprint substr split.
    # P2 & P3: smaller projects that stay at the project partition level.
    oav_rows = [
        *(_oav_row(P1, "hot_key", f"h{n}", fingerprint=f"{n % 16:x}{n:015x}") for n in range(24)),
        *(_oav_row(P1, "cold_key", f"c{n}") for n in range(6)),
        *(_oav_row(P2, "env", f"p2_{n}") for n in range(6)),
        *(_oav_row(P3, "env", f"p3_{n}") for n in range(6)),
    ]
    stores.insert(OAV_TABLE, *oav_rows)
    flags = ("--workers", "4", "--processes", "1") if mode == "workers" else ("--workers", "2", "--processes", "2")

    # 1. Interrupted backfill mid-table must fail cleanly and resume without duplicating or losing rows.
    stores.break_next = "SELECT `organization_id`"
    code, _, err = run(*flags, "backfill")
    assert code == 1 and "broke off" in err

    code, result, err = run(*flags, "backfill")
    assert code == 0, err
    oav = result["tables"][OAV_TABLE]
    assert oav["parts"] > 4 and oav["quarantined"] == 0
    assert rows("SELECT count() AS n FROM fi_observed_attribute_values FINAL") == [{"n": str(len(oav_rows))}]
    code, vres, err = run("verify")
    assert code == 0, err + json.dumps(vres, indent=1)
    assert vres["tables"][OAV_TABLE] == len(oav_rows)

    # 2. Unchanged catchup skips the whole table in O(1).
    reads_before = len(_oav_row_reads(stores))
    code, result, err = run(*flags, "catchup")
    assert code == 0, err
    assert result["tables"][OAV_TABLE]["skipped"] == 1 and result["tables"][OAV_TABLE]["read"] == 0
    assert len(_oav_row_reads(stores)) == reads_before

    # 3. Updating ONLY P3 skips all unchanged partitions and reads only P3.
    stores.insert(OAV_TABLE, _oav_row(P3, "env", "p3_new", last_seen="2026-12-06 00:00:00.000000"))
    code, result, err = run(*flags, "catchup")
    assert code == 0, err
    oav = result["tables"][OAV_TABLE]
    assert oav["parts_skipped"] >= 3 and oav["parts_copied"] == 1 and oav["rows"] == 1 and oav["read"] == 7
    assert run("verify")[0] == 0

    # 4. Self-healing: delete a row directly in TrajectDB in an UNCHANGED partition (P2) while updating P3.
    _tdb().execute(f"DELETE FROM fi_observed_attribute_values WHERE project_id = '{P2}' AND value_json = '\"p2_0\"'")
    stores.insert(OAV_TABLE, _oav_row(P3, "env", "p3_new2", last_seen="2026-12-07 00:00:00.000000"))
    code, result, err = run(*flags, "catchup")
    assert code == 0, err
    assert result["tables"][OAV_TABLE]["rows"] == 2
    assert run("verify")[0] == 0

    # 5. Quarantine safety across parallel chunks (and recovery when fixed at source).
    bad_row = _oav_row(P2, "env", f"bad {NOT_UTF8}", fingerprint="badfp00000000000")
    stores.insert(OAV_TABLE, bad_row)
    code, _, err = run(*flags, "--max-quarantine-rows", "0", "catchup")
    assert code == 1 and "--max-quarantine-rows is 0" in err
    code, result, err = run(*flags, "catchup")
    assert code == 0 and result["quarantined"]["tables"] == {OAV_TABLE: 1}, err
    code, vres, err = run("verify")
    assert code == 0 and levels(vres)["V1"]["details"]["quarantined_not_copied"][OAV_TABLE] == 1, err + json.dumps(vres, indent=1)

    # Fix the bad row in ClickHouse -> next catchup re-evaluates that partition and clears quarantine.
    stores.change(f'UPDATE "{OAV_TABLE}" SET value_json = ?, value_search_text_folded = ? WHERE value_fingerprint = ?', '"fixed"', "fixed", "badfp00000000000")
    code, result, err = run(*flags, "catchup")
    assert code == 0 and result["quarantined"]["rows"] == 0 and result["tables"][OAV_TABLE]["rows"] == 1, err
    assert run("verify")[0] == 0


def test_live_eu_resource_metadata_and_lowercase_status_pass_v1_to_v5(stores, run):  # noqa: F811
    """EU real-prod regressions: empty metadata + resource_attrs['metadata'],
    merged metadata + resource_attrs['metadata'], and lowercase status='ok'/'error'/'unset'."""
    stores.insert(
        "spans",
        # Empty metadata column + resource_attrs['metadata'] JSON text + lowercase 'ok'
        span(301, status="ok", metadata={}, resource_attrs={"service": {"name": "svc"}, "metadata": '{"env": "eu", "n": 7}'}),
        # Non-empty metadata column + resource_attrs['metadata'] (merge without conflict) + lowercase 'error'
        span(302, status="error", metadata={"plan": "pro"}, resource_attrs={"service": {"name": "svc"}, "metadata": '{"seat": 4}'}),
        # Non-empty metadata column + resource_attrs['metadata'] (conflict keeps unmerged in attributes_extra) + lowercase 'unset'
        span(303, status="unset", metadata={"plan": "pro"}, resource_attrs={"service": {"name": "svc"}, "metadata": '{"plan": "free"}'}),
    )
    code, result, err = run("backfill")
    assert code == 0 and result["quarantined"]["rows"] == 0, err
    [s301] = rows(f"SELECT status, metadata, resource_attrs FROM spans WHERE span_id = '{_sid(301)}'")
    assert s301["status"] == "OK" and json.loads(s301["metadata"]) == {"env": "eu", "n": 7}
    [s302] = rows(f"SELECT status, metadata, resource_attrs FROM spans WHERE span_id = '{_sid(302)}'")
    assert s302["status"] == "ERROR" and json.loads(s302["metadata"]) == {"seat": 4, "plan": "pro"}
    [s303] = rows(f"SELECT status, metadata, attributes_extra FROM spans WHERE span_id = '{_sid(303)}'")
    assert s303["status"] == "UNSET" and json.loads(s303["metadata"]) == {"plan": "pro"}
    assert json.loads(s303["attributes_extra"])["metadata"] == '{"plan": "free"}'

    code, vres, err = run("verify")
    assert code == 0, err + json.dumps(vres, indent=1)
    found = levels(vres)
    assert all(found[v]["status"] == "PASS" for v in ("V1", "V2", "V3", "V4", "V5", "V7")), found


def test_live_search_index_tombstone_and_clickhouse_midstream_retry(stores, run):  # noqa: F811
    """1. ClickHouse HTTP requests send send_timeout=300, receive_timeout=300, max_bytes_before_external_sort=536870912.
    2. Mid-stream ClickHouse socket drops (IncompleteRead) retry cleanly from cursor in backfill/catchup.
    3. Span tombstones/deletions hide span_search_index rows via ReplacingMergeTree tombstones (no blocking DELETE).
    """
    stores.drop_mid_stream = "ORDER BY trace_id, id"
    stores.drop_mid_stream_count = 2
    code, result, err = run("--batch-rows", "5", "backfill")
    assert code == 0 and result["tables"]["spans"]["rows"] == 67, err
    assert stores.drop_mid_stream_count == 0
    assert stores.last_query_params.get("send_timeout") == ["300"]
    assert stores.last_query_params.get("receive_timeout") == ["300"]
    assert stores.last_query_params.get("max_bytes_before_external_sort") == ["536870912"]
    assert run("verify")[0] == 0

    # Delete spans via soft tombstone and hard delete; verify span_search_index hides them on both FINAL and plain reads.
    stores.insert("spans", span(10, is_deleted=1, _version=1_799_000_000_000_001_000))
    stores.change("DELETE FROM spans WHERE id = ?", _sid(11))
    code, result, err = run("catchup")
    assert code == 0 and result["tables"]["spans"]["tombstones"] == 2, err
    for sql in (
        f"SELECT span_id FROM span_search_index WHERE span_id IN ('{_sid(10)}', '{_sid(11)}')",
        f"SELECT span_id FROM span_search_index FINAL WHERE is_deleted = 0 AND span_id IN ('{_sid(10)}', '{_sid(11)}')",
        f"SELECT span_id FROM span_search_index WHERE is_deleted = 0 AND span_id IN ('{_sid(10)}', '{_sid(11)}')",
    ):
        assert rows(sql) == [], sql
    assert run("verify")[0] == 0


def test_live_bulk_unordered_resumable_and_zstd_compressed(stores, run, tmp_path, monkeypatch):  # noqa: F811
    """1. bulk staging omits ClickHouse ORDER BY (prevents wide-row sort OOM).
    2. Interrupted bulk staging writes atomically via *.tmp and resumes completed tasks cleanly (--resume & automatic).
    3. --bulk-compress zstd stages .jsonl.zst natively consumed by trajectdb bulk-convert and backfill search-index loader.
    """
    # Force multiple staging tasks (file_rows=20) so an interruption leaves completed + incomplete tasks.
    import futureagi_migrate.phases as mig_phases

    real_bulk = mig_phases.bulk

    def small_file_bulk(*args, **kwargs):
        kwargs["file_rows"] = 20
        return real_bulk(*args, **kwargs)

    monkeypatch.setattr("futureagi_migrate.cli.bulk", small_file_bulk)

    out = tmp_path / "bulk_zst"
    bulk_args = (
        "--trajectdb-binary", str(BINARY), "--cutoff-ts", "2027-01-01T00:00:00Z",
        "--bulk-out-dir", str(out), "--shards", "1", "--bulk-compress", "zstd",
    )

    # First run: break on project P2 after earlier P1 tasks commit atomically.
    stores.break_next = f"project_id = '{P2}'"
    code, _, err = run(*bulk_args, "--processes", "1", "bulk")
    assert code == 1 and "broke off" in err
    # No .tmp files left behind; task 0's .jsonl.zst file is already atomically committed!
    assert list((out / "staged").rglob("*.tmp")) == []
    already_staged = list((out / "staged").glob("spans-*.jsonl.zst"))
    assert len(already_staged) >= 1
    # Verify bulk staging omitted ORDER BY trace_id, id!
    span_stage_sqls = [q for q in stores.queries if "FROM `spans` FINAL WHERE is_deleted = 0 AND project_id =" in q]
    assert span_stage_sqls and all("ORDER BY" not in q for q in span_stage_sqls)

    # Mismatched --resume flags must be refused.
    code, _, err = run(
        "--trajectdb-binary", str(BINARY), "--cutoff-ts", "2027-01-01T00:00:00Z",
        "--bulk-out-dir", str(out), "--shards", "2", "--bulk-compress", "zstd", "--resume", "bulk",
    )
    assert code == 3 and "cannot --resume" in err

    # Resume with matching flags (and also exercise mid-stream socket drop retry during staging!).
    stores.drop_mid_stream = f"project_id = '{P2}'"
    stores.drop_mid_stream_count = 1
    code, result, err = run(*bulk_args, "--processes", "2", "--resume", "bulk")
    assert code == 0, err
    assert result["compress"] == "zstd" and result["resumed_tasks"] >= 1
    assert result["spans"] == sum(result["per_shard"]) == 67
    assert all(p.endswith(".jsonl.zst") for p in result["search_index_files"])
    assert stores.drop_mid_stream_count == 0

    # Backfill loads the zstd-compressed search_index files cleanly into live TrajectDB!
    code, result, err = run("backfill")
    assert code == 0, err
    assert len(rows("SELECT span_id FROM span_search_index")) == 67
    assert run("verify")[0] == 0


def test_live_otel_anyvalue_tags_and_shared_accept_loss_through_rollback_apply(stores, run):  # noqa: F811
    """Real prod ClickHouse OTel ArrayValue/AnyValue tags (``{"values":[{"string_value":...}]}``)
    and shared ClickHouse-side ``--accept-loss`` flags across every phase including ``rollback-apply``."""
    stores.change("DELETE FROM spans WHERE _version >= 1799000000000000000")
    stores.create("spans_pre_ch25_backup", {"id": "String"}, engine="MergeTree", key="id")
    stores.insert("spans_pre_ch25_backup", {"id": "backup-1"})
    otel_tags = json.dumps({
        "values": [
            {"string_value": "prod"},
            {"stringValue": "eu"},
            {"int_value": 42},
            {"intValue": "7"},
            {"double_value": 1.5},
            {"bool_value": True},
            {"boolValue": False},
            {"name": "vip"},
            {"string_value": ""},
            {"string_value": None},
        ]
    })
    expected = ["prod", "eu", "42", "7", "1.5", "true", "false", "vip"]
    stores.insert("spans", span(350, tags=otel_tags))

    shared = ("--accept-loss", "spans_pre_ch25_backup")
    for phase in ("preflight", "backfill", "freeze", "catchup", "populate", "verify", "cutover"):
        code, result, err = run(*shared, phase)
        assert code == 0, f"{phase}: {err}\n{json.dumps(result, indent=1)}"
        if phase == "verify":
            found = levels(result)
            assert all(found[v]["status"] == "PASS" for v in ("V1", "V2", "V3", "V4", "V5", "V7")), found

    [stored] = rows(f"SELECT tags, attributes, attributes_extra FROM spans WHERE span_id = '{_sid(350)}'")
    assert stored["tags"] == expected
    assert stored["attributes"]["fi.tags"] == json.dumps(expected, ensure_ascii=False, separators=(",", ":"))
    assert "fi.legacy" not in json.loads(stored["attributes_extra"])
    [idx] = rows(f"SELECT tags_text FROM span_search_index WHERE span_id = '{_sid(350)}'")
    assert idx["tags_text"] == json.dumps(expected, ensure_ascii=False, separators=(",", ":"))

    # Post-cutover write + rollback + rollback-apply using the exact same shared --accept-loss flag.
    now = time.time_ns()
    put(
        "spans",
        {
            "project_id": P1, "trace_id": trace_id(950), "span_id": "dd" * 8, "id": "dd" * 8,
            "name": "post-anyvalue", "observation_type": "llm", "service_name": "svc",
            "start_time": "2026-12-30 12:00:00.000000", "end_time": "2026-12-30 12:00:01.000000",
            "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0, "status": "OK",
            "tags": expected, "events": [],
            "attributes": {}, "attrs_string": {"project_id": P1, "fi.is_root": "1", "fi.tags": json.dumps(expected, separators=(",", ":"))},
            "attributes_extra": "{}", "metadata": "{}", "resource_attrs": "{}", "_version": now, "ingested_at_ns": now, "is_deleted": 0,
        },
    )
    code, result, err = run(*shared, "rollback")
    assert code == 0 and result["rows"]["spans"] == 1, err
    code, result, err = run(*shared, "--confirm-restore", "rollback-apply")
    assert code == 0 and result["inserted"] == 1, err
    assert run(*shared, "verify")[0] == 0


def test_live_delta_reader_indexed_span_export_exact_and_fast(stores):  # noqa: F811
    """DeltaReader.rows_after uses indexed attributes['ingested_at_ns'] / attributes['_version']
    scans + key fetch (exact 1-ns i64 parity, deduped, IS NULL fallback, fast on thousands of spans)."""
    from futureagi_migrate.phases import DeltaReader

    cut = 1_798_500_000_000_000_100
    tdb = _tdb()
    # Seed 4,000 pre-cutover spans across two projects.
    batch = []
    for i in range(4000):
        batch.append(json.dumps({
            "project_id": P1 if i % 2 == 0 else P2, "trace_id": trace_id(i // 4), "span_id": f"{i + 1:016x}", "id": f"{i + 1:016x}",
            "name": "pre", "start_time": "2026-12-01 00:00:00.000000", "_version": cut - 10_000 + (i % 50),
            "ingested_at_ns": cut - 10_000, "is_deleted": 0, "input": "x" * 128, "output": "y" * 128,
            "attributes": {}, "attrs_string": {"project_id": P1 if i % 2 == 0 else P2},
        }).encode() + b"\n")
        if len(batch) == 1000:
            tdb.insert("spans", batch)
            batch.clear()
    # Boundary & fallback cases around cut (above 2^53).
    edges = [
        {"project_id": P1, "trace_id": "t_e", "span_id": "e_below", "id": "e_below", "ingested_at_ns": cut - 1, "_version": cut - 1},
        {"project_id": P1, "trace_id": "t_e", "span_id": "e_ing_eq", "id": "e_ing_eq", "ingested_at_ns": cut, "_version": 1, "status_message": "m1", "operation_name": "op1"},
        {"project_id": P2, "trace_id": "t_e", "span_id": "e_ver_gt", "id": "e_ver_gt", "ingested_at_ns": 1, "_version": cut + 1, "status_message": "m2", "operation_name": "op2"},
        {"project_id": P1, "trace_id": "t_e", "span_id": "e_both", "id": "e_both", "ingested_at_ns": cut + 5, "_version": cut + 5},
        {"project_id": P1, "trace_id": "t_e", "span_id": "e_lex", "id": "e_lex", "ingested_at_ns": 999999, "_version": 999999},
        # Span omitting _version & ingested_at_ns completely (tests IS NULL fallback stays accurate).
        {"project_id": P1, "trace_id": "t_e", "span_id": "e_bare", "id": "e_bare"},
    ]
    tdb.insert("spans", [
        (json.dumps({
            "start_time": "2026-12-01 00:00:00.000000", "is_deleted": 0, "attributes": {},
            "attrs_string": {"project_id": row["project_id"]}, **row,
        }) + "\n").encode()
        for row in edges
    ])

    reader = DeltaReader(tdb)
    t0 = time.monotonic()
    got = list(reader.rows_after(cut, "spans"))
    elapsed_ms = (time.monotonic() - t0) * 1000
    expected = list(tdb.query(f"SELECT *, status_message, operation_name FROM spans WHERE ingested_at_ns >= {cut} OR _version >= {cut}"))
    by_key = lambda items: {(r["project_id"], r["trace_id"], r["span_id"]): r for r in items}  # noqa: E731
    assert len(got) == len(expected) == 3
    assert by_key(got) == by_key(expected)
    assert {r["span_id"] for r in got} == {"e_ing_eq", "e_ver_gt", "e_both"}
    assert by_key(got)[(P1, "t_e", "e_ing_eq")]["status_message"] == "m1"
    assert by_key(got)[(P2, "t_e", "e_ver_gt")]["operation_name"] == "op2"
    assert elapsed_ms < 2000, f"indexed DeltaReader.rows_after took {elapsed_ms:.1f} ms"



