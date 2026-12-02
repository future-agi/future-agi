"""TH-8459 status-seed bench summarizer, PR #5342 (VM only; plain Python, stdlib only, no ClickHouse).

Reads results/walk-*.json of this BENCH_RUN (or, with --dry, results/dry-*.json as
the single rep "dry"), applies the pre-declared rule in results/RULE.txt and writes
results/summary.json and results/summary.txt (summary-dry.* with --dry).

Outcomes, in this order:
  FAIL-EQUALITY  exit 1: for some cell and rep both states produced a walk and their
                 published id lists differ (any logical page), or a head walk failed
                 exactness, or the S_lat control's statement texts / kinds differ
                 between base and head. Printed even when the run is also INVALID.
  INVALID        exit 1: a (cell, state) has fewer than N valid walks of this
                 bench_run, an unexpected / duplicate walk, a ref that is not the
                 states.txt sha, a base walk that failed exactness, BENCH_RUN unset.
  SHIP / DO NOT SHIP  exit 0 (a verdict is a result, not a failure); DO NOT SHIP
                 prints every failing clause.
--dry: computes everything on the dry walks, never gates, and prints
SUMMARIZE_DRY_OK as its last line if it ran to the end (exit 0).
Usage: python summarize.py <results_dir> <n> [--dry]
"""

import glob
import json
import os
import statistics
import sys

CELLS = ("S_eq", "S_in", "S_lat", "G_eq", "C_eq", "D_eq", "M_eq")
STATUS_ONLY = ("S_eq", "S_in", "G_eq", "C_eq", "D_eq", "M_eq")
CONTROL = "S_lat"
STATES = ("base", "head")
PARTS = ("page1", "total")
METRICS = ("responses", "rows", "statements", "server_ms", "query_duration_ms", "read_rows", "read_bytes",
           "wall_ms", "meta_query_count")
BUCKETS = ("seed", "seed_density_probe", "population_time_discovery", "classifier", "hydration", "other")
ROW_CAP = 500
SEED_TARGET_READ_ROWS = 500_000


