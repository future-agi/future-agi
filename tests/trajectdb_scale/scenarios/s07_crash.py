"""S-07: SIGKILL under concurrent writes, then restart on the same data.

A SQLite file on the client is the witness. A batch is "sent" before its first
byte leaves and "acked" only once its whole 200 reply was read, so a batch the
kill interrupted is known to be unknown.

SIGKILL ends the process, not the machine: it proves nothing about power loss.
"""

from __future__ import annotations

import random
import sqlite3
import threading
import time
from typing import Any, Dict, List, Tuple

import datagen
from harness import Client, Result, Server, encode_row, latency_ms, running_server

TITLE = "SIGKILL durability and restart"

# Table -> column that carries the batch id. deleted_traces is a plain
# MergeTree: the only one of these where a second copy would be visible.
TAGS = {"spans": "release", "syn": "file_id", "pg_model_hub_cell": "dataset_id", "deleted_traces": "reason"}


class Witness:
    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.db.execute("CREATE TABLE batches (id TEXT PRIMARY KEY, target TEXT, rows INTEGER, checksum INTEGER, cycle INTEGER, state TEXT, body BLOB)")

    def sent(self, batch: str, table: str, rows: int, checksum: int, cycle: int, body: bytes) -> None:
        with self.lock:
            self.db.execute("INSERT INTO batches VALUES (?, ?, ?, ?, ?, 'sent', ?)", (batch, table, rows, checksum, cycle, body))

    def mark(self, batch: str, state: str) -> None:
        with self.lock:
            self.db.execute("UPDATE batches SET state = ? WHERE id = ?", (state, batch))

    def select(self, where: str, *args: Any) -> List[Tuple[Any, ...]]:
        with self.lock:
            return self.db.execute(f"SELECT id, target, rows, checksum, body FROM batches WHERE {where}", args).fetchall()


def make_batch(rng: random.Random, project: "datagen.Project", vectors: "datagen.VectorSource", table: str, batch: str, config: Dict[str, Any]) -> Tuple[bytes, int, int]:
    """One insert body, its rows, and a checksum the database can compute."""
    now = time.time_ns()
    if table == "spans":
        rows: List[Dict[str, Any]] = []
        while len(rows) < config["batch_rows"]:
            rows += datagen.make_trace(rng, project, now - rng.randrange(86400 * 10**9), now, datagen.new_ledger(), release=batch)
        checksum = sum(r["total_tokens"] for r in rows)
    elif table == "syn":
        rows = []
        for i in range(config["vector_rows"]):
            rows.append({"organization_id": "crash", "eval_id": "kb", "file_id": batch, "chunk_id": str(i), "id": f"{batch}/{i}", "vector": None, "_version": i + 1, "is_deleted": 0})
        lines = [encode_row(r).replace(b'"vector":null', b'"vector":' + vectors.text().encode()) for r in rows]
        return b"\n".join(lines), len(rows), sum(r["_version"] for r in rows)
    elif table == "deleted_traces":
        rows = [{"project_id": "crash", "trace_id": f"{batch}-{i}", "reason": batch, "source": "x" * (i % 7)} for i in range(config["batch_rows"])]
        checksum = sum(i % 7 for i in range(config["batch_rows"]))
    else:
        rows = [{"id": f"{batch}-{i}", "dataset_id": batch, "value": f"value {i}", "_peerdb_version": i + 1, "_peerdb_is_deleted": 0} for i in range(config["batch_rows"])]
        checksum = sum(r["_peerdb_version"] for r in rows)
    return b"\n".join(map(encode_row, rows)), len(rows), checksum


CHECKSUM = {"spans": "sum(total_tokens)", "syn": "sum(_version)", "pg_model_hub_cell": "sum(_peerdb_version)", "deleted_traces": "sum(length(source))"}


