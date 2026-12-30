"""S-02: concurrent SQL and ATQL reads while spans are being written.

The queried projects are frozen after loading, so every template has an answer
the client knows. Background writers fill other projects of the same table.

Each query carries a different lower time bound from before the first span. It
changes no answer, and it keeps the result cache from answering for the engine.

Some templates exist twice: as the backend writes them today, and rewritten to
the form TrajectDB runs on its columnar path. Both must return the same rows.
"""

from __future__ import annotations

import http.client
import random
import threading
import time
import uuid
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from typing import Any, Callable, Dict, List, Optional, Tuple

import datagen
from harness import Client, Reply, Result, encode_row, latency_ms, running_server
from scenarios.s01_ingest import generate, send

TITLE = "Concurrent SQL and ATQL queries under ingestion"

SPANS = "FROM spans WHERE project_id = '{p}' AND start_ns >= {early}"
JOINED = "s.project_id = '{p}' AND s.start_ns >= {early}"

# name -> (group, weight, statement). {p} project, {t} and {t2} traces, {since}
# a start_ns inside the data window, {early} one before it.
TEMPLATES: Dict[str, Tuple[str, int, str]] = {
    "trace_list": ("observe", 14, "SELECT trace_id, name, start_time, latency_ms, status, end_user_id FROM spans "
        "WHERE project_id = '{p}' AND parent_span_id IS NULL AND start_ns >= {since} ORDER BY start_ns DESC LIMIT 50"),
    "span_list": ("observe", 12, "SELECT id, trace_id, name, observation_type, model, status, total_tokens, cost, start_time FROM spans "
        "WHERE project_id = '{p}' AND observation_type = 'llm' AND start_ns >= {since} ORDER BY start_ns DESC LIMIT 100"),
    "trace_detail": ("observe", 14, f"SELECT id, parent_span_id, name, observation_type, status, start_ns, latency_ms, total_tokens, cost, input, output {SPANS} "
        "AND trace_id = '{t}' ORDER BY start_ns"),
    "timeseries_hourly": ("observe", 8, "SELECT toStartOfHour(start_time) AS hour, count() AS spans, sum(total_tokens) AS tokens, sum(cost) AS cost, "
        f"quantile(0.95)(latency_ms) AS p95, countIf(status = 'ERROR') AS errors {SPANS} GROUP BY hour ORDER BY hour"),
    "cost_by_model": ("observe", 8, f"SELECT model, count() AS spans, sum(total_tokens) AS tokens, sum(cost) AS cost {SPANS} "
        "AND observation_type = 'llm' GROUP BY model ORDER BY cost DESC, model"),
    "error_and_tag_filter": ("observe", 6, f"SELECT count() AS spans {SPANS} AND status = 'ERROR' AND arrayExists(x -> x = 'VIP', tags)"),
    "tag_filter": ("observe", 2, f"SELECT count() AS spans {SPANS} AND arrayExists(x -> x = 'VIP', tags)"),
    "attribute_filter": ("observe", 5, f"SELECT count() {SPANS} AND attributes['customer.tier'] = 'enterprise'"),
    "users_join": ("observe", 5, "SELECT u.end_user_id AS user_id, any(u.user_id_type) AS kind, count() AS spans, sum(s.cost) AS cost FROM spans AS s "
        "INNER JOIN curated_end_users AS u ON s.end_user_id = u.end_user_id AND s.project_id = u.project_id "
        f"WHERE {JOINED} AND u.project_id = '{{p}}' GROUP BY u.end_user_id ORDER BY spans DESC, user_id"),
    "sessions_join": ("observe", 5, "SELECT t.trace_session_id AS session_id, count() AS spans, uniqExact(s.trace_id) AS traces FROM spans AS s "
        "INNER JOIN curated_trace_sessions AS t ON s.trace_session_id = t.trace_session_id AND s.project_id = t.project_id "
        f"WHERE {JOINED} AND t.project_id = '{{p}}' GROUP BY t.trace_session_id ORDER BY spans DESC, session_id"),
    "bench_latency_by_day": ("sql_bench", 4, "SELECT toDate(start_time) AS day, count() AS span_count, quantile(0.5)(latency_ms) AS p50_ms, "
        f"quantile(0.95)(latency_ms) AS p95_ms, quantile(0.99)(latency_ms) AS p99_ms {SPANS} GROUP BY day ORDER BY day"),
    "bench_slowest_traces": ("sql_bench", 4, "SELECT trace_id, count() AS span_count, (max(end_ns) - min(start_ns)) / 1000000 AS duration_ms, "
        f"round(sum(cost), 6) AS total_cost {SPANS} GROUP BY trace_id ORDER BY duration_ms DESC, trace_id LIMIT 20"),
    "bench_costly_users": ("sql_bench", 4, f"WITH spend AS (SELECT end_user_id AS user_id, sum(cost) AS user_cost, count() AS span_count {SPANS} "
        "AND end_user_id IS NOT NULL GROUP BY end_user_id) SELECT user_id, round(user_cost, 6) AS total_cost, span_count, "
        "dense_rank() OVER (ORDER BY user_cost DESC) AS cost_rank, round(user_cost / sum(user_cost) OVER (), 4) AS cost_share "
        "FROM spend ORDER BY cost_rank, user_id LIMIT 50"),
    "atql_trajectory": ("atql_tier1", 3, f"SELECT count(DISTINCT trace_id) {SPANS} AND TRAJECTORY 'LLM >> TOOL(bash, ERROR)'"),
    "atql_matches": ("atql_tier1", 3, f"SELECT count() {SPANS} AND MATCHES 'declined'"),
    "atql_show_tree": ("atql_tier2", 3, "SHOW TREE '{t}'"),
    "atql_diff": ("atql_tier2", 2, "DIFF TRAJECTORIES '{t}' VS '{t2}'"),
    "atql_cluster_failures": ("atql_tier2", 1, "CLUSTER FAILURES K = 4 WHERE project_id = '{p}' AND start_ns >= {early}"),
}

