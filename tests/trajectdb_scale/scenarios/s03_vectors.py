"""S-03: vector insert, exact recall, latency by slice, isolation, tombstones."""

from __future__ import annotations

import json
import random
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from multiprocessing import get_context
from typing import Any, Dict, List, Optional, Sequence, Tuple

import datagen
from harness import REPO, Client, Result, Server, latency_ms, running_server
from scenarios.s01_ingest import send

TITLE = "Vector search: recall, latency by slice, isolation, deletes"
DIM = 384
K = 10


def vector_text(vector: Sequence[float]) -> str:
    return "[" + ",".join("%.6f" % x for x in vector) + "]"


class Target:
    """What one search is scoped to: an organization, or one of its bases."""

    def __init__(self, org: str, base: Optional[str], parts: Sequence[Dict[str, Any]]) -> None:
        self.org, self.base = org, base
        self.rows = sum(p["rows"] for p in parts)
        self.reference = datagen.load_reference(DIM, parts)

    def sql(self, vector: str, k: int = K) -> str:
        return knn_sql(self.org, vector, where=f"eval_id = '{self.base}'" if self.base else "", k=k)


def knn_sql(org: str, vector: str, *, table: str = "syn", where: str = "", k: int = K) -> str:
    """The backend's similarity query, with the schema pack's column names."""
    clauses = ["is_deleted = 0", *([f"organization_id = '{org}'"] if org else []), *([where] if where else [])]
    return (
        f"SELECT id, organization_id, cosineDistance(vector, {vector}) AS distance FROM {table} "
        f"WHERE {' AND '.join(clauses)} ORDER BY distance ASC LIMIT {k}"
    )


class Queries:
    """Query vectors from the same clusters as a target's first base."""

    def __init__(self, seed: str, target: Target, salt: str) -> None:
        base = target.reference.ids[0].split("/")[1]
        self.source = datagen.VectorSource(f"{seed}:{target.org}:{base}", DIM)
        self.source.rng = random.Random(f"{salt}:{target.org}:{target.base}")

    def text(self) -> str:
        return self.source.text()


def slice_latency(client: Client, seed: str, target: Target, salt: str, samples: int, seconds: float) -> Dict[str, Any]:
    """One query at a time, until ``samples`` or, past 100 of them, ``seconds``."""
    queries = Queries(seed, target, salt)
    wall, server = [], []
    begun = time.perf_counter()
    while len(wall) < samples and (len(wall) < min(samples, 100) or time.perf_counter() - begun < seconds):
        reply = client.sql(target.sql(queries.text()))
        if len(reply.rows()) != K:
            raise RuntimeError(f"{target.org}: {len(reply.rows())} rows")
        wall.append(reply.seconds)
        server.append(reply.server_seconds())
    return {"wall_ms": latency_ms(wall), "server_ms": latency_ms(server)}


def check_recall(client: Client, targets: List[Target], seed: str, count: int, salt: str, skip: Any = None) -> Dict[str, Any]:
    """Compare ``count`` searches with the client's exact search."""
    sources = [Queries(seed, target, salt) for target in targets]
    hidden = [{row for row in t.reference.ids if skip(row)} if skip else None for t in targets]
    recalls, strict, errors, empty = [], [], [], 0
    for i in range(count):
        turn = i % len(targets)
        target, text = targets[turn], sources[turn].text()
        got = [(float(r[2]), r[0]) for r in client.rows(target.sql(text))]
        truth = target.reference.top(datagen.to_float32(text), K, hidden[turn])
        empty += not got
        recalls.append(datagen.recall_at(got, truth, K))
        strict.append(len({r for _, r in got} & {r for _, r in truth}) / K)
        errors += [abs(a[0] - b[0]) for a, b in zip(got, truth)]
    return {
        "queries": count, "recall_at_10": round(sum(recalls) / count, 6), "same_id_set": round(sum(strict) / count, 6),
        "worst_query": min(recalls), "empty": empty, "max_distance_error": max(errors) if errors else None,
    }