def stored_batches(client: Client, table: str) -> Dict[str, Tuple[int, int]]:
    rows = client.rows(f"SELECT {TAGS[table]}, count(), {CHECKSUM[table]} FROM {table} GROUP BY {TAGS[table]}")
    return {r[0]: (int(r[1]), int(r[2] or 0)) for r in rows}


def write_until_killed(server: Server, witness: Witness, cycle: int, config: Dict[str, Any], rng: random.Random) -> Dict[str, Any]:
    """Writers run flat out; the server dies at a random moment among them."""
    stop = threading.Event()
    acked: List[float] = []
    lock = threading.Lock()
    refused: List[str] = []
    tables = list(TAGS)

    def writer(index: int) -> None:
        own = random.Random(f"s07-{config['seed']}-{cycle}-{index}")
        project = datagen.Project("s07", index, users=20, sessions=20)
        vectors = datagen.VectorSource(f"s07-{cycle}-{index}", 384, clusters=8)
        client = server.client(timeout=30)
        number = 0
        while not stop.is_set():
            table = tables[(index + number) % len(tables)]
            batch = f"c{cycle}-w{index}-b{number}"
            number += 1
            body, rows, checksum = make_batch(own, project, vectors, table, batch, config)
            witness.sent(batch, table, rows, checksum, cycle, body)
            try:
                reply = client.insert_body(table, body, f"key-{batch}", resend=False)
            except Exception:  # noqa: BLE001 - the kill; the batch stays "sent"
                return
            if reply.inserted() == rows:
                witness.mark(batch, "acked")
                with lock:
                    acked.append(reply.seconds)
            else:
                witness.mark(batch, "refused")
                with lock:
                    refused.append(f"{table} HTTP {reply.status} {reply.text[:120]}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(config["writers"])]
    for thread in threads:
        thread.start()
    deadline = time.time() + 120
    while len(acked) < config["min_acked"] and time.time() < deadline:
        time.sleep(0.005)
    time.sleep(rng.uniform(0.0, 0.25))
    count = len(acked)
    server.kill9()
    stop.set()
    for thread in threads:
        thread.join()
    return {"acked_at_kill": count, "acked": len(acked), "ack_latency_ms": latency_ms(acked), "refused": refused[:3], "refused_count": len(refused)}


def verify(client: Client, witness: Witness) -> Dict[str, Any]:
    """Compare every batch ever sent with what the database holds."""
    out: Dict[str, Any] = {"lost": [], "damaged": [], "partial": [], "unknown_present": 0, "unknown_absent": 0, "acked": 0, "acked_rows": 0, "stray": 0}
    for table in TAGS:
        stored = stored_batches(client, table)
        known = set()
        for batch, _, rows, checksum, _ in witness.select("target = ? AND state = 'acked'", table):
            known.add(batch)
            got = stored.get(batch)
            out["acked"] += 1
            out["acked_rows"] += rows
            if got is None or got[0] < rows:
                out["lost"].append((table, batch, got, rows))
            elif got != (rows, checksum):
                out["damaged"].append((table, batch, got, (rows, checksum)))
        for batch, _, rows, checksum, _ in witness.select("target = ? AND state = 'sent'", table):
            known.add(batch)
            got = stored.get(batch)
            if got is None:
                out["unknown_absent"] += 1
            elif got == (rows, checksum):
                out["unknown_present"] += 1
            else:
                out["partial"].append((table, batch, got, rows))
        out["stray"] += len(set(stored) - known)
    return out


def run(result: Result, config: Dict[str, Any], binary: str) -> None:
    rng = random.Random(f"s07-{config['seed']}")
    cycles: List[Dict[str, Any]] = []
    with running_server("s07", binary=binary) as server:
        witness = Witness(str(server.work / "witness.sqlite"))
        for cycle in range(config["cycles"]):
            info = write_until_killed(server, witness, cycle, config, rng)
            info["recovery_seconds"] = round(server.start(), 3)
            client = server.client()
            seen = verify(client, witness)
            begun = time.perf_counter()
            client.scalar("SELECT count() FROM spans")
            info["first_query_ms"] = round((time.perf_counter() - begun) * 1000, 2)
            info.update({k: (len(v) if isinstance(v, list) else v) for k, v in seen.items()})
            label = f"cycle {cycle + 1}"
            result.gate(f"{label}: 0 acknowledged batches lost", not seen["lost"], f"{seen['acked']} acked batches, {seen['acked_rows']} rows; lost {seen['lost'][:2]}")
            result.gate(f"{label}: acknowledged batches are complete and unchanged", not seen["damaged"], seen["damaged"][:2])
            result.gate(f"{label}: an interrupted batch is stored whole or not at all", not seen["partial"], f"present {seen['unknown_present']}, absent {seen['unknown_absent']}, partial {seen['partial'][:2]}")
            result.gate(f"{label}: no writes were refused before the kill, no rows of unknown origin", info["refused_count"] == 0 and seen["stray"] == 0, info["refused"])

            # What a client does next: send every unanswered batch again under
            # the same key. Also on the plain MergeTree, where a batch that
            # had been stored would double if its receipt were lost.
            for batch, table, rows, _, body in witness.select("state = 'sent'"):
                reply = client.insert_body(table, body, f"key-{batch}")
                if reply.inserted() != rows:
                    raise RuntimeError(f"retry of {batch}: HTTP {reply.status} {reply.text[:200]}")
                witness.mark(batch, "acked")
            again = verify(client, witness)
            result.gate(
                f"{label}: after the retries every batch is there exactly once",
                not again["lost"] and not again["damaged"] and not again["partial"] and again["stray"] == 0 and again["unknown_present"] + again["unknown_absent"] == 0,
                f"{again['acked']} batches, {again['acked_rows']} rows",
            )
            acked = witness.select("target = 'deleted_traces' AND state = 'acked' AND cycle = ? LIMIT 10", cycle)
            for batch, table, _, _, body in acked:
                client.insert_body(table, body, f"key-{batch}")
            stored = stored_batches(client, "deleted_traces")
            grown = [b for b, _, rows, _, _ in acked if stored[b][0] != rows]
            result.gate(f"{label}: repeating acknowledged MergeTree inserts under their old keys adds nothing", bool(acked) and not grown, f"{len(acked)} batches, grown {grown[:3]}")
            cycles.append(info)
            result.log(f"{label}: {info}")
            client.close()
        client = server.client()
        # A stored vector must still find itself.
        sample = client.rows("SELECT id, vector FROM syn ORDER BY id LIMIT 20")
        good = 0
        for row_id, vector in sample:
            text = "[" + ",".join(repr(float(x)) for x in vector) + "]"
            near = client.rows(f"SELECT id, cosineDistance(vector, {text}) AS distance FROM syn WHERE organization_id = 'crash' ORDER BY distance LIMIT 1")
            good += near[0][0] == row_id and abs(near[0][1]) < 1e-5
        result.equal("recovered vectors are searchable", good, len(sample))
        checked = client.sql("VERIFY INTEGRITY")
        result.gate("the server's own integrity check passes", checked.ok, checked.text[:300])
        result.equal("the server reports no corrupted objects", client.metric("trajectdb_scrub_corrupted_objects"), 0.0)
        final = verify(client, witness)
        client.close()
        server.stop()
        seconds = server.start()
        client = server.client()
        result.equal("a clean restart changes nothing", {k: v for k, v in verify(client, witness).items()}, final)
        result.metrics.update({
            "cycles": cycles, "clean_restart_seconds": round(seconds, 3),
            "acked_batches": final["acked"], "acked_rows": final["acked_rows"], "peak_memory": server.peak(),
            "recovery_seconds_max": max(c["recovery_seconds"] for c in cycles),
        })
        client.close()
        witness.db.close()