# The same answers without the slow path. Columns that the schema pack adds to
# spans are read row by row; the same value under ``attributes`` is not. A
# join is cheap once the spans are grouped.
REWRITTEN: Dict[str, str] = {
    "cost_by_model": f"SELECT model, count() AS spans, sum(total_tokens) AS tokens, sum(cost) AS cost {SPANS} "
        "AND attributes['observation_type'] = 'llm' GROUP BY model ORDER BY cost DESC, model",
    "span_list": "SELECT id, trace_id, name, attributes['observation_type'] AS observation_type, model, status, total_tokens, cost, start_time FROM spans "
        "WHERE project_id = '{p}' AND attributes['observation_type'] = 'llm' AND start_ns >= {since} ORDER BY start_ns DESC LIMIT 100",
    "users_join": f"SELECT a.user_id, u.user_id_type AS kind, a.spans, a.cost FROM (SELECT end_user_id AS user_id, count() AS spans, sum(cost) AS cost {SPANS} "
        "GROUP BY end_user_id) AS a INNER JOIN (SELECT end_user_id, user_id_type FROM curated_end_users WHERE project_id = '{p}') AS u "
        "ON a.user_id = u.end_user_id ORDER BY a.spans DESC, a.user_id",
    "sessions_join": f"SELECT a.session_id, a.spans, a.traces FROM (SELECT trace_session_id AS session_id, count() AS spans, uniqExact(trace_id) AS traces {SPANS} "
        "GROUP BY trace_session_id) AS a INNER JOIN (SELECT trace_session_id FROM curated_trace_sessions WHERE project_id = '{p}') AS t "
        "ON a.session_id = t.trace_session_id ORDER BY a.spans DESC, a.session_id",
}