def check_isolation(result: Result, server: Server, targets: List[Target], count: int, workers: int) -> None:
    """Search each tenant for a vector that another tenant stores exactly.

    A leaked row would have distance 0 and come first.
    """
    rng = random.Random("isolation")
    plan = []
    while len(plan) < count:
        mine, theirs = rng.sample(targets, 2)
        if mine.org != theirs.org:
            plan.append((mine, theirs, vector_text(theirs.reference.vector(rng.randrange(theirs.rows)))))
    local = threading.local()

    def ask(item: Tuple[Target, Target, str]) -> Tuple[float, int, int, int]:
        if not hasattr(local, "client"):
            local.client = server.client()
        reply = local.client.sql(item[0].sql(item[2]))
        if not reply.ok:
            return reply.seconds, reply.status, 0, 0
        rows = reply.rows()
        foreign = sum(r[1] != item[0].org or not r[0].startswith(item[0].org + "/") for r in rows)
        return reply.seconds, 200, len(rows), foreign

    begun = time.perf_counter()
    with ThreadPoolExecutor(workers) as threads:
        answers = list(threads.map(ask, plan))
    seconds = time.perf_counter() - begun
    result.metrics["concurrent_search"] = {
        "queries": count, "workers": workers, "qps": round(count / seconds, 1), "latency_ms": latency_ms([a[0] for a in answers]),
    }
    client = server.client()
    control = client.rows(knn_sql("", plan[0][2], k=1))
    result.gate("control: without the tenant filter the planted row is found first", control[0][1] == plan[0][1].org and abs(control[0][2]) < 1e-5, control)
    result.gate(
        f"0 rows of another tenant in {count} concurrent searches",
        all(a[1] == 200 and a[2] == K and a[3] == 0 for a in answers),
        f"foreign rows {sum(a[3] for a in answers)}, failed {sum(a[1] != 200 for a in answers)}, short {sum(a[2] != K for a in answers)}",
    )
    client.close()


def run_mixed_dimensions(result: Result, server: Server, config: Dict[str, Any]) -> None:
    """``feedbacks`` and ``dataset_embeddings`` keep 384, 512 and 768 side by side."""
    client = server.client()
    out = {}
    for table, scope in (("feedbacks", "eval_id"), ("dataset_embeddings", "dataset_id")):
        references = {(org, dim): datagen.ReferenceIndex(dim) for org in ("mix-a", "mix-b") for dim in (384, 512, 768)}
        sources = {dim: datagen.VectorSource(f"{config['seed']}:{table}", dim) for dim in (384, 512, 768)}
        rows = []
        for i in range(config["mixed_rows"]):
            org, dim = ("mix-a", "mix-b")[i % 2], (384, 512, 768)[i % 3]
            vector = datagen.to_float32(sources[dim].text())
            row_id = f"{org}/{i}"
            references[(org, dim)].add(row_id, vector)
            row = {"organization_id": org, scope: "scope-1", "id": row_id, "input_type": "text", "vector_dim": dim,
                   "vector": [round(x, 6) for x in vector], "_version": 1, "is_deleted": 0}
            row["item_key" if table == "feedbacks" else "cell_id"] = f"k{i}"
            rows.append(row)
        begun = time.perf_counter()
        client.insert_rows(table, rows, f"mixed-{table}")
        insert_seconds = time.perf_counter() - begun
        recalls, wall, unfiltered_ok = [], [], True
        for (org, dim), reference in references.items():
            for _ in range(config["mixed_queries"]):
                text = sources[dim].text()
                where = f"{scope} = 'scope-1' AND vector_dim = {dim}"
                reply = client.sql(knn_sql(org, text, table=table, where=where))
                wall.append(reply.seconds)
                truth = reference.top(datagen.to_float32(text), K)
                recalls.append(datagen.recall_at([(float(r[2]), r[0]) for r in reply.rows()], truth, K))
                # Without the dimension filter other lengths have no distance
                # and must sort behind every real match.
                loose = client.rows(knn_sql(org, text, table=table, where=f"{scope} = 'scope-1'"))
                unfiltered_ok = unfiltered_ok and [r[0] for r in loose] == [r[0] for r in reply.rows()]
        out[table] = {"rows": len(rows), "rows_per_second": round(len(rows) / insert_seconds), "latency_ms": latency_ms(wall), "recall_at_10": sum(recalls) / len(recalls)}
        result.gate(f"{table}: exact recall in 384, 512 and 768 dimensions", min(recalls) == 1.0, f"{len(recalls)} queries, worst {min(recalls)}")
        result.gate(f"{table}: rows of another dimension never outrank a real match", unfiltered_ok)
    result.metrics["mixed_dimensions"] = out
    client.close()