def med(values):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def pct(values, p):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    k = (len(values) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def fmt(value):
    if value is None:
        return "None"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def read_states(results):
    out = {}
    try:
        with open(os.path.join(results, "states.txt")) as fh:
            for line in fh:
                parts = line.split()
                if len(parts) == 2:
                    out[parts[0]] = parts[1]
    except OSError:
        pass
    return out


def improve(name, head, base, factor):
    """head <= factor x base, base must be a positive number."""
    ok = base is not None and head is not None and base > 0 and head <= factor * base
    return ok, f"{name}: head {fmt(head)} <= {factor} x base {fmt(base)}"


def not_worse(name, head, base, factor):
    if base is None or head is None:
        return False, f"{name}: head {fmt(head)} base {fmt(base)} (missing)"
    ok = head == 0 if base == 0 else head <= factor * base
    return ok, f"{name}: head {fmt(head)} <= {factor} x base {fmt(base)}"


def within(name, head, base, band):
    if base is None or head is None:
        return False, f"{name}: head {fmt(head)} base {fmt(base)} (missing)"
    ok = head == 0 if base == 0 else (1 - band) * base <= head <= (1 + band) * base
    return ok, f"{name}: {1 - band} x base {fmt(base)} <= head {fmt(head)} <= {1 + band} x base"


def compared_ids(w):
    ids = list(w.get("published_ids") or [])
    return ids[:ROW_CAP] if w.get("row_capped") else ids


def main(results, n, dry):
    run = os.environ.get("BENCH_RUN")
    pattern = "dry-*.json" if dry else "walk-*.json"
    reps = ["dry"] if dry else [f"r{i}" for i in range(1, n + 1)]
    problems, equality = [], []
    if not run:
        problems.append("BENCH_RUN unset or empty")
    if not dry and n % 2:
        problems.append(f"N={n} is odd (the ABBA order needs an even N)")
    walks, foreign = {}, []
    for path in sorted(glob.glob(os.path.join(results, pattern))):
        with open(path) as fh:
            w = json.load(fh)
        if w.get("bench_run") != run:
            foreign.append(os.path.basename(path))
            continue
        key = (w.get("cell"), w.get("state"), w.get("rep"))
        if key in walks:
            problems.append(f"duplicate walk {key}")
            continue
        walks[key] = w
    expected_keys = {(c, s, r) for c in CELLS for s in STATES for r in reps}
    missing = sorted(expected_keys - set(walks))
    extra = sorted(set(walks) - expected_keys)
    if missing:
        problems.append(f"missing walks {missing}")
    if extra:
        problems.append(f"unexpected walks {extra}")
    states = read_states(results)
    for key, w in sorted(walks.items()):
        if w.get("ref") != states.get(key[1]):
            problems.append(f"walk {key} ref {w.get('ref')} != states.txt {key[1]} {states.get(key[1])}")

    # ------------------------------------------------------------ equality (checked first)
    for c in CELLS:
        for r in reps:
            b, h = walks.get((c, "base", r)), walks.get((c, "head", r))
            # Exactness is a product finding only for a head walk that actually finished its walk (completed or
            # row-capped, every response 200); a walk stopped by a harness gate is INVALID instead.
            if (h is not None and (h.get("completed") or h.get("row_capped"))
                    and not (h.get("exact") or {}).get("ok")):
                equality.append(f"{c} {r}: head exactness failed: "
                                f"{json.dumps({k: v for k, v in (h.get('exact') or {}).items() if v})[:600]}")
            if b is None or h is None:
                continue
            if not (b.get("completed") or b.get("row_capped")) or not (h.get("completed") or h.get("row_capped")):
                continue
            bi, hi = compared_ids(b), compared_ids(h)
            if bi != hi:
                first = next((k for k in range(max(len(bi), len(hi))) if bi[k:k + 1] != hi[k:k + 1]), None)
                page = None if first is None else first // 25
                equality.append(f"{c} {r}: published ids differ (base {len(bi)}, head {len(hi)}; first difference "
                                f"at position {first}, logical page {page})")
            if c == CONTROL:
                bs, hs = b.get("statement_shas") or [], h.get("statement_shas") or []
                bk, hk = b.get("statement_kinds") or [], h.get("statement_kinds") or []
                if bs != hs or bk != hk:
                    first = next((k for k in range(max(len(bs), len(hs))) if bs[k:k + 1] != hs[k:k + 1]), None)
                    equality.append(f"{c} {r}: control statements differ (base {len(bs)}, head {len(hs)} "
                                    f"statements; first text difference at statement {first}; kinds equal "
                                    f"{bk == hk})")

    # ------------------------------------------------------------ validity
    for key, w in sorted(walks.items()):
        if not w.get("valid"):
            problems.append(f"walk {key} invalid: {str(w.get('invalid'))[:600]}")
        if key[1] == "base" and not (w.get("exact") or {}).get("ok"):
            problems.append(f"walk {key} base exactness failed: "
                            f"{json.dumps({k: v for k, v in (w.get('exact') or {}).items() if v})[:600]}")

    table = {}
    for c in CELLS:
        for s in STATES:
            ws = [walks[(c, s, r)] for r in reps if (c, s, r) in walks and walks[(c, s, r)].get("valid")]
            if len(ws) < len(reps):
                problems.append(f"{c}/{s}: {len(ws)} valid reps < {len(reps)}")
            entry = {
                "valid_reps": len(ws),
                "page1_capped": sum(1 for w in ws if w.get("page1_capped")),
                "row_capped": sum(1 for w in ws if w.get("row_capped")),
                "completed": sum(1 for w in ws if w.get("completed")),
                "status_lane": sorted({str(x) for w in ws for resp in w.get("status_lane_per_response") or []
                                       for x in resp}),
                "seed_text": [w.get("seed_text") for w in ws],
            }
            for part in PARTS:
                entry[part] = {}
                for m in METRICS:
                    vals = [w[part][m] for w in ws if part in w]
                    entry[part][m] = {"per_rep": vals, "median": med(vals),
                                      "min": min(vals, default=None), "max": max(vals, default=None)}
                entry[part]["by_kind"] = {}
                for b in BUCKETS:
                    kinds = [w[part]["by_kind"][b] for w in ws if part in w]
                    entry[part]["by_kind"][b] = {
                        "n_median": med([k["n"] for k in kinds]),
                        "n_per_rep": [k["n"] for k in kinds],
                        "server_ms_median": med([k["server_ms"] for k in kinds]),
                        "read_rows_median": med([k["read_rows"] for k in kinds]),
                        "read_bytes_median": med([k["read_bytes"] for k in kinds]),
                    }
                entry[part]["raw_kinds"] = [w[part].get("raw_kinds") for w in ws if part in w]
            seeds = [v for w in ws for v in (w.get("seed_read_rows") or [])]
            entry["seed_read_rows"] = {
                "n": len(seeds),
                "min": min(seeds, default=None),
                "p50": pct(seeds, 0.5),
                "p90": pct(seeds, 0.9),
                "max": max(seeds, default=None),
                "above_target": sum(1 for v in seeds if v > SEED_TARGET_READ_ROWS),
                "max_over_target": (max(seeds) / SEED_TARGET_READ_ROWS) if seeds else None,
            }
            entry["population_time_discovery_per_rep"] = [
                w["total"]["by_kind"]["population_time_discovery"]["n"] for w in ws if "total" in w
            ]
            explains = [w.get("explain_seed") for w in ws if w.get("explain_seed")]
            entry["explain_seed"] = (
                {"source": explains[0].get("source"), "error": explains[0].get("error"),
                 "plan": explains[0].get("plan")} if explains else None
            )
            table[f"{c}/{s}"] = entry

    def m(c, s, part, metric):
        return table[f"{c}/{s}"][part][metric]["median"]

    lines = [f"bench_run {run} n={n} dry={dry} base={states.get('base')} head={states.get('head')} "
             f"scratch={states.get('scratch')}"]
    for c in CELLS:
        for part in PARTS:
            for s in STATES:
                e = table[f"{c}/{s}"][part]
                lines.append(
                    f"{c:<5} {part:<5} {s:<4} responses {fmt(e['responses']['median'])} "
                    f"statements {fmt(e['statements']['median'])} {e['statements']['per_rep']} "
                    f"server_ms {fmt(e['server_ms']['median'])} {e['server_ms']['per_rep']} "
                    f"read_rows {fmt(e['read_rows']['median'])} read_bytes {fmt(e['read_bytes']['median'])} "
                    f"qdur_ms {fmt(e['query_duration_ms']['median'])} wall_ms {fmt(e['wall_ms']['median'])}"
                )
                kinds = " ".join(
                    f"{b}={fmt(e['by_kind'][b]['n_median'])}/{fmt(e['by_kind'][b]['server_ms_median'])}ms"
                    f"/{fmt(e['by_kind'][b]['read_rows_median'])}r"
                    for b in BUCKETS
                )
                lines.append(f"{c:<5} {part:<5} {s:<4} kinds(n/server_ms/read_rows) {kinds}")
        for s in STATES:
            t = table[f"{c}/{s}"]
            sr = t["seed_read_rows"]
            lines.append(
                f"{c:<5} {s:<4} valid {t['valid_reps']} completed {t['completed']} row_capped {t['row_capped']} "
                f"page1_capped {t['page1_capped']} status_lane {t['status_lane']} "
                f"pop_discovery {t['population_time_discovery_per_rep']}"
            )
            lines.append(
                f"{c:<5} {s:<4} seed read_rows n {sr['n']} min {fmt(sr['min'])} p50 {fmt(sr['p50'])} "
                f"p90 {fmt(sr['p90'])} max {fmt(sr['max'])} above_{SEED_TARGET_READ_ROWS} {sr['above_target']} "
                f"max/target {fmt(sr['max_over_target'])}"
            )
            if t["explain_seed"]:
                lines.append(f"{c:<5} {s:<4} explain_seed source {t['explain_seed']['source']} "
                             f"error {t['explain_seed']['error']} plan_lines {len(t['explain_seed']['plan'] or [])}")

    with open(os.path.join(results, "RULE.txt")) as fh:
        rule = fh.read()
    summary = {"bench_run": run, "n": n, "dry": dry, "states": states, "foreign_files": foreign, "rule": rule,
               "table": table, "problems": problems, "equality": equality}

    # ------------------------------------------------------------ the rule's clauses (computed in dry mode too)
    clauses = {}
    for name, (ok, text) in {
        "S1": improve("S1 S_eq page1 statements", m("S_eq", "head", "page1", "statements"),
                      m("S_eq", "base", "page1", "statements"), 0.75),
        "S2": improve("S2 S_eq page1 server_ms", m("S_eq", "head", "page1", "server_ms"),
                      m("S_eq", "base", "page1", "server_ms"), 0.75),
        "G1": improve("G1 G_eq total statements", m("G_eq", "head", "total", "statements"),
                      m("G_eq", "base", "total", "statements"), 0.75),
        "D1": not_worse("D1 D_eq total server_ms", m("D_eq", "head", "total", "server_ms"),
                        m("D_eq", "base", "total", "server_ms"), 1.10),
        "D2": not_worse("D2 D_eq total read_rows", m("D_eq", "head", "total", "read_rows"),
                        m("D_eq", "base", "total", "read_rows"), 1.25),
        "M1": not_worse("M1 M_eq total responses", m("M_eq", "head", "total", "responses"),
                        m("M_eq", "base", "total", "responses"), 1.0),
        "C1": within("C1 C_eq total server_ms", m("C_eq", "head", "total", "server_ms"),
                     m("C_eq", "base", "total", "server_ms"), 0.10),
    }.items():
        clauses[name] = {"ok": ok, "text": text}
    head_pd = {c: table[f"{c}/head"]["population_time_discovery_per_rep"] for c in STATUS_ONLY}
    p0_ok = all(table[f"{c}/head"]["valid_reps"] == len(reps) and all(v == 0 for v in head_pd[c])
                for c in STATUS_ONLY)
    clauses["P0"] = {"ok": p0_ok, "text": f"P0 head population_time_discovery per rep {head_pd} all 0"}
    summary["clauses"] = clauses
    lines += [f"clause {k} {'PASS' if v['ok'] else 'FAIL'} {v['text']}" for k, v in clauses.items()]

    if equality:
        verdict, rc = "FAIL-EQUALITY", 1
        lines += [f"FAIL-EQUALITY {e}" for e in equality]
        lines += [f"INVALID {p}" for p in problems]
    elif problems:
        verdict, rc = "INVALID", 1
        lines += [f"INVALID {p}" for p in problems]
    else:
        verdict = "SHIP" if all(v["ok"] for v in clauses.values()) else "DO NOT SHIP"
        rc = 0
        lines += [f"failing clause {k}: {v['text']}" for k, v in clauses.items() if not v["ok"]]
    summary["verdict"] = verdict
    lines.append(f"VERDICT {verdict}")
    suffix = "-dry" if dry else ""
    with open(os.path.join(results, f"summary{suffix}.json"), "w") as fh:
        json.dump(summary, fh, indent=1, default=str)
    if dry:
        lines.append("SUMMARIZE_DRY_OK")
        rc = 0
    with open(os.path.join(results, f"summary{suffix}.txt"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return rc


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--dry"]
    sys.exit(main(args[0], int(args[1]), "--dry" in sys.argv[1:]))