def statement(name: str, rng: random.Random, projects: List[str], weights: List[float], traces: Dict[str, List[List[Any]]], start_ns: int, rewritten: bool) -> Tuple[str, str, List[Any], List[Any]]:
    project = rng.choices(projects, weights)[0]
    one, two = rng.sample(traces[project], 2)
    source = REWRITTEN.get(name, TEMPLATES[name][2]) if rewritten else TEMPLATES[name][2]
    text = source.format(p=project, t=one[0], t2=two[0], since=start_ns + rng.randrange(86400 * 10**9), early=start_ns - rng.randrange(1, 10**15))
    return text, project, one, two


def issue(client: Client, name: str, text: str) -> Reply:
    if TEMPLATES[name][0] == "atql_tier2":
        return client.atql(text)
    return client.sql(text, headers={"X-TrajectDB-Read-Only": "1"})


def judge(name: str, reply: Reply, want: Dict[str, Any], one: List[Any], two: List[Any]) -> Optional[str]:
    """None when the answer is right, else what is wrong with it."""
    if TEMPLATES[name][0] == "atql_tier2":
        payload = reply.json()
        rows = payload["rows"]
        if name == "atql_show_tree":
            got: Any = int(rows[0]["spans"]) if rows else None
            return None if got == one[1] else f"{got} spans in the tree, expected {one[1]}"
        if name == "atql_diff":
            detail = payload["detail"]
            got = (detail["steps_a"], detail["steps_b"])
            return None if got == (one[1], two[1]) else f"steps {got}, expected {(one[1], two[1])}"
        total = sum(int(r["count"]) for r in rows)
        return None if rows and total == want["errors"] else f"{total} clustered spans, expected {want['errors']}"
    rows = reply.rows()
    first = [int(r[0]) for r in rows[:1]] if name in ("atql_trajectory", "atql_matches", "attribute_filter", "tag_filter", "error_and_tag_filter") else None
    checks: Dict[str, Callable[[], Tuple[Any, Any]]] = {
        "trace_list": lambda: (len(rows), 50 if want["roots"] >= 200 else len(rows) or 1),
        "span_list": lambda: (len(rows), 100 if want["kind_spans"]["llm"] >= 400 else len(rows) or 1),
        "trace_detail": lambda: (len(rows), one[1]),
        "timeseries_hourly": lambda: (
            [sum(int(r[i]) for r in rows) for i in (1, 2, 5)] + [len(rows)],
            [want["spans"], want["tokens"], want["errors"], len(want["hour_spans"])]),
        "cost_by_model": lambda: (
            {r[0]: (int(r[1]), round(float(r[3]) * 1e6)) for r in rows},
            {m: (n, want["model_cost_micro"][m]) for m, n in want["model_spans"].items()}),
        "error_and_tag_filter": lambda: (first, [want["vip_errors"]]),
        "tag_filter": lambda: (first, [want["vip"]]),
        "attribute_filter": lambda: (first, [want["tier_spans"]["enterprise"]]),
        "users_join": lambda: ({r[0]: int(r[2]) for r in rows}, dict(want["user_spans"])),
        "sessions_join": lambda: ({r[0]: int(r[1]) for r in rows}, dict(want["session_spans"])),
        "bench_latency_by_day": lambda: (sum(int(r[1]) for r in rows), want["spans"]),
        "bench_slowest_traces": lambda: (len(rows), min(20, want["traces"])),
        "bench_costly_users": lambda: (len(rows), min(50, len(want["user_spans"]))),
        "atql_trajectory": lambda: (first, [want["bash_error_after_llm"]]),
        "atql_matches": lambda: (first, [want["stripe"]]),
    }
    got, expected = checks[name]()
    return None if got == expected else f"got {str(got)[:160]}, expected {str(expected)[:160]}"