def run_semantic_cache(result: Result, server: Server, config: Dict[str, Any]) -> None:
    """The gateway's 256-dimension cache: exact lookups, expiry, TTL cleanup."""
    client = server.client()
    source = datagen.VectorSource(f"{config['seed']}:cache", 256)
    now, count = int(time.time()), config["cache_rows"]
    rows = []
    for i in range(count):
        expires = now - 3600 if i % 10 == 0 else now + 86400
        rows.append({
            "cache_scope": f"scope-{i % 20}", "model": "gpt-4o", "cache_entity_sig": f"token-{i}", "cache_key": f"key-{i}",
            "response_json": json.dumps({"id": i, "choices": [{"text": "answer " * 20}]}), "expires_at": expires, "expires_at_dt": expires,
            "embedding": json.loads(source.text()), "_version": 1, "is_deleted": 0,
        })
    client.insert_rows("agentcc_semantic_cache", rows, "cache")
    lookup = (
        "SELECT cache_scope, model, cache_entity_sig, response_json FROM agentcc_semantic_cache WHERE cache_scope = {scope:String} "
        "AND model = {model:String} AND cache_entity_sig = {token:String} AND expires_at > {now_unix:Int64} AND is_deleted = 0 LIMIT 1"
    )
    rng = random.Random("cache")
    wall, wrong, expired_hits = [], 0, 0
    for i in rng.sample(range(count), min(500, count)):
        reply = client.sql(lookup, params={"scope": f"scope-{i % 20}", "model": "gpt-4o", "token": f"token-{i}", "now_unix": str(now)})
        wall.append(reply.seconds)
        got = reply.rows()
        if i % 10 == 0:
            expired_hits += len(got)
        else:
            wrong += len(got) != 1 or json.loads(got[0][3])["id"] != i
    near = client.rows(
        f"SELECT cache_entity_sig, cosineDistance(embedding, {vector_text(rows[1]['embedding'])}) AS distance FROM agentcc_semantic_cache "
        f"WHERE cache_scope = 'scope-1' AND expires_at > {now} ORDER BY distance LIMIT 1"
    )
    result.gate("semantic cache: every live entry is found, no expired one is", wrong == 0 and expired_hits == 0 and near[0][0] == "token-1", f"{len(wall)} lookups, wrong {wrong}, expired hits {expired_hits}")
    before = int(client.scalar("SELECT count() FROM agentcc_semantic_cache"))
    with server.measure() as usage:
        client.command("OPTIMIZE TABLE agentcc_semantic_cache FINAL CLEANUP")
    after = int(client.scalar("SELECT count() FROM agentcc_semantic_cache"))
    live = sum(1 for i in range(count) if i % 10)
    result.gate("semantic cache: OPTIMIZE applies the TTL", after == live, f"{before} rows before, {after} after, {live} unexpired")
    if before > live:
        result.finding(f"TTL rows stay readable until compaction: {before - live} expired cache rows were still returned by count() before OPTIMIZE. Readers must keep the expires_at predicate.")
    result.metrics["semantic_cache"] = {"rows": count, "lookup_ms": latency_ms(wall), "optimize": usage}
    result.target("semantic cache lookup p99 (ms)", latency_ms(wall)["p99"], 15)
    client.close()


def check_backend_columns(result: Result, client: Client, org: str, vector: str) -> None:
    """Does the backend's own search SQL match the schema pack's columns?

    TrajectDB answers a query on an unknown column with no rows and no error,
    so a mismatch would look like an empty knowledge base.
    """
    adapter = REPO / "futureagi" / "agentic_eval" / "core" / "database" / "tdb_vector.py"
    source = adapter.read_text() if adapter.is_file() else ""
    if "cosineDistance(embedding" not in source:
        return
    columns = [r[0] for r in client.rows("DESCRIBE TABLE syn")]
    reply = client.sql(
        f"SELECT *, cosineDistance(embedding, {vector}) AS distance FROM syn WHERE is_deleted = 0 AND embedding IS NOT NULL "
        f"AND length(embedding) = {DIM} AND organization_id = '{org}' ORDER BY distance ASC LIMIT {K}"
    )
    rows = len(reply.rows()) if reply.ok else f"HTTP {reply.status}"
    result.metrics["backend_search_sql"] = {"queries_column": "embedding", "syn_has_column": "embedding" in columns, "rows": rows}
    if "embedding" not in columns:
        result.finding(
            f"The backend's search SQL (tdb_vector.py) filters on column 'embedding', but the schema pack's syn table only has 'vector'. "
            f"Run live, that SQL returned {rows} rows and no error, where the same search on 'vector' returned {K}."
        )


