"""S-04: change-data churn on the PostgreSQL mirror tables and metric tables."""

from __future__ import annotations

import random
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Tuple

import datagen
from harness import Client, Result, Server, chunk_rows, latency_ms, running_server

TITLE = "Mirror-table churn, dictionaries, compaction"

# Real versions are nanoseconds: above 2^53, where a float would lose digits.
VERSION_BASE = 1_798_000_000_000_000_001
DATASET, PROMPT, CELL = "pg_model_hub_dataset_source", "pg_model_hub_prompt_version_source", "pg_model_hub_cell_source"
COLUMNS = {DATASET: ("organization_id", "name"), PROMPT: ("template_id", "version"), CELL: ("dataset_id", "value")}

Change = Tuple[str, Dict[str, Any]]


def make_changes(config: Dict[str, Any]) -> Tuple[List[Change], Dict[str, Dict[str, Dict[str, Any]]]]:
    """Every change event in a random order, and the row each key must end as.

    Half of the rows are updated one to three times, a tenth are deleted, and
    one in twenty old versions is delivered twice, as after a mirror restart.
    """
    rng = random.Random(f"s04-{config['seed']}")
    changes: List[Change] = []
    final: Dict[str, Dict[str, Dict[str, Any]]] = {DATASET: {}, PROMPT: {}, CELL: {}}
    for i in range(config["rows"]):
        table = DATASET if i % 10 == 0 else PROMPT if i % 10 == 1 else CELL
        row_id = datagen.stable_uuid("s04", table, i)
        first, second = COLUMNS[table]
        history = [(f"v1-{i}", 0)]
        if rng.random() < config["updated"]:
            history += [(f"v{n}-{i}-{rng.getrandbits(32):x}", 0) for n in range(2, 2 + rng.randint(1, 3))]
        if rng.random() < config["deleted"]:
            history.append((history[-1][0], 1))
        for step, (value, deleted) in enumerate(history):
            row = {"id": row_id, first: f"parent-{i % 97}", second: value, "_version": VERSION_BASE + i * 8 + step, "is_deleted": deleted}
            changes.append((table, row))
            if step < len(history) - 1 and rng.random() < 0.05:
                changes.append((table, row))
        final[table][row_id] = row
    rng.shuffle(changes)
    return changes, final


def apply_changes(server: Server, changes: List[Change], config: Dict[str, Any]) -> Dict[str, Any]:
    """Send the events from several connections, in batches per table."""
    batches = []
    for table in COLUMNS:
        rows = [row for name, row in changes if name == table]
        for body, count in chunk_rows(rows, max_rows=config["batch_rows"]):
            batches.append((table, body, count, f"cdc-{table}-{len(batches)}"))
    random.Random(1).shuffle(batches)
    begun = time.perf_counter()

    def work(index: int) -> List[Tuple[float, bool]]:
        client = server.client()
        out = []
        for table, body, count, key in batches[index :: config["writers"]]:
            reply = client.insert_body(table, body, key)
            out.append((reply.seconds, reply.inserted() == count))
        client.close()
        return out

    with ThreadPoolExecutor(config["writers"]) as pool:
        replies = [r for part in pool.map(work, range(config["writers"])) for r in part]
    seconds = time.perf_counter() - begun
    return {
        "events": len(changes), "batches": len(batches), "seconds": round(seconds, 3), "events_per_second": round(len(changes) / seconds),
        "failed": sum(not ok for _, ok in replies), "batch_latency_ms": latency_ms([s for s, _ in replies]),
    }


def compare(client: Client, final: Dict[str, Dict[str, Dict[str, Any]]]) -> Tuple[int, List[str]]:
    """Read every mirrored row back and compare all of it."""
    checked, wrong = 0, []
    for table, rows in final.items():
        first, second = COLUMNS[table]
        got = {r[0]: (r[1], r[2], int(r[3])) for r in client.rows(f"SELECT id, {first}, {second}, _version FROM {table}")}
        want = {k: (r[first], r[second], r["_version"]) for k, r in rows.items() if not r["is_deleted"]}
        checked += len(want)
        if got != want:
            missing, extra = want.keys() - got.keys(), got.keys() - want.keys()
            stale = [k for k in want.keys() & got.keys() if want[k] != got[k]]
            wrong.append(f"{table}: missing {len(missing)}, extra {len(extra)}, stale {len(stale)} {[(got[k], want[k]) for k in stale[:1]]}")
    return checked, wrong