def query_worker(job: Dict[str, Any]) -> Dict[str, Any]:
    """Worker process with several threads, each a closed loop of queries."""
    out: List[Tuple[str, float, Optional[float], int, Optional[str]]] = []
    lock = threading.Lock()
    names = list(TEMPLATES)
    mix = [TEMPLATES[n][1] for n in names]

    def loop(index: int) -> None:
        rng = random.Random(f"{job['seed']}:{index}")
        client = Client(job["port"], timeout=60)
        client.request("GET", "/ping")
        time.sleep(max(0.0, job["start_at"] - time.time()))
        mine = []
        while time.time() < job["stop_at"]:
            name = rng.choices(names, mix)[0]
            text, project, one, two = statement(name, rng, job["projects"], job["weights"], job["traces"], job["start_ns"], job["rewritten"])
            try:
                reply = issue(client, name, text)
            except (OSError, http.client.HTTPException) as exc:
                mine.append((name, 0.0, None, 0, type(exc).__name__))
                if isinstance(exc, ConnectionRefusedError):
                    break  # the server is gone; the suite reports why
                continue
            wrong: Optional[str] = reply.text[:200]
            if reply.ok:
                wrong = judge(name, reply, job["ledger"][project], one, two)
            mine.append((name, reply.seconds, reply.server_seconds(), reply.status, wrong))
        client.close()
        with lock:
            out.extend(mine)

    threads = [threading.Thread(target=loop, args=(i,)) for i in range(job["threads"])]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return {"calls": out}


def paced_writer(job: Dict[str, Any]) -> Dict[str, Any]:
    """Worker process: background ingestion at a fixed offered rate."""
    client = Client(job["port"])
    rows = failed = 0
    seconds = []
    due = job["start_at"]
    for item in job["files"]:
        time.sleep(max(0.0, due - time.time()))
        if time.time() >= job["stop_at"]:
            break
        with open(item["path"], "rb") as handle:
            reply = client.insert_body("spans", handle.read(), item["key"])
        if reply.inserted() == item["rows"]:
            rows += item["rows"]
            seconds.append(reply.seconds)
        else:
            failed += 1
        due += job["gap"]
    client.close()
    return {"rows": rows, "failed": failed, "seconds": seconds}


def freshness_probe(port: int, project: "datagen.Project", stop_at: float, out: List[Tuple[float, int]]) -> None:
    """Write one marked trace, then read it by project until it is there."""
    client = Client(port)
    rng = random.Random("freshness")
    while time.time() < stop_at:
        rows = datagen.make_trace(rng, project, time.time_ns() - 60 * 10**9, time.time_ns(), datagen.new_ledger())
        reply = client.insert_body("spans", b"\n".join(map(encode_row, rows)), str(uuid.uuid4()))
        polls = 0
        while reply.inserted() == len(rows):
            polls += 1
            found = client.sql(f"SELECT count() FROM spans WHERE project_id = '{project.project_id}' AND trace_id = '{rows[0]['trace_id']}'")
            if found.ok and int(found.rows()[0][0]) == len(rows):
                out.append((found.done_at - reply.done_at, polls))
                break
        time.sleep(0.1)
    client.close()


def summarize(calls: List[Tuple[str, float, Optional[float], int, Optional[str]]], seconds: float) -> Dict[str, Any]:
    by_name: Dict[str, List[Any]] = defaultdict(list)
    by_group: Dict[str, List[float]] = defaultdict(list)
    for call in calls:
        by_name[call[0]].append(call)
        if call[3] == 200:
            by_group[TEMPLATES[call[0]][0]].append(call[1])
    statuses: Dict[str, int] = defaultdict(int)
    for call in calls:
        statuses[str(call[3])] += 1
    return {
        "queries": len(calls), "qps": round(len(calls) / seconds, 1), "statuses": dict(statuses),
        "latency_ms": latency_ms([c[1] for c in calls if c[3] == 200]),
        "server_ms": latency_ms([c[2] for c in calls if c[2] is not None]),
        "groups": {g: latency_ms(v) for g, v in sorted(by_group.items())},
        "templates": {
            n: {
                "wall_ms": latency_ms([c[1] for c in by_name[n] if c[3] == 200]),
                "server_ms": latency_ms([c[2] for c in by_name[n] if c[2] is not None]),
                "failed": sum(c[3] != 200 for c in by_name[n]),
            }
            for n in TEMPLATES if n in by_name
        },
    }


