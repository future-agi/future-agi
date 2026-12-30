"""S-01: high-throughput span ingestion, idempotent replay, exact totals."""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from typing import Any, Dict, List, Sequence

import datagen
from harness import MAX_CHUNK_BYTES, Client, Result, Server, encode_row, latency_ms, running_server

TITLE = "High-throughput span ingestion"


def send_files(job: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Worker process: one writer with one connection."""
    client = Client(job["port"])
    client.request("GET", "/ping")
    time.sleep(max(0.0, job["start_at"] - time.time()))
    out = []
    for item in job["files"]:
        with open(item["path"], "rb") as handle:
            body = handle.read()
        begun = time.time()
        reply = client.insert_body(job["table"], body, item["key"])
        out.append({
            "status": reply.status, "stored": reply.inserted(), "rows": item["rows"], "bytes": item["bytes"],
            "seconds": reply.seconds, "begun": begun, "done": begun + reply.seconds, "replayed": reply.replayed,
            "error": "" if reply.ok else reply.text[:200],
        })
    client.close()
    return out


def generate(pool: ProcessPoolExecutor, job: Dict[str, Any], batches: int, offset: int = 0) -> Dict[str, Any]:
    """Write ``batches`` insert files. ``offset`` keeps their numbers unique."""
    workers = min(8, batches)
    jobs = [{**job, "batches": list(range(offset + i, offset + batches, workers))} for i in range(workers)]
    parts = list(pool.map(datagen.write_span_batches, jobs))
    return {
        "files": sorted((f for p in parts for f in p["files"]), key=lambda f: f["batch"]),
        "ledger": datagen.merge_ledgers([p["ledger"] for p in parts]),
        "traces": [t for p in parts for t in p["traces"]],
    }


def send(pool: ProcessPoolExecutor, server: Server, files: List[Dict[str, Any]], writers: int, table: str = "spans", keep: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """Send files from ``writers`` processes at once and time it wall-clock.

    A sent file is deleted, unless it is in ``keep`` for another round.
    """
    start_at = time.time() + 0.4
    jobs = [{"port": server.port, "files": files[i::writers], "start_at": start_at, "table": table} for i in range(writers)]
    replies = [r for part in pool.map(send_files, jobs) for r in part]
    kept = {f["path"] for f in keep}
    for item in files:
        if item["path"] not in kept:
            os.unlink(item["path"])
    begun, done = min(r["begun"] for r in replies), max(r["done"] for r in replies)
    good = [r for r in replies if r["stored"] == r["rows"]]
    rows, size = sum(r["rows"] for r in good), sum(r["bytes"] for r in good)
    seconds = done - begun
    return {
        "replies": replies, "acknowledged_rows": rows, "failed": len(replies) - len(good),
        "summary": {
            "writers": writers, "batches": len(replies), "rows": rows, "bytes": size, "seconds": round(seconds, 3),
            "spans_per_second": round(rows / seconds), "mb_per_second": round(size / 1e6 / seconds, 1),
            "batch_rows_mean": round(rows / max(1, len(good))), "batch_mb_mean": round(size / 1e6 / max(1, len(good)), 2),
            "batch_latency_ms": latency_ms([r["seconds"] for r in good]),
        },
    }


def stalls(replies: List[Dict[str, Any]], shortest: float = 0.5) -> Dict[str, Any]:
    """Stretches in which not one batch of any writer was acknowledged."""
    ends = sorted(r["done"] for r in replies)
    gaps = [b - a for a, b in zip([min(r["begun"] for r in replies)] + ends, ends) if b - a >= shortest]
    total = ends[-1] - min(r["begun"] for r in replies)
    return {"count": len(gaps), "seconds": round(sum(gaps), 2), "share_of_run": round(sum(gaps) / total, 3), "longest": round(max(gaps, default=0.0), 2)}


def timeline(replies: List[Dict[str, Any]], parts: int = 10) -> List[int]:
    """Spans per second in ``parts`` equal shares of the acknowledged batches."""
    done = sorted((r["done"], r["rows"]) for r in replies)
    size = max(1, len(done) // parts)
    out, since = [], min(r["begun"] for r in replies)
    for start in range(0, len(done) - size + 1, size):
        share = done[start : start + size]
        out.append(round(sum(rows for _, rows in share) / max(1e-6, share[-1][0] - since)))
        since = share[-1][0]
    return out


def compare_sketching(result: Result, pool: ProcessPoolExecutor, base: Dict[str, Any], config: Dict[str, Any], binary: str) -> None:
    """The same rows on two fresh servers, with and without text sketches.

    TrajectDB adds a vector-index node for each LLM, tool, agent or failed
    span until it has 25,000 of them. ``serve`` has no switch for it, so the
    second run sends the rows as kind ``chain``.
    """
    out = {}
    for name, unsketched in (("with_sketches", False), ("without_sketches", True)):
        with running_server("s01ab", binary=binary) as server:
            files = generate(pool, {**base, "folder": str(server.work), "name": name, "unsketched": unsketched}, config["sketch_ab_spans"] // config["batch_spans"], 500_000_000)["files"]
            sent = send(pool, server, files, config["writers"])
            nodes = json.loads(server.client().request("GET", "/api/v1/stats").body)["vector_nodes"]
            out[name] = {**sent["summary"], "stalls": stalls(sent["replies"]), "timeline_spans_per_second": timeline(sent["replies"]), "sketch_nodes": nodes, "failed": sent["failed"]}
            result.log(f"{name}: {out[name]}")
    result.metrics["sketch_comparison"] = out
    result.equal("sketch comparison: every batch was acknowledged", [v["failed"] for v in out.values()], [0, 0])
    slow, fast = out["with_sketches"], out["without_sketches"]
    result.finding(
        f"Automatic text sketches slow a fresh server down: {slow['spans_per_second']} spans/s with them, {fast['spans_per_second']} without, on the same rows. "
        f"Batch p95 {slow['batch_latency_ms']['p95']} against {fast['batch_latency_ms']['p95']} ms; no batch was acknowledged during {slow['stalls']['share_of_run']:.0%} against {fast['stalls']['share_of_run']:.0%} of the run. "
        f"The cost ends when the index reaches its cap ({slow['sketch_nodes']} nodes here). 'serve' has no flag to turn it off."
    )


def check_totals(result: Result, client: Client, ledger: Dict[str, Dict[str, Any]], label: str) -> None:
    """The stored spans add up to the client's ledger, project by project."""
    rows = client.rows(
        "SELECT project_id, count(), uniqExact(trace_id), sum(total_tokens), sum(cost), countIf(status = 'ERROR') "
        "FROM spans GROUP BY project_id"
    )
    stored = {r[0]: r[1:] for r in rows}
    wrong = []
    for project_id, want in ledger.items():
        got = stored.get(project_id)
        exact = got and [int(x) for x in (got[0], got[1], got[2], got[4])] == [want["spans"], want["traces"], want["tokens"], want["errors"]]
        cost = got and abs(got[3] - want["cost_micro"] / 1e6) <= 1e-9 * max(1.0, want["cost_micro"] / 1e6)
        if not exact or not cost:
            wrong.append((project_id, got, {k: want[k] for k in ("spans", "traces", "tokens", "errors", "cost_micro")}))
    extra = set(stored) - set(ledger)
    result.gate(
        f"{label}: spans, traces, tokens, cost and errors match per project",
        not wrong and not extra,
        f"{len(ledger)} projects, {sum(w['spans'] for w in ledger.values())} spans; mismatches {wrong[:2]}, unexpected {len(extra)}",
    )


def check_receipts(result: Result, server: Server) -> None:
    """Idempotency on a plain MergeTree, where nothing else hides a duplicate."""
    client = server.client()
    table = "deleted_traces"
    rows = [{"project_id": "idem", "trace_id": f"t{i}", "reason": "idem"} for i in range(500)]
    body = b"\n".join(map(encode_row, rows))
    count = "SELECT count() FROM deleted_traces WHERE project_id = 'idem'"
    first, again = client.insert_body(table, body, "idem-1"), client.insert_body(table, body, "idem-1")
    result.gate("MergeTree: a repeated key is answered from its receipt", first.inserted() == 500 and again.replayed and again.body == first.body)
    result.equal("MergeTree: a repeated key adds no rows", client.scalar(count), 500)
    client.insert_body(table, body)
    result.equal("MergeTree control: the same body without a key is stored twice", client.scalar(count), 1000)

    # The same key at the same moment from 16 connections.
    replies: List[Any] = []
    barrier = threading.Barrier(16)

    def race() -> None:
        own = server.client()
        own.request("GET", "/ping")
        barrier.wait()
        replies.append(own.insert_body(table, body, "idem-race"))
        own.close()

    threads = [threading.Thread(target=race) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    applied = [r for r in replies if r.ok and not r.replayed]
    conflicts = [r for r in replies if r.status == 409]
    clean = len(applied) + len(conflicts) + sum(r.ok and r.replayed for r in replies) == 16
    result.gate(
        "MergeTree: 16 simultaneous sends of one key store it once",
        client.scalar(count) == 1500 and len(applied) == 1 and clean and all("retry-after" in r.headers for r in conflicts),
        f"applied {len(applied)}, 409 with Retry-After {len(conflicts)}, replayed {16 - len(applied) - len(conflicts)}, rows {client.scalar(count)}",
    )
    client.close()


def run(result: Result, config: Dict[str, Any], binary: str) -> None:
    context = get_context("spawn")
    with running_server("s01", binary=binary) as server, ProcessPoolExecutor(max(config["writer_sweep"] + [config["writers"]]), mp_context=context) as pool:
        projects = config["projects"]
        # One project gets half of all traffic; the others share the rest.
        weights = [0.5] + [0.5 / (projects - 1)] * (projects - 1)
        base = {
            "seed": f"s01-{config['seed']}", "projects": list(range(projects)), "weights": weights,
            "folder": str(server.work), "spans": config["batch_spans"], "now_ns": time.time_ns(),
        }
        client = server.client()
        ledgers = []

        batches = -(-config["spans"] // config["batch_spans"])
        begun = time.perf_counter()
        main = generate(pool, {**base, "name": "main"}, batches)
        ledgers.append(main["ledger"])
        payload = sum(f["bytes"] for f in main["files"])
        result.log(f"generated {sum(f['rows'] for f in main['files'])} spans, {payload / 1e6:.0f} MB in {time.perf_counter() - begun:.1f}s")

        replay_files = main["files"][:: max(1, round(1 / config["replay_fraction"]))]
        with server.measure() as usage:
            sent = send(pool, server, main["files"], config["writers"], keep=replay_files)
        result.metrics["ingest"] = {**sent["summary"], **usage, "stalls": stalls(sent["replies"]), "timeline_spans_per_second": timeline(sent["replies"])}
        result.log(f"main run: {sent['summary']} stalls {result.metrics['ingest']['stalls']}")
        result.equal("every batch was acknowledged with its row count", sent["failed"], 0)
        result.gate("the run reached its span count", sent["acknowledged_rows"] >= config["spans"], f"{sent['acknowledged_rows']} >= {config['spans']}")
        result.equal("the count is exact right after the last acknowledgement", client.scalar("SELECT count() FROM spans"), sent["acknowledged_rows"])
        check_totals(result, client, datagen.merge_ledgers(ledgers), "after ingest")

        # Same keys, same bodies: the receipts must answer.
        replay = send(pool, server, replay_files, config["writers"], keep=replay_files)
        result.metrics["replay_same_key"] = replay["summary"]
        result.gate(
            "every replayed batch came back from its receipt",
            replay["failed"] == 0 and all(r["replayed"] for r in replay["replies"]),
            f"{sum(r['replayed'] for r in replay['replies'])} of {len(replay_files)} batches, {replay['acknowledged_rows']} spans",
        )
        # New keys, same bodies: the span identity must replace, not add.
        resend = send(pool, server, [{**f, "key": f["key"] + "-again"} for f in replay_files], config["writers"])
        result.metrics["resend_new_key"] = resend["summary"]
        result.gate("a resend under new keys was applied, not replayed", resend["failed"] == 0 and not any(r["replayed"] for r in resend["replies"]))
        result.equal("replay and resend add no spans", client.scalar("SELECT count() FROM spans"), sent["acknowledged_rows"])
        check_totals(result, client, datagen.merge_ledgers(ledgers), "after replay and resend")
        check_receipts(result, server)

        # Throughput against writers, then inserts filled to the chunk limit.
        result.metrics["writer_sweep"] = []
        for writers in config["writer_sweep"]:
            count = max(writers, config["sweep_spans"] // config["batch_spans"])
            part = generate(pool, {**base, "name": f"sweep{writers}"}, count, 1_000_000 * writers)
            ledgers.append(part["ledger"])
            swept = send(pool, server, part["files"], writers)
            result.equal(f"{writers} writers: every batch acknowledged", swept["failed"], 0)
            result.metrics["writer_sweep"].append(swept["summary"])
            result.log(f"sweep {swept['summary']}")
        full = generate(pool, {**base, "name": "full", "spans": 10_000}, config["full_chunks"], 900_000_000)
        ledgers.append(full["ledger"])
        chunk = send(pool, server, full["files"], min(4, config["full_chunks"]))
        result.metrics["full_chunks"] = chunk["summary"]
        largest = max(f["bytes"] for f in full["files"])
        result.gate(
            "inserts at the 3.5 MiB chunk limit are accepted",
            chunk["failed"] == 0 and 0.9 * MAX_CHUNK_BYTES < largest <= MAX_CHUNK_BYTES, f"largest {largest} bytes",
        )
        total = datagen.merge_ledgers(ledgers)
        spans = sum(p["spans"] for p in total.values())
        result.equal("final count is exact", client.scalar("SELECT count() FROM spans"), spans)
        check_totals(result, client, total, "final")

        sent_bytes = payload + sum(s["bytes"] for s in result.metrics["writer_sweep"] + [chunk["summary"]])
        before = server.disk_bytes()
        with server.measure() as flush:
            client.command("FLUSH")
        with server.measure() as compact:
            client.command("COMPACT")
        result.metrics["storage"] = {
            "spans": spans, "json_mb": round(sent_bytes / 1e6, 1), "disk_mb_before_flush": round(before / 1e6, 1),
            "disk_mb_after_compact": round(server.disk_bytes() / 1e6, 1), "bytes_per_span": round(server.disk_bytes() / spans),
            "disk_breakdown_mb": server.disk_breakdown_mb(), "segments": client.metric("trajectdb_columnar_segments"),
            "segment_mb": round(client.metric("trajectdb_columnar_disk_bytes") / 1e6, 1), "flush": flush, "compact": compact,
        }
        result.equal("count is unchanged by flush and compaction", client.scalar("SELECT count() FROM spans"), spans)
        check_totals(result, client, total, "after compaction")
        result.metrics["peak_memory"] = server.peak()
        result.gate("the memory guard did not stop the server", not server.monitor.tripped, server.peak())
        result.target("batch acknowledgement p99 (ms)", result.metrics["ingest"]["batch_latency_ms"]["p99"], 200)
        client.close()
        server.destroy()
        if config["sketch_ab_spans"]:
            compare_sketching(result, pool, base, config, binary)