def run(result: Result, config: Dict[str, Any], binary: str) -> None:
    seed = f"s03-{config['seed']}"
    bases = [("elephant", f"kb-{i}", rows) for i, rows in enumerate(config["elephant"])]
    bases += [(f"small-{i:02d}", "kb-main", config["small_rows"]) for i in range(config["small_tenants"])]
    total = sum(rows for _, _, rows in bases)
    with running_server("s03", binary=binary) as server, ProcessPoolExecutor(4, mp_context=get_context("spawn")) as pool:
        client = server.client()
        made = list(pool.map(datagen.write_vector_batches, [
            {"seed": seed, "org": org, "base": base, "rows": rows, "dim": DIM, "batch_rows": config["batch_rows"], "folder": str(server.work)} for org, base, rows in bases
        ]))
        files = [f for m in made for f in m["files"]]
        random.Random(seed).shuffle(files)
        with server.measure() as usage:
            sent = send(pool, server, files, 4, "syn")
        summary = sent["summary"]
        summary["vectors_per_second"] = summary.pop("spans_per_second")
        result.metrics["insert"] = {**summary, **usage}
        result.equal("every vector batch was acknowledged", sent["failed"], 0)
        result.equal("the vector count is exact", int(client.scalar("SELECT count() FROM syn")), total)
        client.command("FLUSH")
        result.metrics["disk_mb_loaded"] = round(server.disk_bytes() / 1e6, 1)

        # One target per knowledge base, and the large organization as a whole.
        elephant = [m for m in made if m["org"] == "elephant"]
        targets = [Target(m["org"], m["base"], [m]) for m in made] + [Target("elephant", None, elephant)]
        small = [t for t in targets if t.org != "elephant"]
        ladder = sorted({t.rows: t for t in targets}.values(), key=lambda t: t.rows)
        recall = check_recall(client, targets, seed, config["recall_queries"], "recall")
        result.metrics["recall"] = recall
        result.gate("recall@10 is 1.000 against the exact client-side search", recall["recall_at_10"] == 1.0 and recall["empty"] == 0, recall)

        curve = {}
        for target in ladder:
            curve[str(target.rows)] = slice_latency(client, seed, target, "curve", config["latency_samples"], config["latency_seconds"])
            result.log(f"slice {target.rows}: {curve[str(target.rows)]['wall_ms']}")
        result.metrics["latency_by_slice"] = curve
        sizes = [t.rows for t in ladder]
        p50 = [curve[str(n)]["wall_ms"]["p50"] for n in sizes]
        slope = (p50[-1] - p50[0]) / (sizes[-1] - sizes[0])
        result.metrics["ms_per_1000_vectors"] = round(slope * 1000, 3)
        for budget in (50, 200):
            fits = [n for n in sizes if curve[str(n)]["wall_ms"]["p99"] <= budget]
            result.metrics[f"largest_measured_slice_with_p99_under_{budget}ms"] = max(fits) if fits else None
            result.metrics[f"extrapolated_slice_with_p50_at_{budget}ms"] = round(sizes[0] + (budget - p50[0]) / slope)
        result.finding(
            f"Exact search over a custom table costs {slope * 1000:.1f} ms per 1,000 vectors of 384 dimensions, in a straight line: "
            + ", ".join(f"{n} vectors p50 {curve[str(n)]['wall_ms']['p50']} / p99 {curve[str(n)]['wall_ms']['p99']} ms" for n in sizes)
            + f". On that line p50 reaches 200 ms near {result.metrics['extrapolated_slice_with_p50_at_200ms']} vectors."
        )
        for n in sizes:
            result.target(f"kNN p99 at {n} vectors (ms)", curve[str(n)]["wall_ms"]["p99"], 50)

        check_isolation(result, server, targets, config["leak_queries"], config["leak_workers"])
        check_backend_columns(result, client, small[0].org, vector_text(small[0].reference.vector(0)))

        # Delete every fifth vector by appending a tombstone, as the backend does.
        def gone(row_id: str) -> bool:
            return int(row_id.rsplit("/", 1)[1]) % 5 == 0

        def tombstone(org: str, base: str, i: int) -> Dict[str, Any]:
            return {"organization_id": org, "eval_id": base, "file_id": f"file-{i // 50}", "chunk_id": f"chunk-{i}",
                    "id": f"{org}/{base}/{i}", "vector": None, "_version": 2, "is_deleted": 1}

        # First one at a time: is each gone in the very next search?
        late, target = 0, small[1]
        for i in range(0, 5 * config["single_deletes"], 5):
            vector, row_id = vector_text(target.reference.vector(i)), target.reference.ids[i]
            shown = client.rows(target.sql(vector, 1))[0][0] == row_id
            client.insert_rows("syn", [tombstone(target.org, target.base, i)], f"single-{i}")
            late += not shown or row_id in {r[0] for r in client.rows(target.sql(vector))}
        result.equal(f"each of {config['single_deletes']} deleted vectors is missing from the very next search", late, 0)

        stones = [tombstone(org, base, i) for org, base, rows in bases for i in range(0, rows, 5)]
        begun = time.perf_counter()
        client.insert_rows("syn", stones, "bulk-delete")
        delete_seconds = time.perf_counter() - begun
        counts = {(r[0], r[1]): int(r[2]) for r in client.rows("SELECT organization_id, eval_id, count() FROM syn GROUP BY organization_id, eval_id")}
        want = {(org, base): rows - len(range(0, rows, 5)) for org, base, rows in bases}
        result.gate("20% deleted: counts per knowledge base are exact at once", counts == want, f"{len(stones)} deleted, {sum(counts.values())} left of {total}")
        after_delete = check_recall(client, targets, seed, max(10, config["recall_queries"] // 2), "after-delete", gone)
        result.gate("recall@10 is 1.000 over the rows that are left", after_delete["recall_at_10"] == 1.0, after_delete)
        short = max(10, config["latency_samples"] // 5)
        with_stones = {str(t.rows): slice_latency(client, seed, t, "stones", short, 20)["wall_ms"] for t in ladder}

        # Compact while a small tenant keeps searching.
        reads: List[Tuple[float, int]] = []
        done = threading.Event()

        def keep_reading() -> None:
            own, queries = server.client(), Queries(seed, small[-1], "during")
            while not done.is_set():
                reply = own.sql(small[-1].sql(queries.text()))
                reads.append((reply.seconds, reply.status))
            own.close()

        reader = threading.Thread(target=keep_reading)
        reader.start()
        disk_before = server.disk_bytes()
        with server.measure() as optimize:
            reply = client.command("OPTIMIZE TABLE syn FINAL CLEANUP")
        done.set()
        reader.join()
        optimize["reply"] = reply.text.strip()
        optimize["disk_mb_before"], optimize["disk_mb_after"] = round(disk_before / 1e6, 1), round(server.disk_bytes() / 1e6, 1)
        optimize["reads_during_ms"] = latency_ms([r[0] for r in reads])
        live = sum(want.values())
        result.gate("OPTIMIZE FINAL CLEANUP leaves exactly the live rows", int(client.scalar("SELECT count() FROM syn")) == live and str(live) in reply.text.split(), reply.text.strip())
        result.gate("searches kept working during compaction", bool(reads) and all(r[1] == 200 for r in reads), optimize["reads_during_ms"])
        after_optimize = check_recall(client, targets, seed, max(10, config["recall_queries"] // 2), "after-optimize", gone)
        result.gate("recall@10 is 1.000 after compaction", after_optimize["recall_at_10"] == 1.0, after_optimize)
        compacted = {str(t.rows): slice_latency(client, seed, t, "compacted", short, 20)["wall_ms"] for t in ladder}
        result.metrics["deletes"] = {
            "tombstones": len(stones), "tombstones_per_second": round(len(stones) / delete_seconds), "optimize": optimize,
            "latency_with_tombstones_ms": with_stones, "latency_after_optimize_ms": compacted,
        }
        run_mixed_dimensions(result, server, config)
        run_semantic_cache(result, server, config)
        result.metrics["peak_memory"] = server.peak()
        result.gate("the memory guard did not stop the server", not server.monitor.tripped, server.peak())
        client.close()
