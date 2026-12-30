"""S-06: trace erasure, the deleted-traces list, and late spans.

``PURGE TRACE`` removes what is stored. It does not refuse the same trace
later: that is the job of the writer, which asks ``deleted_traces`` first. The
suite measures both, and gates on the writer's rule.
"""

from __future__ import annotations

import json
import random
import time
from typing import Any, Dict, List, Sequence, Set, Tuple

import datagen
from harness import HOST, Client, Result, chunk_rows, latency_ms, load_schema_modules, running_server

TITLE = "Erasure, late spans, retention"

# The collector's lookup (fi-collector/pkg/tdbwriter/deleted_traces.go), and
# its page size.
LOOKUP = (
    "SELECT DISTINCT trace_id FROM deleted_traces WHERE project_id = {project_id:String} "
    "AND trace_id IN {trace_ids:Array(String)}"
)
PAGE = 100


def deleted_among(client: Client, project_id: str, trace_ids: Sequence[str]) -> Tuple[Set[str], List[float]]:
    found: Set[str] = set()
    seconds = []
    unique = sorted(set(trace_ids))
    for start in range(0, len(unique), PAGE):
        page = "[" + ",".join(f"'{t}'" for t in unique[start : start + PAGE]) + "]"
        reply = client.sql(LOOKUP, params={"project_id": project_id, "trace_ids": page})
        found |= {r[0] for r in reply.rows()}
        seconds.append(reply.seconds)
    return found, seconds


def guarded_insert(client: Client, rows: List[Dict[str, Any]]) -> Tuple[int, int, List[float]]:
    """Insert spans as the collector does: drop those of deleted traces.

    A failed lookup raises. It never counts as "nothing was deleted".
    """
    by_project: Dict[str, List[str]] = {}
    for row in rows:
        by_project.setdefault(row["project_id"], []).append(row["trace_id"])
    gone: Set[Tuple[str, str]] = set()
    seconds: List[float] = []
    for project_id, trace_ids in by_project.items():
        found, took = deleted_among(client, project_id, trace_ids)
        gone |= {(project_id, t) for t in found}
        seconds += took
    kept = [r for r in rows if (r["project_id"], r["trace_id"]) not in gone]
    if kept:
        client.insert_rows("spans", kept)
    return len(kept), len(rows) - len(kept), seconds


def late_spans(rng: random.Random, project: "datagen.Project", trace_id: str, version: int) -> List[Dict[str, Any]]:
    """New spans that a slow exporter sends for a trace that is gone."""
    rows = datagen.make_trace(rng, project, version - 3600 * 10**9, version, datagen.new_ledger())[:3]
    return [{**row, "trace_id": trace_id} for row in rows]