def check_dictionaries(result: Result, client: Client, final: Dict[str, Dict[str, Dict[str, Any]]], label: str) -> None:
    for name, table, attributes in (("pg_dataset_dict", DATASET, ("organization_id", "name")), ("pg_prompt_version_dict", PROMPT, ("template_id", "version"))):
        rows = final[table]
        live = {k: tuple(r[a] for a in attributes) for k, r in rows.items() if not r["is_deleted"]}
        gone = [k for k, r in rows.items() if r["is_deleted"]]
        looked = ", ".join(f"dictGet('{name}', '{a}', id)" for a in attributes)
        got = {r[0]: tuple(r[1:]) for r in client.rows(f"SELECT id, {looked} FROM {table}")}
        listed = ", ".join(f"'{k}'" for k in gone[:2000])
        present = client.scalar(f"SELECT sum(dictHas('{name}', x)) FROM (SELECT arrayJoin([{listed}]) AS x)") if gone else 0
        result.gate(f"{label}: {name} has every latest row and no deleted one", got == live and int(present or 0) == 0, f"{len(live)} live, {min(len(gone), 2000)} deleted keys checked, {present} still present")


def dictionary_delay(client: Client, table_row: Dict[str, Any], limit: float) -> Dict[str, Any]:
    """Seconds until a dictionary shows a change on its own."""
    changed = {**table_row, "name": "changed-later", "_version": table_row["_version"] + 5}
    client.insert_rows(DATASET, [changed])
    lookup = f"SELECT dictGet('pg_dataset_dict', 'name', '{changed['id']}')"
    begun = time.perf_counter()
    while time.perf_counter() - begun < limit:
        if client.scalar(lookup) == "changed-later":
            return {"seconds": round(time.perf_counter() - begun, 1), "refreshed_on_its_own": True}
        time.sleep(0.5)
    return {"seconds": limit, "refreshed_on_its_own": False}


def check_metric_tables(result: Result, server: Server, client: Client, config: Dict[str, Any]) -> None:
    """``row_deleted`` is data here: the metric compiler has to read it."""
    count = config["metric_rows"]
    key = {"org_id": "o", "workspace_id": "w", "project_id": "p", "metric_id": "m", "metric_version": 1, "bucket_start": "2026-12-30 00:00:00.000000"}
    rows = [{**key, "group_key": f"g{i}", "unit_count": i, "valid_count": i, "version": 1, "row_deleted": 0} for i in range(count)]
    rows += [{**key, "group_key": f"g{i}", "unit_count": 0, "valid_count": 0, "version": 2, "row_deleted": 1} for i in range(0, count, 10)]
    client.insert_rows("metric_bucket_totals", rows, "buckets")
    marked = len(range(0, count, 10))
    kept = sum(i for i in range(count) if i % 10)

    def state() -> List[int]:
        return [int(x or 0) for x in client.rows("SELECT count(), countIf(row_deleted = 1), sumIf(unit_count, row_deleted = 0) FROM metric_bucket_totals")[0]]

    result.equal("metric_bucket_totals: row_deleted = 1 rows are visible and are the latest", state(), [count, marked, kept])
    # Without an is_deleted column there is no tombstone to drop, and the
    # server says so. Plain FINAL still merges the old versions.
    refused = client.sql("OPTIMIZE TABLE metric_bucket_totals FINAL CLEANUP")
    with server.measure() as usage:
        reply = client.command("OPTIMIZE TABLE metric_bucket_totals FINAL")
    result.metrics.setdefault("optimize", {})["metric_bucket_totals (FINAL)"] = {**usage, "reply": reply.text.strip()}
    result.gate("metric_bucket_totals: row_deleted = 1 rows survive OPTIMIZE FINAL", state() == [count, marked, kept] and str(count) in reply.text.split(), reply.text.strip())
    if refused.status == 400:
        result.finding(
            "OPTIMIZE ... FINAL CLEANUP is refused (HTTP 400) on metric tables, because they have row_deleted and no is_deleted column. "
            "OPTIMIZE ... FINAL works and keeps row_deleted = 1 rows, so those rows are never purged by compaction: the job needs its own DELETE."
        )

    base = {"org_id": "o", "workspace_id": "w", "project_id": "p", "metric_id": "m", "window_start": "2026-12-30 00:00:00.000000",
            "window_end": "2026-12-30 01:00:00.000000", "as_of": "2026-12-30 01:00:00.000000", "status": "ok", "rollup": "overall"}
    client.insert_rows("derived_metric_results", [{**base, "run_id": f"r{i}", "result_id": f"x{i}", "value": float(i)} for i in range(500)], "results")
    got = client.rows("SELECT count(), sum(value) FROM derived_metrics WHERE project_id = 'p' AND status = 'ok' AND rollup = 'overall'")[0]
    result.equal("derived_metrics view returns every result row", [int(got[0]), float(got[1])], [500, float(sum(range(500)))])