def compare_forms(client: Client, shared: Dict[str, Any], repeats: int) -> Dict[str, Any]:
    """Time each rewritten template against its present form, uncached."""
    out = {}
    project = shared["projects"][0]
    for name in REWRITTEN:
        answers, timing = [], {}
        for label, rewritten in (("present", False), ("rewritten", True)):
            seconds = []
            for turn in range(repeats):
                rng = random.Random(f"{name}:{turn}")
                text = statement(name, rng, [project], [1.0], shared["traces"], shared["start_ns"], rewritten)[0]
                reply = issue(client, name, text)
                seconds.append(reply.seconds)
            answers.append([[str(x) for x in row[:1]] for row in reply.rows()])
            timing[label] = latency_ms(seconds)["p50"]
        out[name] = {"present_ms": timing["present"], "rewritten_ms": timing["rewritten"], "times_faster": round(timing["present"] / timing["rewritten"], 1), "same_rows": answers[0] == answers[1]}
    return out


def run(result: Result, config: Dict[str, Any], binary: str) -> None:
    context = get_context("spawn")
    processes, writers = config["processes"], config["ingest_writers"]
    with running_server("s02", binary=binary) as server, ProcessPoolExecutor(processes + writers, mp_context=context) as pool:
        count = config["projects"]
        weights = [0.5] + [0.5 / (count - 1)] * (count - 1)
        now = time.time_ns()
        base = {"seed": f"s02-{config['seed']}", "folder": str(server.work), "now_ns": now, "spans": config["batch_spans"]}
        client = server.client()

        load = generate(pool, {**base, "projects": list(range(count)), "weights": weights, "name": "load", "keep_traces": True}, -(-config["spans"] // config["batch_spans"]))
        loaded = send(pool, server, load["files"], min(6, processes + writers))
        result.equal("the queried spans were loaded", loaded["failed"], 0)
        projects = [datagen.Project(base["seed"], i) for i in range(count)]
        curated = [p.curated_rows() for p in projects]
        client.insert_rows("curated_end_users", [u for users, _ in curated for u in users], "users")
        client.insert_rows("curated_trace_sessions", [s for _, sessions in curated for s in sessions], "sessions")
        if config["flush"]:
            client.command("FLUSH")
        ledger = load["ledger"]
        ids = [p.project_id for p in projects]
        # A sample of each project's traces with its true span counts.
        sizes: Dict[str, List[List[Any]]] = defaultdict(list)
        for project_id, trace_id, size in load["traces"]:
            if len(sizes[project_id]) < 400:
                sizes[project_id].append([trace_id, size])
        result.metrics["dataset"] = {"spans": sum(p["spans"] for p in ledger.values()), "projects": count, "largest_project_spans": max(p["spans"] for p in ledger.values()), "traces": len(load["traces"])}
        shared = {"port": server.port, "projects": ids, "weights": weights, "traces": dict(sizes), "ledger": ledger, "start_ns": now - 7 * 86400 * 10**9}

        # Each template must first be right on a quiet server, in the largest
        # and in a small project. A wrong template would time an empty answer.
        rng = random.Random("templates")
        wrong = []
        for name in TEMPLATES:
            for rewritten in (False, True) if name in REWRITTEN else (False,):
                for project in (ids[0], ids[-1]):
                    text, _, one, two = statement(name, rng, [project], [1.0], shared["traces"], shared["start_ns"], rewritten)
                    reply = issue(client, name, text)
                    problem = judge(name, reply, ledger[project], one, two) if reply.ok else f"HTTP {reply.status} {reply.text[:300]}"
                    if problem:
                        wrong.append(f"{name}{' rewritten' if rewritten else ''}: {problem}")
        result.gate(f"all {len(TEMPLATES)} templates and {len(REWRITTEN)} rewrites return the client-computed answer", not wrong, "; ".join(wrong)[:900])
        lower = int(client.scalar(f"SELECT count() FROM spans WHERE project_id = '{ids[0]}' AND has(tags, 'vip')"))
        if lower > ledger[ids[0]]["vip"]:
            result.finding(f"has(tags, 'vip') matched {lower} spans, both 'VIP' and 'vip': it ignores case. arrayExists(x -> x = 'VIP', tags) matched the correct {ledger[ids[0]]['vip']}.")

        forms = compare_forms(client, shared, 3)
        result.metrics["present_against_rewritten"] = forms
        result.gate("each rewrite lists the same keys in the same order", all(f["same_rows"] for f in forms.values()), forms)
        slow = {n: f for n, f in forms.items() if f["times_faster"] >= 5}
        if slow:
            result.finding(
                "Query form decides the speed: " + "; ".join(f"{n} {f['present_ms']} ms as written, {f['rewritten_ms']} ms rewritten" for n, f in slow.items())
                + ". Filters on columns the schema pack adds to spans (observation_type) leave the columnar path; attributes['observation_type'] stays on it. Joins should group the spans first."
            )

        def phase(threads_total: int, seconds: float, label: str, *, rewritten: bool, files: Optional[List[Any]] = None) -> Dict[str, Any]:
            procs = min(processes, threads_total)
            start_at = time.time() + 0.4
            stop_at = start_at + seconds
            jobs = [{**shared, "port": server.port, "seed": f"{label}-{i}", "rewritten": rewritten, "threads": threads_total // procs, "start_at": start_at, "stop_at": stop_at} for i in range(procs)]
            meter = server.client()
            hits = meter.metric("trajectdb_query_cache_hits_total")
            fresh: List[Tuple[float, int]] = []
            begun = time.monotonic() + 0.4
            running = [pool.submit(query_worker, job) for job in jobs]
            ingest, probe = [], None
            if files:
                gap = writers * config["batch_spans"] / config["ingest_rate"]
                ingest = [pool.submit(paced_writer, {"port": server.port, "files": files[i::writers], "start_at": start_at + gap * i / writers, "stop_at": stop_at, "gap": gap}) for i in range(writers)]
                probe = threading.Thread(target=freshness_probe, args=(server.port, datagen.Project(base["seed"], 999), stop_at, fresh))
                probe.start()
            calls = [c for f in running for c in f.result()["calls"]]
            ended = min(begun + seconds, time.monotonic())
            died = server.process.poll() is not None
            wrote = [] if died else [f.result() for f in ingest]
            if probe:
                probe.join()
            quarter = (ended - begun) / 4
            summary = summarize(calls, max(1e-6, ended - begun))
            summary.update({
                "workers": threads_total, "seconds": round(ended - begun, 1), "forms": "rewritten" if rewritten else "present", "server_died": died,
                "memory_guard_tripped": server.monitor.reason, "query_cache_hits": None if died else meter.metric("trajectdb_query_cache_hits_total") - hits,
                "peak_memory": server.monitor.peak(begun, ended),
                "memory_first_quarter": server.monitor.mean(begun, begun + quarter), "memory_last_quarter": server.monitor.mean(ended - quarter, ended),
            })
            if files and not died:
                summary["ingest"] = {
                    "offered_spans_per_second": config["ingest_rate"], "spans": sum(w["rows"] for w in wrote),
                    "achieved_spans_per_second": round(sum(w["rows"] for w in wrote) / seconds), "failed_batches": sum(w["failed"] for w in wrote),
                    "latency_ms": latency_ms([s for w in wrote for s in w["seconds"]]),
                }
                summary["freshness_ms_after_ack"] = latency_ms([f[0] for f in fresh])
                summary["freshness_first_read_share"] = round(sum(f[1] == 1 for f in fresh) / max(1, len(fresh)), 4)
            problems = [(c[0], c[3], c[4]) for c in calls if c[4]]
            summary["wrong_or_failed"] = len(problems)
            summary["wrong_or_failed_examples"] = [str(p)[:240] for p in problems[:5]]
            result.metrics[label] = summary
            result.log(f"{label}: {summary['queries']} queries, {summary['qps']} qps, {summary['latency_ms']}, {len(problems)} wrong or failed, memory {summary['peak_memory']}{', SERVER DIED' if died else ''}")
            meter.close()
            return summary

        phase(1, config["quiet_seconds"], "one_worker", rewritten=True)
        # The brief's load with the queries as the backend writes them, in
        # steps, to find where the server leaves its memory budget.
        limit = round(server.memory_limit / 2**30)
        survived, broke = 0, None
        for step in config["present_form_workers"]:
            outcome = phase(step, config["present_form_seconds"], f"present_forms_{step}_workers", rewritten=False)
            if outcome["server_died"]:
                broke = step
                guard = server.monitor.reason
                server.stop()
                result.metrics["restart_after_kill_seconds"] = round(server.start(), 2)
                client = server.client()
                result.finding(
                    f"With the queries as the backend writes them, {step} concurrent workers on {result.metrics['dataset']['spans']} spans drove the server "
                    + (f"into the harness guard ({guard}), which stopped it to protect the host" if guard else "to exit by itself")
                    + f" ({outcome['peak_memory']['footprint_mb']} MB after {outcome['seconds']}s). {survived or 'No'} workers stayed inside. --max-query-memory-mb limits one query, not their sum."
                )
                break
            survived = step
        result.metrics["present_forms_largest_surviving_workers"] = survived
        result.gate(f"present query forms: {config['present_form_workers'][-1]} workers stay under {limit} GB", broke is None, f"largest step that held: {survived}, broke at: {broke}")

        need = int(config["ingest_rate"] * config["seconds"] * 1.1 / config["batch_spans"]) + writers
        live = generate(pool, {**base, "projects": list(range(100, 104)), "weights": [1.0] * 4, "name": "live"}, need, 10_000_000)
        load_phase = phase(config["workers"], config["seconds"], "all_workers_with_ingest", rewritten=True, files=live["files"])
        if not result.gate(f"rewritten forms: the server survives {config['workers']} workers with ingestion", not load_phase["server_died"], load_phase["peak_memory"]):
            return

        bad_status = sum(n for s, n in load_phase["statuses"].items() if s != "200")
        result.metrics["error_rate"] = round(bad_status / max(1, load_phase["queries"]), 6)
        result.gate("no query failed under load", bad_status == 0, f"{bad_status} of {load_phase['queries']}: {load_phase['statuses']}")
        result.gate("every answer under load was the client-computed one", load_phase["wrong_or_failed"] == bad_status, load_phase["wrong_or_failed_examples"])
        result.equal("background ingestion had no failed batch", load_phase["ingest"]["failed_batches"], 0)
        fresh = load_phase["freshness_ms_after_ack"]
        result.gate("an acknowledged trace is in the very next read", fresh["n"] > 0 and load_phase["freshness_first_read_share"] == 1.0, f"{fresh}")
        groups = load_phase["templates"]
        for name in ("trace_list", "span_list", "trace_detail"):
            result.target(f"{name} p95 (ms)", groups[name]["wall_ms"].get("p95", float("nan")), 100)
        for name in ("timeseries_hourly", "users_join", "sessions_join"):
            result.target(f"{name} p95 (ms)", groups[name]["wall_ms"].get("p95", float("nan")), 250)
        result.target("freshness after acknowledgement p99 (ms)", fresh.get("p99", float("nan")), 10_000)
        result.metrics["peak_memory"] = server.peak()
        client.close()