def in_list(values: Sequence[str]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def run(result: Result, config: Dict[str, Any], binary: str) -> None:
    rng = random.Random(f"s06-{config['seed']}")
    apply_schema, retention = load_schema_modules()
    with running_server("s06", binary=binary) as server:
        client = server.client()
        now = time.time_ns()
        projects = [datagen.Project(f"s06-{config['seed']}", i) for i in range(4)]
        sizes: Dict[str, int] = {}
        owner: Dict[str, "datagen.Project"] = {}
        rows: List[Dict[str, Any]] = []
        for i in range(config["traces"]):
            project = projects[i % 4]
            trace = datagen.make_trace(rng, project, now - rng.randrange(7 * 86400 * 10**9), now, datagen.new_ledger())
            sizes[trace[0]["trace_id"]] = len(trace)
            owner[trace[0]["trace_id"]] = project
            rows += trace
        for index, (body, count) in enumerate(chunk_rows(rows, max_rows=1000)):
            if client.insert_body("spans", body, f"load-{index}").inserted() != count:
                raise RuntimeError("the test traces were not stored")
        total = len(rows)
        result.equal("test traces are stored", int(client.scalar("SELECT count() FROM spans")), total)
        doomed = rng.sample(sorted(sizes), config["purge"])
        kept_rows = total - sum(sizes[t] for t in doomed)
        scores = [{"trace_id": t, "name": "quality", "value_num": 0.5, "score_id": f"score-{t}", "project_id": owner[t].project_id} for t in [*doomed, *sorted(set(sizes) - set(doomed))[: len(doomed)]]]
        stored = client.request("POST", "/api/v1/scores", json.dumps(scores).encode(), {"Content-Type": "application/json"})
        result.gate("scores are stored for deleted and kept traces", stored.status in (200, 201), stored.text[:200])

        # The application's own retention module does the erasure.
        http = apply_schema.TrajectDBHTTP(f"http://{HOST}:{server.port}")
        items = [retention.RetentionItem(owner[t].project_id, t, reason="user_delete", source="scale-suite") for t in doomed]
        dry = retention.run_retention(http, items, dry_run=True)
        result.gate("a dry run deletes nothing", dry.dry_run and int(client.scalar("SELECT count() FROM spans")) == total)
        purges = []
        with server.measure() as usage:
            for item in items:
                begun = time.perf_counter()
                # Records the trace in deleted_traces, then erases it.
                retention.purge_trace(http, item.project_id, item.trace_id, reason=item.reason, source=item.source)
                purges.append(time.perf_counter() - begun)
        result.metrics["purge"] = {"traces": len(doomed), "spans": total - kept_rows, "store_spans": total, "purge_ms": latency_ms(purges), **usage}
        result.log(f"purge: {result.metrics['purge']}")

        result.equal("spans of deleted traces are gone, all others remain", int(client.scalar("SELECT count() FROM spans")), kept_rows)
        listed = in_list(doomed)
        result.equal("no span, trace or score of a deleted trace is readable", [
            int(client.scalar(f"SELECT count() FROM {table} WHERE trace_id IN ({listed})")) for table in ("spans", "traces", "scores")
        ], [0, 0, 0])
        result.equal("scores of kept traces remain", int(client.scalar("SELECT count() FROM scores")), len(doomed))
        found = {r[0] for r in client.rows("SELECT trace_id FROM deleted_traces")}
        result.gate("deleted_traces lists every deleted id", found == set(doomed), f"{len(found)} of {len(doomed)}")
        flagged = int(client.scalar("SELECT count() FROM spans WHERE is_deleted = 1"))
        result.equal("spans cannot answer the question: is_deleted = 1 matches nothing", flagged, 0)

        # Without the guard, does the server refuse a deleted trace?
        probe = doomed[: max(3, len(doomed) // 10)]
        raw = [row for t in probe for row in late_spans(rng, owner[t], t, time.time_ns())]
        client.insert_rows("spans", raw)
        back = int(client.scalar(f"SELECT count() FROM spans WHERE trace_id IN ({in_list(probe)})"))
        result.metrics["unguarded_late_spans"] = {"traces": len(probe), "sent": len(raw), "stored": back}
        if back:
            result.finding(
                f"TrajectDB does not block late spans of a purged trace: {back} of {len(raw)} sent without the writer's lookup were stored and readable. "
                "PURGE TRACE is a one-time erase, so every writer must check deleted_traces first."
            )
        # Purging again removes them, as a periodic sweep would.
        for trace_id in probe:
            retention.purge_trace(http, owner[trace_id].project_id, trace_id, source="second-purge")
        result.equal("a second purge removes the late spans", int(client.scalar(f"SELECT count() FROM spans WHERE trace_id IN ({in_list(probe)})")), 0)

        # With the guard: late spans of every deleted trace, mixed with
        # spans of live traces that must not be lost.
        alive = sorted(set(sizes) - set(doomed))[: len(doomed)]
        late = [row for t in doomed for row in late_spans(rng, owner[t], t, time.time_ns())]
        wanted = [row for t in alive for row in late_spans(rng, owner[t], t, time.time_ns())]
        mixed = late + wanted
        rng.shuffle(mixed)
        stored_count = blocked = 0
        lookups: List[float] = []
        for start in range(0, len(mixed), 500):
            kept, dropped, took = guarded_insert(client, mixed[start : start + 500])
            stored_count, blocked = stored_count + kept, blocked + dropped
            lookups += took
        result.equal("the writer's lookup blocks every late span of a deleted trace and no other", [blocked, stored_count], [len(late), len(wanted)])
        result.equal("deleted traces stay unreadable after the late spans", int(client.scalar(f"SELECT count() FROM spans WHERE trace_id IN ({listed})")), 0)
        result.equal("late spans of live traces are stored", int(client.scalar("SELECT count() FROM spans")), kept_rows + len(wanted))
        result.metrics["guard"] = {"late_spans": len(late), "blocked": blocked, "live_spans": len(wanted), "lookup_ms": latency_ms(lookups), "lookup_page": PAGE}

        # The same trace id in another project was not deleted there.
        other = next(p for p in projects if p is not owner[doomed[0]])
        elsewhere = [{**row, "org_id": other.org_id, "project_id": other.project_id} for row in late_spans(rng, other, doomed[0], time.time_ns())]
        kept, dropped, _ = guarded_insert(client, elsewhere)
        result.equal("a deletion in one project does not block the same id in another", [kept, dropped], [len(elsewhere), 0])

        if config["cleanup"]:
            with server.measure() as usage:
                done = retention.optimize_cleanup(http)
            result.metrics["cleanup"] = {"tables": len(done), **usage}
            result.gate("the retention module's cleanup runs on every table it names", len(done) == len(retention.DEFAULT_CLEANUP_TABLES), done)
        with server.measure() as usage:
            client.command("VACUUM")
        result.metrics["vacuum"] = usage
        result.equal("VACUUM brings nothing back", int(client.scalar(f"SELECT count() FROM spans WHERE trace_id IN ({in_list(doomed[1:])})")), 0)

        # An erasure must also survive a restart of the server.
        before = int(client.scalar("SELECT count() FROM spans"))
        client.close()
        server.stop()
        server.start()
        client = server.client()
        result.equal("after a restart deleted traces are still gone and the rest is there", [
            int(client.scalar(f"SELECT count() FROM spans WHERE trace_id IN ({in_list(doomed[1:])})")), int(client.scalar("SELECT count() FROM spans")),
            int(client.scalar("SELECT uniqExact(trace_id) FROM deleted_traces")),
        ], [0, before, len(doomed)])
        result.metrics["peak_memory"] = server.peak()
        client.close()