def run(result: Result, config: Dict[str, Any], binary: str) -> None:
    changes, final = make_changes(config)
    deleted = sum(r["is_deleted"] for rows in final.values() for r in rows.values())
    with running_server("s04", binary=binary) as server:
        client = server.client()
        with server.measure() as usage:
            summary = apply_changes(server, changes, config)
        result.metrics["churn"] = {"keys": config["rows"], "deleted_keys": deleted, **summary, **usage}
        result.log(f"churn: {summary}")
        result.equal("every change batch was acknowledged", summary["failed"], 0)
        checked, wrong = compare(client, final)
        result.gate("every key shows its latest version and deleted keys are gone", not wrong, f"{checked} live rows compared; {wrong}")
        flagged = sum(int(client.scalar(f"SELECT countIf(is_deleted = 1) FROM {t}") or 0) for t in COLUMNS)
        result.equal("control: rows with is_deleted = 1 are hidden from SELECT", flagged, 0)
        through_view = int(client.scalar("SELECT count() FROM pg_model_hub_dataset"))
        result.equal("the pg_model_hub_dataset view agrees", through_view, sum(not r["is_deleted"] for r in final[DATASET].values()))

        for name in ("pg_dataset_dict", "pg_prompt_version_dict"):
            client.command(f"SYSTEM RELOAD DICTIONARY {name}")
        check_dictionaries(result, client, final, "after reload")
        if config["stale_seconds"]:
            key, row = next((k, r) for k, r in final[DATASET].items() if not r["is_deleted"])
            delay = dictionary_delay(client, row, config["stale_seconds"])
            final[DATASET][key] = {**row, "name": "changed-later", "_version": row["_version"] + 5}
            result.metrics["dictionary_delay"] = delay
            result.finding(
                f"A dictionary showed a changed row after {delay['seconds']}s (LIFETIME is 30 to 60s)." if delay["refreshed_on_its_own"]
                else f"A dictionary still served the old row {delay['seconds']}s after a change, past its 60s LIFETIME. Only SYSTEM RELOAD DICTIONARY refreshed it."
            )

        sizes = {}
        for table in COLUMNS:
            before = server.disk_bytes()
            with server.measure() as usage:
                reply = client.command(f"OPTIMIZE TABLE {table} FINAL CLEANUP")
            sizes[table] = {**usage, "reply": reply.text.strip(), "disk_mb_before": round(before / 1e6, 1), "disk_mb_after": round(server.disk_bytes() / 1e6, 1)}
            live = sum(not r["is_deleted"] for r in final[table].values())
            result.gate(f"{table}: OPTIMIZE FINAL CLEANUP keeps exactly the live rows", str(live) in reply.text.split() and int(client.scalar(f"SELECT count() FROM {table}")) == live, reply.text.strip())
        result.metrics.setdefault("optimize", {}).update(sizes)
        checked, wrong = compare(client, final)
        result.gate("every row is unchanged by compaction", not wrong, f"{checked} rows compared; {wrong}")
        for name in ("pg_dataset_dict", "pg_prompt_version_dict"):
            client.command(f"SYSTEM RELOAD DICTIONARY {name}")
        check_dictionaries(result, client, final, "after compaction")
        check_metric_tables(result, server, client, config)

        # CLEANUP drops the tombstone itself. What does an old event do then?
        gone = {k for k, r in final[CELL].items() if r["is_deleted"]}
        old = {}
        for table, row in changes:
            if table == CELL and row["id"] in gone and not row["is_deleted"]:
                old[row["id"]] = row
        replay = list(old.values())[:200]
        client.insert_rows(CELL, replay, "late-replay")
        listed = ", ".join(f"'{r['id']}'" for r in replay)
        back = int(client.scalar(f"SELECT count() FROM {CELL} WHERE id IN ({listed})"))
        result.metrics["old_events_after_cleanup"] = {"replayed": len(replay), "resurrected": back}
        if back:
            result.finding(f"After OPTIMIZE FINAL CLEANUP, replaying {len(replay)} old change events of deleted keys brought {back} rows back, because CLEANUP removes the tombstone. Run CLEANUP only behind the mirror's confirmed position.")
        result.metrics["peak_memory"] = server.peak()
        result.gate("the memory guard did not stop the server", not server.monitor.tripped, server.peak())
        client.close()
